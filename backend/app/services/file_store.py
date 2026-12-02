
"""FileStore — 单进程临时文件/结构缓存，带磁盘索引持久化。

设计 6.1/6.3：file_id/structure_id 记录在 data/files.index.json，
重启后可恢复（结构 ID 不再因进程重启而“过期/丢失”）。
字节本身以 root/<file_id> 落盘；仅索引持久化，不重写原始文件。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..core.errors import AppError, ConflictError, NotFoundError
from ..core.file_identity import is_bound_generated_file_id
from ..schemas.structure import StructureSummary


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class FileRecord:
    """设计 6.1：上传单文件的 TTL 临时记录。"""

    file_id: str
    name: str
    kind: str
    size_bytes: int
    sha256: str
    path: Path
    file_status: str = "ready"
    expires_at: str = ""
    created_at: float = field(default_factory=time.time)
    touched_at: float = field(default_factory=time.time)


@dataclass
class StructureRecord:
    """设计 6.3：structure/analyze 产物缓存 (structure_id -> summary + normalized)。"""

    structure_id: str
    file_id: str
    summary: StructureSummary
    normalized_notes: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    touched_at: float = field(default_factory=time.time)


class FileStore:
    """内存 + TTL 的临时存储，索引持久化到 root.parent/structs.index.json。

    所有写操作（register/store）会同步更新索引文件；__init__ 启动时若磁盘
    索引与 root 字节都还在，则恢复 record，保证重启后 structure_id 仍可用。
    """

    def __init__(self, root: Path, ttl_seconds: int = 24 * 3600) -> None:
        self._root = root
        self._ttl = ttl_seconds
        self._files: Dict[str, FileRecord] = {}
        self._structures: Dict[str, StructureRecord] = {}
        self._index_path = (root.parent / "structs.index.json")
        self._index_error: Optional[str] = None
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            if not self._load_index():
                self._persist()
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, AppError):
            # This store is constructed during API import. Preserve the source
            # and disable only file/structure operations, not the whole app.
            self._index_error = "FILE_STORE_UNAVAILABLE"

    # ------------------------------------------------------------- helpers
    def _new_id(self, prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:10]}"

    def _path_for(self, file_id: str) -> Path:
        return self._root / file_id

    def _ensure_available(self) -> None:
        if self._index_error is not None:
            raise AppError(
                "FILE_STORE_UNAVAILABLE",
                "文件与结构索引不可用，已停止写入与清理；请检查磁盘权限或恢复 structs.index.json 后重启应用",
                503,
                retryable=True,
            )

    def _persist(self) -> None:
        """把当前索引（files + structures 元数据）写回磁盘。"""

        self._ensure_available()
        data = {
            "version": 1,
            "files": {
                fid: {
                    "file_id": rec.file_id,
                    "name": rec.name,
                    "kind": rec.kind,
                    "size_bytes": rec.size_bytes,
                    "sha256": rec.sha256,
                    "file_status": rec.file_status,
                    "expires_at": rec.expires_at,
                    "created_at": rec.created_at,
                    "touched_at": rec.touched_at,
                }
                for fid, rec in self._files.items()
            },
            "structures": {
                sid: {
                    "structure_id": rec.structure_id,
                    "file_id": rec.file_id,
                    "summary": rec.summary.model_dump(mode="json"),
                    "normalized_notes": rec.normalized_notes,
                    "created_at": rec.created_at,
                    "touched_at": rec.touched_at,
                }
                for sid, rec in self._structures.items()
            },
        }
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(dir=self._index_path.parent,
                                             prefix=".structs_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=1, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._index_path)
        except (OSError, ValueError, TypeError):
            self._index_error = "FILE_STORE_UNAVAILABLE"
            self._ensure_available()
        finally:
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    pass

    def _load_index(self) -> bool:
        """Load a complete valid index, or protect it without publishing rows.

        A missing index denotes a new store only when its payload directory is
        empty. A normal reopen never rewrites the index at initialization.
        """
        try:
            raw = self._index_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # This directory is owned by FileStore and contains payloads only.
            # Existing bytes without their index require recovery, not an empty
            # replacement that would conceal the lost ownership/structure IDs.
            if next(self._root.iterdir(), None) is not None:
                raise ValueError("Missing file index for existing payloads")
            return False
        data = json.loads(raw)
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1
                or not isinstance(data.get("files"), dict)
                or not isinstance(data.get("structures"), dict)):
            raise ValueError("Invalid file index containers")

        def identifier(value):
            if (not isinstance(value, str) or not value or value in {".", ".."}
                    or any(char in value for char in "/\\:")
                    or any(ord(char) < 32 for char in value)):
                raise ValueError("Invalid file index identifier")
            return value

        def timestamp(row, key):
            # Every v1 writer persisted both times. Missing times are damage,
            # not epoch zero: a zero fallback lets TTL cleanup delete the source.
            value = row.get(key)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)):
                raise ValueError("Invalid file index timestamp")
            return float(value)

        files = {}
        structures = {}
        file_fields = {"file_id", "name", "kind", "size_bytes", "sha256",
                       "file_status", "expires_at", "created_at", "touched_at"}
        structure_fields = {"structure_id", "file_id", "summary", "created_at", "touched_at"}
        # These summary fields were emitted by the original v1 writer. Later
        # optional fields may be absent when reopening an older installation.
        summary_fields = {"source_file", "formula", "elements", "counts",
                          "atom_count", "lattice", "poscar_text"}
        for fid, d in data["files"].items():
            identifier(fid)
            if (not isinstance(d, dict) or not file_fields <= d.keys()
                    or d["file_id"] != fid):
                raise ValueError("Invalid file index record")
            if any(not isinstance(d[key], str)
                   for key in ("name", "kind", "sha256", "file_status", "expires_at")):
                raise ValueError("Invalid file index text field")
            size = d["size_bytes"]
            if type(size) is not int or size < 0:
                raise ValueError("Invalid file index size")
            rec = FileRecord(
                file_id=d["file_id"],
                name=d["name"],
                kind=d["kind"],
                size_bytes=size,
                sha256=d["sha256"],
                path=self._path_for(fid),
                file_status=d["file_status"],
                expires_at=d["expires_at"],
                created_at=timestamp(d, "created_at"),
                touched_at=timestamp(d, "touched_at"),
            )
            files[fid] = rec
        for sid, d in data["structures"].items():
            identifier(sid)
            if (not isinstance(d, dict) or not structure_fields <= d.keys()
                    or d["structure_id"] != sid
                    or not isinstance(d["summary"], dict)
                    or not summary_fields <= d["summary"].keys()
                    or (d.get("normalized_notes") is not None
                        and not isinstance(d["normalized_notes"], str))):
                raise ValueError("Invalid structure index record")
            identifier(d["file_id"])
            summary = StructureSummary.model_validate(d["summary"])
            rec = StructureRecord(
                structure_id=d["structure_id"],
                file_id=d["file_id"],
                summary=summary,
                normalized_notes=d.get("normalized_notes"),
                created_at=timestamp(d, "created_at"),
                touched_at=timestamp(d, "touched_at"),
            )
            structures[sid] = rec
        self._files, self._structures = files, structures
        return True

    # ------------------------------------------------------------- file API
    def store_file(self, name: str, kind: str, data: bytes) -> FileRecord:
        return self.register_file(self._new_id("file"), name, kind, data)

    def register_file(self, file_id: str, name: str, kind: str, data: bytes) -> FileRecord:
        """按指定 file_id 注册文件（生成产物以文件树中的 file_id 供预览）。"""
        self._ensure_available()
        dest = self._path_for(file_id)
        existing = self._files.get(file_id)
        # Protect only generated identities; ordinary upload/diagnosis registration
        # keeps its existing semantics. Same-content regeneration refreshes TTL.
        protect_generated = kind == "generated" or bool(existing and existing.kind == "generated")
        if protect_generated:
            if dest.exists() and dest.read_bytes() != data:
                raise ConflictError(
                    "GENERATED_FILE_ID_CONFLICT",
                    "生成文件引用已绑定其他内容，不能覆盖旧预览",
                )
        if not protect_generated or not dest.exists():
            dest.write_bytes(data)
        record = FileRecord(
            file_id=file_id,
            name=name,
            kind=kind,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            path=dest,
            expires_at=_now_iso(),
        )
        self._files[file_id] = record
        self._persist()
        return record

    def get_file(self, file_id: str) -> FileRecord:
        self._ensure_available()
        record = self._files.get(file_id)
        if record is None or time.time() - record.touched_at > self._ttl:
            raise NotFoundError("FILE_NOT_FOUND", "unknown or expired file id")
        # Legacy generated records remain on disk and in the persisted index.
        # Their global counters do not encode ownership, so returning their bytes
        # could silently show another workflow. Never remap or delete them here.
        if record.kind == "generated" and not is_bound_generated_file_id(record.file_id):
            raise NotFoundError(
                "FILE_NOT_FOUND",
                "旧版生成文件预览无法确认归属，请重新生成工作流",
            )
        record.touched_at = time.time()
        self._persist()
        return record

    # ------------------------------------------------------- structure API
    def store_structure(
        self,
        file_id: str,
        summary: StructureSummary,
        normalized_poscar_file_id: Optional[str] = None,
    ) -> StructureRecord:
        self._ensure_available()
        sid = self._new_id("str")
        summary = summary.model_copy(update={"structure_id": sid}, deep=True)
        record = StructureRecord(
            structure_id=sid,
            file_id=file_id,
            summary=summary,
            normalized_notes=normalized_poscar_file_id,
        )
        self._structures[sid] = record
        self._persist()
        return record

    def get_structure(self, structure_id: str) -> StructureRecord:
        self._ensure_available()
        record = self._structures.get(structure_id)
        if record is None or time.time() - record.touched_at > self._ttl:
            raise NotFoundError("STRUCTURE_NOT_FOUND",
                                "unknown or expired structure id")
        record.touched_at = time.time()
        self._persist()
        return record

    def cleanup_expired(self) -> None:
        if self._index_error is not None:
            return
        now = time.time()
        for fid, rec in list(self._files.items()):
            if now - rec.touched_at > self._ttl:
                self._files.pop(fid, None)
                try:
                    rec.path.unlink(missing_ok=True)
                except OSError:
                    pass
        for sid, rec in list(self._structures.items()):
            if now - rec.touched_at > self._ttl:
                self._structures.pop(sid, None)
        self._persist()
