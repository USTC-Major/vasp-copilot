"""VASP-Copilot -> BE-A workflow endpoints (IR-01/IR-03/IR-05).

POST /workflows/plan      - recipe combination preview + pending confirmations
POST /workflows/generate  - run BE-A generation pipeline, cache bundle
GET  /workflows/{id}      - plan/status/revision/file_tree metadata (design 6.6)
GET  /workflows/{id}/download - deterministic zip bundle

Requests may carry a ``structure_id`` (from /structure/analyze), a
``diagnosis_id`` (mapped from the stored run POSCAR), or an explicit
``workflow.structure``. ``generate`` may also replay a previously planned
``workflow_id`` (frontend sends only ``{workflow_id}``)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.input_validation import InputValidationError, TEXT_LIMIT
from backend.app.schemas.generation import (
    DftuSettings,
    MaterialAssumptions,
    ParameterPatch,
    PotcarConfig,
    SchedulerSettings,
    StructureContext,
    WorkflowGenerateRequest,
)
from backend.app.schemas.recipe import (
    ElectronicType,
    PrecisionLevel,
    TaskType,
)
from backend.app.schemas.structure import build_structure_summary, to_structure_context, validated_structure_context
from ...llm import get_explainer
from backend.app.workflow.nl_planner import (
    LlmWorkflowPlanner,
    NlPlan,
    build_default_plan,
)
from backend.app.services.workflow_service import WorkflowService

from ...core.errors import ConflictError, NotFoundError, ValidationError
from ...schemas.api import ApiEnvelope
from .deps import file_store, get_request_id, settings, store

router = APIRouter()
workflow_service = WorkflowService(
    potcar_prepared=settings.feature_flags.potcar_concat,
    file_store=file_store,
)


class WorkflowConfig(BaseModel):
    """WorkflowGenerateRequest relaxed request mirror.

    ``structure`` is optional so clients may rely on ``structure_id`` /
    ``diagnosis_id``; the resolver fills it in before building the strict
    request."""

    model_config = ConfigDict(extra="ignore")

    workflow_id: str = "wf_local"
    sample_name: Optional[str] = None
    structure: Optional[StructureContext] = None
    requested_tasks: List[TaskType] = Field(default_factory=lambda: [TaskType.RELAX])
    goal_text: Optional[str] = None
    material_assumptions: MaterialAssumptions = Field(default_factory=MaterialAssumptions)
    precision: PrecisionLevel = PrecisionLevel.STANDARD
    dftu: DftuSettings = Field(default_factory=DftuSettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    patches: List[ParameterPatch] = Field(default_factory=list)
    element_initial_moments: Dict[str, float] = Field(default_factory=dict)
    # Legacy input is accepted for compatibility, but the API replaces it with
    # the effective server capability before planning or generating.
    enable_band_workflow: bool = False
    confirm: bool = True
    potcar: PotcarConfig = Field(default_factory=PotcarConfig)

    def to_request(self, structure: StructureContext) -> WorkflowGenerateRequest:
        return WorkflowGenerateRequest(
            workflow_id=self.workflow_id,
            sample_name=self.sample_name,
            structure=structure,
            requested_tasks=self.requested_tasks,
            goal_text=self.goal_text,
            material_assumptions=self.material_assumptions,
            precision=self.precision,
            dftu=self.dftu,
            scheduler=self.scheduler,
            patches=self.patches,
            element_initial_moments=self.element_initial_moments,
            enable_band_workflow=self.enable_band_workflow,
            confirm=self.confirm,
            potcar=self.potcar,
        )


class WorkflowApiRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    workflow_id: Optional[str] = None
    diagnosis_id: Optional[str] = None
    structure_id: Optional[str] = None
    goals: Optional[List[str]] = None
    assumptions: Optional[Dict[str, Any]] = None
    patches: Optional[List[ParameterPatch]] = None
    workflow: Optional[WorkflowConfig] = None
    potcar: Optional[PotcarConfig] = None


def _new_workflow_id() -> str:
    return "wf_" + uuid.uuid4().hex[:8]


def _map_goals(goals: Optional[List[str]]) -> List[TaskType]:
    """Map free-form goal/task names to TaskType (unknowns ignored).

    Defaults to a relax workflow when nothing maps."""
    if not goals:
        return [TaskType.RELAX]
    tasks: List[TaskType] = []
    for goal in goals:
        try:
            tasks.append(TaskType(goal.strip().lower()))
        except ValueError:
            continue
    return tasks or [TaskType.RELAX]


def _map_assumptions(assumptions: Optional[Dict[str, Any]]) -> MaterialAssumptions:
    material = MaterialAssumptions()
    precision = PrecisionLevel.STANDARD
    if not assumptions:
        return material
    raw_type = assumptions.get("electronic_type")
    if raw_type in {member.value for member in ElectronicType}:
        material.electronic_type = ElectronicType(raw_type)
    material.magnetic = bool(assumptions.get("magnetic", False))
    material.soc = bool(assumptions.get("soc", False))
    raw_precision = assumptions.get("precision")
    if raw_precision in {member.value for member in PrecisionLevel}:
        precision = PrecisionLevel(raw_precision)
    material.precision = precision
    return material


def _read_structure_text(base_dir: Path):
    """Return (text, source_name) for POSCAR/CONTCAR, else (None, None)."""
    for names in (("POSCAR", "poscar"), ("CONTCAR", "CONTCAR-", "contcar")):
        for name in names:
            target = base_dir / name
            if target.is_file():
                try:
                    if target.stat().st_size > TEXT_LIMIT:
                        raise ValidationError("INPUT_SIZE_INVALID", "诊断结构文件超过本轮 2 MiB 上限")
                    return target.read_text(encoding="utf-8"), name
                except UnicodeDecodeError as exc:
                    raise ValidationError("INPUT_ENCODING_INVALID", "诊断结构文件不是有效 UTF-8") from exc
                except OSError:
                    return None, None
    return None, None


def _structure_from_diagnosis(diagnosis_id: str) -> StructureContext:
    """IR-05: map a stored doctor run structure to a BE-A StructureContext."""
    record = store.get(diagnosis_id)
    text, source = _read_structure_text(record.base_dir / record.resolve_run_root())
    if text is None:
        raise NotFoundError(
            "STRUCTURE_NOT_FOUND",
            "no POSCAR/CONTCAR found for diagnosis_id",
        )
    try:
        from backend.input_validation import validate_poscar
        parsed = validate_poscar(text)
        summary = build_structure_summary(
            poscar_text=text, elements=list(parsed.elements),
            counts=list(parsed.counts), source_file=source or "POSCAR",
            structure_id=diagnosis_id, validated=parsed,
        )
    except InputValidationError as exc:
        raise ValidationError(exc.code, str(exc)) from exc
    return to_structure_context(summary)


def _structure_from_file_store(structure_id: str) -> StructureContext:
    record = file_store.get_structure(structure_id)
    return to_structure_context(record.summary)


def _resolve_workflow(req: WorkflowApiRequest, config: WorkflowConfig) -> WorkflowGenerateRequest:
    config.enable_band_workflow = settings.feature_flags.band_feature
    def build(structure: StructureContext) -> WorkflowGenerateRequest:
        try:
            return config.to_request(validated_structure_context(structure))
        except InputValidationError as exc:
            raise ValidationError(exc.code, str(exc)) from exc
    if req.structure_id:
        return build(_structure_from_file_store(req.structure_id))
    if config.structure is not None and config.structure.poscar_text:
        # A direct client structure may carry arbitrary source metadata.
        return build(config.structure.model_copy(update={"source_material_id": None,
                                                          "catalysis_binding": None,
                                                          "surface_policy": None}))
    if req.diagnosis_id:
        return build(_structure_from_diagnosis(req.diagnosis_id))
    raise ConflictError(
        "STRUCTURE_REQUIRED",
        "provide workflow.structure, structure_id, or a diagnosis_id with a POSCAR",
    )


@router.post("/workflows/plan", response_model=ApiEnvelope, tags=["workflows"])
async def plan(
    req: WorkflowApiRequest,
    request: Request,
    x_request_id: str = Depends(get_request_id),
) -> ApiEnvelope:
    config = req.workflow or WorkflowConfig()
    if req.workflow_id and not req.structure_id and not req.diagnosis_id and not config.structure:
        workflow = workflow_service.replay_request(req.workflow_id)
        updates = {'enable_band_workflow': settings.feature_flags.band_feature}
        if req.patches is not None:
            updates['patches'] = req.patches
        elif req.workflow is not None and 'patches' in req.workflow.model_fields_set:
            updates['patches'] = config.patches
        if req.potcar is not None:
            updates['potcar'] = req.potcar
        elif req.workflow is not None and 'potcar' in req.workflow.model_fields_set:
            updates['potcar'] = config.potcar
        workflow = workflow.model_copy(update=updates)
        data = workflow_service.plan(workflow)
        data.update(workflow_id=workflow.workflow_id, status='needs_confirmation' if data['needs_confirmation'] else 'planned')
        data['workflow_status'] = data['status']
        return ApiEnvelope(request_id=x_request_id, data=data)
    config.workflow_id = req.workflow_id or _new_workflow_id()
    if req.potcar is not None:
        config.potcar = req.potcar
    if req.patches is not None:
        config.patches = req.patches
    if req.goals:
        config.requested_tasks = _map_goals(req.goals)
        config.goal_text = "、".join(req.goals)
    if req.assumptions:
        config.material_assumptions = _map_assumptions(req.assumptions)
        config.precision = _map_assumptions(req.assumptions).precision
    workflow = _resolve_workflow(req, config)
    data: Dict[str, Any] = workflow_service.plan(workflow)
    data["workflow_id"] = workflow.workflow_id
    data["status"] = "needs_confirmation" if data["needs_confirmation"] else "planned"
    # design 6.4 uses workflow_status field name; keep in parallel with status.
    data["workflow_status"] = data["status"]
    return ApiEnvelope(request_id=x_request_id, data=data)


@router.post("/workflows/generate", response_model=ApiEnvelope, tags=["workflows"])
def generate(
    req: WorkflowApiRequest,
    request: Request,
    x_request_id: str = Depends(get_request_id),
) -> ApiEnvelope:
    workflow: WorkflowGenerateRequest
    config = req.workflow or WorkflowConfig()
    if not req.structure_id and not req.diagnosis_id and not config.structure:
        # Frontend calls generate with only {workflow_id}: replay the plan request.
        if req.workflow_id:
            workflow = workflow_service.replay_request(req.workflow_id)
            workflow = workflow.model_copy(update={
                "enable_band_workflow": settings.feature_flags.band_feature,
            })
            patches = req.patches if req.patches is not None else (config.patches if req.workflow is not None and 'patches' in config.model_fields_set else None)
            if patches is not None:
                workflow = workflow.model_copy(update={"patches": patches})
            if req.potcar is not None:
                workflow = workflow.model_copy(update={'potcar': req.potcar})
            elif req.workflow is not None and 'potcar' in config.model_fields_set:
                workflow = workflow.model_copy(update={'potcar': config.potcar})
        else:
            raise ConflictError(
                "STRUCTURE_REQUIRED",
                "provide structure or a previously planned workflow_id",
            )
    else:
        if req.workflow_id:
            config.workflow_id = req.workflow_id
        if req.potcar is not None:
            config.potcar = req.potcar
        if req.patches is not None:
            config.patches = req.patches
        if req.structure_id:
            config.workflow_id = req.workflow_id or _new_workflow_id()
            if req.goals:
                config.requested_tasks = _map_goals(req.goals)
            if req.assumptions:
                config.material_assumptions = _map_assumptions(req.assumptions)
        workflow = _resolve_workflow(req, config)
    toolbox = getattr(request.app.state, 'toolbox', None)
    potcar_service = getattr(toolbox, 'potcar', None)
    data = workflow_service.generate(workflow, potcar_service=potcar_service)
    workflow_id = data["workflow_id"]
    data["download_url"] = f"/api/v1/workflows/{workflow_id}/download"
    return ApiEnvelope(request_id=x_request_id, data=data)


@router.post('/workflows/{workflow_id}/potcar/preview', response_model=ApiEnvelope, tags=['workflows'])
def potcar_preview(workflow_id: str, payload: dict, request: Request,
                   x_request_id: str = Depends(get_request_id)) -> ApiEnvelope:
    toolbox = getattr(request.app.state, 'toolbox', None)
    potcar_service = getattr(toolbox, 'potcar', None)
    if potcar_service is None:
        raise ConflictError('POTCAR_SERVICE_UNAVAILABLE', '本地赝势服务不可用；请恢复后重试', True)
    try:
        data = workflow_service.potcar_preview(workflow_id, payload, potcar_service)
    except (OSError, ValueError, TypeError, KeyError):
        from backend.toolbox.contracts import ToolboxError
        raise ToolboxError('POTCAR_STORE_INVALID', '本地赝势库状态无法读取；请检查状态目录后重试', 503, True) from None
    return ApiEnvelope(request_id=x_request_id, data=data)


@router.get("/workflows/recent", response_model=ApiEnvelope, tags=["workflows"])
async def recent_workflows(
    limit: int = Query(default=10, ge=1, le=20),
    x_request_id: str = Depends(get_request_id),
) -> ApiEnvelope:
    """List live in-memory workflow summaries without extending their TTL."""
    return ApiEnvelope(request_id=x_request_id, data={
        "source": "workflows",
        "retention": "ttl",
        "records": workflow_service.list_recent(limit=limit),
    })


@router.get("/workflows/{workflow_id}", tags=["workflows"])
async def get_workflow(
    workflow_id: str,
    request: Request,
    x_request_id: str = Depends(get_request_id),
) -> ApiEnvelope:
    """Design 6.6: plan/status/revision/confirmations/file_tree metadata."""
    data = workflow_service.get_workflow(workflow_id)
    return ApiEnvelope(request_id=x_request_id, data=data)


@router.get("/workflows/{workflow_id}/download", tags=["workflows"])
async def download(
    workflow_id: str,
    request: Request,
    x_request_id: str = Depends(get_request_id),
) -> Response:
    artifact = workflow_service.get_artifact(workflow_id)
    return Response(
        content=artifact.zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="vasp_workflow_{workflow_id}.zip"'
        },
    )


@router.post("/workflows/plan_from_nl", response_model=ApiEnvelope, tags=["workflows"])
async def plan_from_nl(
    req: WorkflowApiRequest,
    request: Request,
    x_request_id: str = Depends(get_request_id),
) -> ApiEnvelope:
    """方案 A：用户自然语言需求 -> LLM 解析 -> 复用规则管线出计划（不写文件）。

    LLM 仅把自然语言需求解析为 requested_tasks/assumptions/patches，
    文件生成仍走既有 preview_plan/generate 确定性管线，原始文件不进 prompt。
    LLM 不可用/非法输出时降级为默认计划（degraded=true）。
    """
    goals_text = (req.goals or [""])[0] if req.goals else (req.workflow.goal_text if req.workflow else "")
    if not req.structure_id:
        raise ConflictError("STRUCTURE_REQUIRED", "provide structure_id for AI planning")
    record = file_store.get_structure(req.structure_id)
    # Validate legacy persisted structures before even constructing a model call.
    # The model sees only metadata derived from the actual source POSCAR.
    try:
        trusted = validated_structure_context(to_structure_context(record.summary))
        summary = build_structure_summary(
            poscar_text=trusted.poscar_text,
            elements=list(trusted.elements), counts=list(trusted.counts),
            source_file=record.summary.source_file,
            structure_id=req.structure_id,
            source_material_id=record.summary.source_material_id,
        )
    except InputValidationError as exc:
        raise ValidationError(exc.code, str(exc)) from exc

    explainer = settings and get_explainer(settings)
    planner = LlmWorkflowPlanner(explainer=explainer)
    nl_plan: Optional[NlPlan] = None
    requires_confirmation = True
    degraded = False
    if explainer is not None:
        try:
            nl_plan = planner.plan(summary, goals_text, enable_band_workflow=settings.feature_flags.band_feature)
        except Exception:  # noqa: BLE001 - LLM 调用失败降级
            nl_plan = None
    if nl_plan is None:
        degraded = True
        nl_plan = build_default_plan(summary, goals_text)

    # 映射 NLP 计划到 WorkflowConfig -> WorkflowGenerateRequest
    config = WorkflowConfig(
        workflow_id=req.workflow_id or _new_workflow_id(),
        sample_name=req.workflow.sample_name if req.workflow else None,
        requested_tasks=[TaskType(t) for t in nl_plan.requested_tasks],
        goal_text=goals_text,
        material_assumptions=MaterialAssumptions(
            electronic_type=ElectronicType(nl_plan.assumptions.get("electronic_type", "unknown")),
            magnetic=nl_plan.assumptions.get("magnetic", False),
            soc=nl_plan.assumptions.get("soc", False),
            precision=PrecisionLevel(nl_plan.assumptions.get("precision", "standard")),
        ),
        patches=nl_plan.patches[:],
        enable_band_workflow=settings.feature_flags.band_feature,
        confirm=True,
    )
    workflow = _resolve_workflow(req, config)
    data = workflow_service.plan(workflow)
    data["workflow_id"] = workflow.workflow_id
    data["status"] = "needs_confirmation" if data["needs_confirmation"] else "planned"
    data["workflow_status"] = data["status"]
    data["ai"] = {
        "enabled": explainer is not None,
        "degraded": degraded,
        "user_needs": goals_text,
        "requested_tasks": nl_plan.requested_tasks,
        "explanations": nl_plan.step_explanations,
    }
    return ApiEnvelope(request_id=x_request_id, data=data)
