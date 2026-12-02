from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Optional

from ..core.errors import ValidationError
from ..diagnostics.engine import DiagnosisEngine
from ..diagnostics.magnetic_analysis import build_magnetic_analysis
from ..diagnostics.fixes import FixGenerator, assess_fix_delivery, fix_reason_fields, _new_fix_id
from ..diagnostics.rules import all_rules
from ..parsers.incar import parse_incar
from ..parsers.job_log import parse_job_log
from ..parsers.kpoints import parse_kpoints
from ..parsers.cif import parse_cif
from ..parsers.oszicar import parse_oszicar
from ..parsers.magnetic_evidence import finite, parse_oszicar_magnetic
from ..parsers.outcar import parse_outcar
from ..parsers.poscar import parse_poscar
from ..parsers.vasprun import VASPRUN_MAX_PARSE_BYTES, parse_vasprun
from ..report.generator import ReportGenerator
from ..report.next_step import compute_next_step
from ..schemas.detected import DetectedFile, DetectedRun
from ..schemas.fix import RecommendedFix
from ..schemas.issue import Issue
from ..schemas.mode import CalculationMode
from ..schemas.parsed import ParsedRunData
from ..schemas.vasprun import VasprunInfo
from ..schemas.result import DiagnosisResult, Provenance
from ..schemas.status import DiagnosisStatus, FixStatus, ModeKind, Severity
from ..llm import get_explainer
from .scf_plot import build_scf_plot

_JOB_LOG_KEYWORDS = (".out", ".log", "log", "slurm", "job")
_RECOMMENDED = ("INCAR", "POSCAR", "KPOINTS", "OSZICAR", "OUTCAR")
# POTCAR 明确不在 doctor 解析/回收范围（设计 3.3/4.2/8.1），不作为缺失推荐项。

_SHA256_MAX_BYTES = 256 * 1024 * 1024


def _sha256_of(path: Path) -> Optional[str]:
    """流式 sha256 指纹；超大（>256MiB）或不可读时返回 None。"""
    try:
        if path.stat().st_size > _SHA256_MAX_BYTES:
            return None
        digest = sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None

_SEVERITY_ORDER = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2,
                   Severity.LOW: 3, Severity.INFO: 4}


def _kind_for(name: str) -> str:
    upper = name.upper()
    if upper == "INCAR":
        return "incar"
    if upper == "POSCAR":
        return "poscar"
    if upper == "KPOINTS":
        return "kpoints"
    if upper == "OSZICAR":
        return "oszicar"
    if upper == "OUTCAR":
        return "outcar"
    if upper in ("CONTCAR", "CONTCAR-"):
        return "concar"
    if upper == "POTCAR":
        return "potcar"
    if upper.endswith(".CIF"):
        return "cif"
    if upper == "VASPRUN.XML":
        return "vasprun"
    if upper.startswith("WAVECAR") or upper.startswith("CHGCAR"):
        return "other_big"
    return "other"


def _is_job_log(name: str) -> bool:
    return (_kind_for(name) == "other" and not name.upper().startswith("POTCAR")
            and any(k in name.lower() for k in _JOB_LOG_KEYWORDS))


def detect_files(base_dir: Path, *, recursive: bool = True) -> DetectedRun:
    files: list[DetectedFile] = []
    present: set[str] = set()
    candidate_logs: list[str] = []
    root_name = base_dir.name
    for child in sorted(base_dir.rglob("*") if recursive else base_dir.iterdir()):
        if not child.is_file():
            continue
        rel = str(child.relative_to(base_dir)).replace("\\", "/")
        name = child.name
        kind = _kind_for(name)
        size = child.stat().st_size
        files.append(DetectedFile(name=name, kind=kind, size=size, path=rel,
                                  relative_path=rel, size_bytes=size,
                                  sha256=_sha256_of(child)))
        present.add(name.upper())
        if _is_job_log(name):
            candidate_logs.append(rel)
    missing = [r for r in _RECOMMENDED if r not in present]
    # POSCAR/CONTCAR 是结构文件对（设计 4.2/8.1），任一存在即结构就绪。
    if "CONTCAR" in present and "POSCAR" in missing:
        missing.remove("POSCAR")
    return DetectedRun(root=root_name, files=files,
                       missing_recommended=missing,
                       candidate_job_logs=candidate_logs)


def _read(base_dir: Path, names: tuple) -> Optional[str]:
    for n in names:
        p = base_dir / n
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
    return None


def _load_parsed(base_dir: Path, job_log: Optional[str]) -> ParsedRunData:
    parsed = ParsedRunData(source_files=[])

    incar_text = _read(base_dir, ("INCAR", "incar"))
    if incar_text is not None:
        parsed.incar = parse_incar(incar_text)
        parsed.source_files.append("INCAR")
    outcar_text = _read(base_dir, ("OUTCAR", "outcar"))
    if outcar_text is not None:
        parsed.outcar = parse_outcar(outcar_text)
        # MVP 7.21: OUTCAR parser is the source of the unified calc-mode summary.
        parsed.calculation_mode = parsed.outcar.calculation_mode
        parsed.source_files.append("OUTCAR")
    oszicar_text = _read(base_dir, ("OSZICAR", "oszicar"))
    if oszicar_text is not None:
        parsed.oszicar = parse_oszicar(oszicar_text)
        parsed.oszicar.magnetic_evidence = parse_oszicar_magnetic(oszicar_text)
        parsed.source_files.append("OSZICAR")
    poscar_text = _read(base_dir, ("POSCAR", "poscar"))
    if poscar_text is not None:
        parsed.poscar = parse_poscar(poscar_text)
        parsed.poscar.source_file = "POSCAR"
        parsed.source_files.append("POSCAR")
    else:
        # 结构文件对：无 POSCAR 时回退 CONTCAR（设计 4.2/PoscarParser 处理 POSCAR/CONTCAR）。
        concar_text = _read(base_dir, ("CONTCAR", "CONTCAR-", "contcar"))
        if concar_text is not None:
            parsed.poscar = parse_poscar(concar_text)
            parsed.poscar.source_file = "CONTCAR"
            parsed.source_files.append("CONTCAR")
    kpoints_text = _read(base_dir, ("KPOINTS", "kpoints"))
    if kpoints_text is not None:
        parsed.kpoints = parse_kpoints(kpoints_text)
        parsed.source_files.append("KPOINTS")
    # CHGCAR/WAVECAR：仅存在性证据（供 ICHARG=11 / line-mode 规则使用），
    # 只调 is_file，不调 _read/read_text 也不交给任何 parser；以规范名写入，
    # 磁盘大小写变体（如 chgcar）归一为规范名且每规范名至多一条；
    # WAVECAR.1 / CHGCAR.old / CHGCAR_sum 等变体不算主文件证据。
    for _canonical in ("CHGCAR", "WAVECAR"):
        for _cand in sorted(base_dir.iterdir()):
            if _cand.is_file() and _cand.name.upper() == _canonical:
                parsed.source_files.append(_canonical)
                break
    # CIF is an accepted structure format (design 13.4: POSCAR, CIF).
    cif_path = None
    for _cand in sorted(base_dir.iterdir()):
        if _cand.is_file() and _cand.name.upper().endswith(".CIF"):
            cif_path = _cand
            break
    if cif_path is not None:
        try:
            parsed.cif = parse_cif(cif_path.read_text(encoding="utf-8", errors="replace"),
                                   source_file=cif_path.name)
            parsed.source_files.append(cif_path.name)
        except OSError:
            parsed.cif = None

    # vasprun.xml 可选（设计 3.3）：仅做存在性/简表；过大只标记不解析。
    vasprun_path = None
    for _cand in sorted(base_dir.iterdir()):
        if _cand.is_file() and _cand.name.upper() == "VASPRUN.XML":
            vasprun_path = _cand
            break
    if vasprun_path is not None:
        size = vasprun_path.stat().st_size
        if size > VASPRUN_MAX_PARSE_BYTES:
            parsed.vasprun = VasprunInfo(source_file=vasprun_path.name,
                                         present=True, size_bytes=size,
                                         truncated=True)
        else:
            try:
                parsed.vasprun = parse_vasprun(
                    vasprun_path.read_text(encoding="utf-8", errors="replace"),
                    source_file=vasprun_path.name)
            except OSError:
                parsed.vasprun = None
        parsed.source_files.append(vasprun_path.name)

    candidates = sorted(child.name for child in base_dir.iterdir()
                        if child.is_file() and child.resolve().parent == base_dir.resolve()
                        and _is_job_log(child.name))
    if job_log is not None:
        if job_log not in candidates:
            raise ValidationError("INVALID_JOB_LOG", "请选择当前计算目录中已识别的作业日志。")
        candidates = [job_log]
    for c in candidates:
        p = base_dir / c
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="replace")
            parsed.job_logs.append(parse_job_log(text, path=c))
            parsed.source_files.append(c)
    return parsed


def _highest_severity(issues: list[Issue]) -> str:
    if not issues:
        return "none"
    return min(issues, key=lambda i: _SEVERITY_ORDER.get(i.severity, 5)).severity.value


def _build_plots(parsed: ParsedRunData) -> dict:
    """按 MVP 7.5 构建结构化数值序列（scf + 磁化）。"""
    analysis = build_magnetic_analysis(parsed)
    mag_series = [{"atom_index": atom["atom_index"], "element": atom["element"],
                   "initial_moment": atom["input_reference"], "final_moment": atom["output_moment"],
                   "tot": atom["output_moment"]} for atom in analysis["atoms"]]
    rows_by_atom: dict = {}
    for evidence_row in analysis["raw_rows"]:
        if evidence_row["axis"] == "x":
            rows_by_atom.setdefault(evidence_row["atom_index"], []).append(evidence_row)
    for row in mag_series:
        evidence_rows = rows_by_atom.get(row["atom_index"], [])
        if len(evidence_rows) == 1 and analysis["status"] != "unsupported":
            row.update({k: evidence_rows[0]["values"].get(k) for k in ("s", "p", "d", "f")})
    # Legacy parsed data without structure/table provenance remain output-only.
    if not mag_series and analysis["status"] != "unsupported":
        mag_series = [{"atom_index": row.get("ion"), **{k: finite(row.get(k)) for k in ("s", "p", "d", "f", "tot")}}
                      for row in parsed.outcar.final_magnetization or []]
    return {
        "scf": build_scf_plot(parsed),
        "magnetization": {"x_label": "原子索引", "y_label": "磁矩 (μB)", "series": mag_series, "analysis": analysis},
    }
def _make_summary(issues: list[Issue]) -> str:
    high = [i for i in issues
            if i.severity in (Severity.CRITICAL, Severity.HIGH)]
    med = [i for i in issues if i.severity == Severity.MEDIUM]
    if high:
        return (f"发现 {len(high)} 个高严重度问题（{', '.join(i.rule_id for i in high[:3])}），"
                f"另有 {len(med)} 个中等问题，请优先处理后再提交计算。")
    if issues:
        return f"发现 {len(issues)} 个问题（均为中/低严重度），运行基本正常。"
    return "未发现明显问题，运行健康。"


class DiagnosisService:
    """编排 解析 → 规则 → 修复 → next_step → 报告。"""

    def __init__(self) -> None:
        self._engine = DiagnosisEngine()
        self._engine.register_all(all_rules())
        self._fixer = FixGenerator()
        self._reporter = ReportGenerator()

    def run_record(self, record, *, selected_root=None, job_log=None, llm_explanation=False, settings=None):
        root = record.resolve_run_root(selected_root)
        directory = record.base_dir / root
        # Upload lists use archive-relative paths; the run parser consumes local basenames.
        if root != "." and job_log and job_log.startswith(root + "/"):
            job_log = job_log[len(root) + 1:]
        parsed = _load_parsed(directory, job_log)
        result, body, files = self.run_diagnosis(parsed, directory, llm_explanation, settings,
                                                 display_root=root)
        result.diagnosis_id = record.diagnosis_id
        record.selected_root = root
        record.result = result
        record.report_text = body
        record.report_metadata = result.report
        record.fix_files = {result.recommended_fixes[0].fix_id: files} if result.recommended_fixes and files else {}
        delivery, _, record.fix_files = record.fix_delivery()
        record.diagnosis_status = "succeeded"
        return result, delivery

    def run_diagnosis(self, parsed: ParsedRunData,
                      base_dir: Path, llm_explanation: bool = False,
                      settings=None, *, display_root: Optional[str] = None):
        issues = self._engine.run(parsed)

        fix: Optional[RecommendedFix] = None
        fix_files: dict[str, str] = {}
        incar_text = "\n".join(parsed.incar.raw_lines)
        try:
            fix, fix_files = self._fixer.generate(
                parsed=parsed, issues=issues,
                incar_text=incar_text)
        except Exception:
            # Candidate delivery is optional; preserve deterministic issues/report.
            fix = RecommendedFix(
                fix_id=_new_fix_id([i.issue_id for i in issues]),
                issue_ids=[i.issue_id for i in issues], target_file="INCAR",
                fix_status=FixStatus.UNAVAILABLE,
                **fix_reason_fields("generation_failed"),
            )
        fixes = [fix] if fix is not None else []

        nxt = compute_next_step(issues=issues, fixes=fixes)
        detected = detect_files(base_dir, recursive=False)
        if display_root is not None:
            detected.root = display_root
        result = DiagnosisResult(
            diagnosis_id="",
            diagnosis_status=DiagnosisStatus.SUCCEEDED,
            summary=_make_summary(issues),
            detected_run=detected,
            issues=issues,
            recommended_fixes=fixes,
            missing_evidence=list(parsed.incar.unknown),
            next_step=nxt,
            plots=_build_plots(parsed),
            provenance=Provenance(
                parser_version="0.1.1", rule_set_version="0.1.1",
                vasp_version=parsed.outcar.vasp_version,
                vasp_binary_hint=parsed.outcar.vasp_binary_hint,
                calculation_mode=parsed.outcar.calculation_mode or CalculationMode(),
                llm_used=False, mode=ModeKind.RULE_BASED,
            ),
        )
        packages = {fix.fix_id: fix_files} if fix is not None and fix_files else {}
        delivery, result.recommended_fixes, valid = assess_fix_delivery(result, packages, incar_text)
        for key, value in delivery.items():
            setattr(result, key, value)
        fix_files = valid.get(fix.fix_id, {}) if fix is not None else {}
        if llm_explanation:
            explainer = get_explainer(settings)
            if explainer is not None:
                try:
                    result.llm_explanation = explainer.explain(result)
                    result.provenance.llm_used = True
                    result.provenance.mode = ModeKind.RULE_PLUS_LLM
                except Exception:
                    result.llm_explanation = None

        body, meta = self._reporter.generate(result)
        result.report = meta
        return result, body, fix_files
