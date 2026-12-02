from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..core.errors import NotFoundError, ValidationError
from ..schemas.detected import DetectedRun
from ..schemas.report import ReportMetadata
from ..schemas.result import DiagnosisResult


@dataclass
class RunRecord:
    """保存单个诊断 run 在 5 个端点间共享的状态。"""

    diagnosis_id: str
    detected: DetectedRun
    base_dir: Path
    diagnosis_status: str = "uploaded"
    result: Optional[DiagnosisResult] = None
    report_text: Optional[str] = None
    report_metadata: Optional[ReportMetadata] = None
    fix_files: dict[str, dict[str, str]] = field(default_factory=dict)
    session_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    touched_at: float = field(default_factory=time.time)

    selected_root: Optional[str] = None

    def candidate_roots(self) -> list[str]:
        roots = {Path(f.relative_path or f.path).parent.as_posix()
                 for f in self.detected.files
                 if f.kind in {"incar", "oszicar", "outcar", "kpoints", "poscar", "concar", "vasprun", "cif"}}
        if not roots:
            roots = {Path(log).parent.as_posix() for log in self.detected.candidate_job_logs}
        return sorted(roots) or ["."]

    def resolve_run_root(self, requested: Optional[str] = None) -> str:
        roots = self.candidate_roots()
        choice = self.selected_root if requested is None else requested
        if choice is None:
            if len(roots) != 1:
                raise ValidationError("DIAGNOSIS_ROOT_REQUIRED", "压缩包包含多个计算目录，请选择本次诊断的目录。")
            choice = roots[0]
        if choice not in roots:
            raise ValidationError("INVALID_DIAGNOSIS_ROOT", "所选目录不属于本次上传的候选计算目录。")
        path = (self.base_dir / choice).resolve()
        if not path.is_relative_to(self.base_dir.resolve()) or not path.is_dir():
            raise ValidationError("INVALID_DIAGNOSIS_ROOT", "所选计算目录不可用。")
        return choice

    @property
    def result_dir(self) -> Path:
        return self.base_dir / (self.selected_root or ".")

    def touch(self) -> None:
        self.touched_at = time.time()

    def fix_delivery(self):
        """Assess current delivery at read time, so stale/corrupt packages fail closed."""
        from ..diagnostics.fixes import assess_fix_delivery
        incar_text = ""
        for name in ("INCAR", "incar"):
            path = self.result_dir / name
            if path.is_file():
                try:
                    incar_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
                break
        return assess_fix_delivery(self.result, self.fix_files, incar_text)


class RunStore:
    """MVP 的内存存储（单进程）。基于 TTL 清理。"""

    def __init__(self, ttl_seconds: int = 24 * 3600) -> None:
        self._ttl = ttl_seconds
        self._records: dict[str, RunRecord] = {}

    def create(self, diagnosis_id: str, detected: DetectedRun,
               base_dir: Path, session_id: Optional[str] = None) -> RunRecord:
        self.cleanup_expired()
        record = RunRecord(diagnosis_id=diagnosis_id, detected=detected,
                           base_dir=base_dir, session_id=session_id)
        self._records[diagnosis_id] = record
        return record

    def get(self, diagnosis_id: str) -> RunRecord:
        record = self._records.get(diagnosis_id)
        if record is None:
            raise NotFoundError("DIAGNOSIS_NOT_FOUND", "unknown diagnosis id")
        if time.time() - record.touched_at > self._ttl:
            self._records.pop(diagnosis_id, None)
            self._remove_dir(record)
            raise NotFoundError("DIAGNOSIS_NOT_FOUND", "diagnosis expired")
        record.touch()
        return record

    def put(self, record: RunRecord) -> None:
        record.touch()
        self._records[record.diagnosis_id] = record

    def list_recent(self, limit: int = 10,
                    now: Optional[float] = None) -> list[dict[str, object]]:
        """Return live diagnosis summaries without touching TTL or stored files.

        History browsing must not extend a run's lifetime and must not trigger the
        destructive cleanup performed by :meth:`get`/``cleanup_expired``.  Only
        presentation-safe metadata is exposed; uploaded paths and contents stay
        private.
        """
        current = time.time() if now is None else now
        records = [
            record for record in self._records.values()
            if current - record.touched_at <= self._ttl
        ]
        records.sort(key=lambda record: record.touched_at, reverse=True)
        return [
            {
                "id": record.diagnosis_id,
                "kind": "diagnosis",
                "title": f"诊断记录 {record.diagnosis_id}",
                "status": record.diagnosis_status,
                "created_at": _iso(record.created_at),
                "updated_at": _iso(record.touched_at),
                "expires_at": _iso(record.touched_at + self._ttl),
            }
            for record in records[:max(0, limit)]
        ]

    def cleanup_expired(self, now: Optional[float] = None) -> int:
        now = now or time.time()
        stale = [k for k, r in self._records.items()
                 if now - r.touched_at > self._ttl]
        for k in stale:
            record = self._records.pop(k, None)
            self._remove_dir(record)
        return len(stale)

    def sweep_orphaned_runs(self, runs_root: Path) -> int:
        """清理重启后遗留、超过 TTL 的孤儿 run 目录（内存记录未追踪）。

        仅处理 ``runs`` 目录下的 ``diag_`` 前缀子目录；受追踪记录永不删除。
        用解析路径并校验父目录收敛在 ``runs_root`` 内，避免符号链接越界。"""
        if not runs_root.is_dir():
            return 0
        runs_root = runs_root.resolve()
        tracked = {r.base_dir.resolve() for r in self._records.values()
                   if r.base_dir is not None}
        removed = 0
        now = time.time()
        for child in runs_root.iterdir():
            if not child.name.startswith("diag_"):
                continue
            try:
                target = child.resolve()
            except OSError:
                continue
            if target.parent != runs_root or not target.is_dir():
                continue
            if target in tracked:
                continue
            try:
                if now - target.stat().st_mtime <= self._ttl:
                    continue
            except OSError:
                continue
            try:
                shutil.rmtree(target)
                removed += 1
            except OSError:
                continue
        return removed

    def _remove_dir(self, record: Optional[RunRecord]) -> None:
        if record is None or record.base_dir is None:
            return
        try:
            target = record.base_dir.resolve()
            if target.exists():
                shutil.rmtree(target)
        except OSError:
            return


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace(
        "+00:00", "Z")
