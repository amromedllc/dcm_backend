import os
from copy import copy
from functools import wraps
from inspect import signature
from types import SimpleNamespace

from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction
from django_tenants.utils import get_public_schema_name, schema_context
from ninja import Router, File, Form
from ninja.errors import HttpError
from ninja.files import UploadedFile
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image

from apps.accounts.api import _same_practice_q
from apps.accounts.auth import partner_auth
from apps.accounts.permissions import require_permission, require_superadmin_or_delegated
from apps.central_library.models import (
    CentralProgram, CentralProgramFolder, CentralTarget,
    ChangelogEntry, KnowledgeBaseMedia, KnowledgeBaseModule, KnowledgeBaseTopic,
)
from shared import ai_client
from shared.ai_client import AIError
from shared.html_sanitize import sanitize_kb_html
from apps.central_library.settings_service import (
    validate_setting_links, sync_legacy_links, apply_program_settings, pull_links, pull_setting,
)
from .data_protection import (
    MESSAGE as DATA_PROTECTION_MESSAGE, guard_target_changes, protected_target_ids,
    scoring_signature, template_has_history,
)
from .assessment_draft import generate_assessment_draft, normalize_assessment_draft
from apps.clients.id_aliases import client_identifier_aliases
from .program_draft import generate_program_draft
from shared.uploads import (
    IMAGE_CONTENT_TYPES, VIDEO_CONTENT_TYPES, validate_image_upload, validate_media_upload,
)
from .models import (
    Program, ProgramMaterial, ProgramPrototype, Target, PromptingTemplate,
    WorkflowTemplate,
    Lesson, LessonProgram,
    TreatmentArea, ProgramTag, ProgramDataField, TargetStatus,
    TargetStatusChange, TargetPromptLevelChange, ProgramFolder,
    ProgramModule, ProgramSubmodule, TargetSubItem, TargetSubItemStatusChange,
    SavedTableView, SubTargetMeasurementType,
    allowed_measurements, default_measurement, TIMER_TARGET_TYPES,
)
from .schemas import (
    ProgramPrototypeSchema, ProgramPrototypeRequest, ProgramPrototypeUpdateRequest,
    AssessmentDraftRequest, AssessmentDraftSchema, ProgramDraftRequest, ProgramDraftSchema,
    ProgramSchema, ProgramListSchema, ProgramCreateRequest, ProgramUpdateRequest, ProgramMaterialSchema,
    TargetSchema, TargetCreateRequest, TargetUpdateRequest,
    BulkUpdateTargetsRequest, BulkUpdateResult, ReorderTargetsRequest,
    ReorderModulesRequest, ReorderSubmodulesRequest,
    PromptingTemplateSchema, PromptingTemplateCreateRequest, PromptingTemplateUpdateRequest,
    WorkflowTemplateSchema, WorkflowTemplateCreateRequest, WorkflowTemplateUpdateRequest,
    LessonSchema, LessonCreateRequest, LessonUpdateRequest, AddProgramToLessonRequest,
    LessonProgramSchema,
    OrgProgramSchema, OrgProgramCreateRequest, AssignOrgProgramRequest,
    AssignOrgProgramBulkRequest, DuplicateOrgProgramRequest, SetOrgProgramLockRequest,
    ProgramFolderSchema, ProgramFolderRequest, SetProgramFolderRequest,
    CentralProgramFolderSchema, CentralProgramFolderRequest, ImportCentralFolderResult,
    CentralProgramRequest, CentralProgramUpdateRequest,
    CentralTargetSchema, CentralTargetRequest, CentralTargetUpdateRequest,
    TreatmentAreaSchema, TreatmentAreaRequest,
    ProgramTagSchema, ProgramTagRequest,
    ProgramDataFieldSchema, ProgramDataFieldRequest,
    TargetStatusChangeSchema, TargetPromptLevelChangeSchema,
    ClientTargetStatusChangeSchema, ClientProgramAuditSchema,
    TargetStatusSchema, TargetStatusRequest, TargetStatusUpdateRequest,
    ProgramModuleSchema, ProgramModuleRequest, ProgramSubmoduleSchema, ProgramSubmoduleRequest,
    SavedTableViewSchema, SavedTableViewCreateRequest,
    ChangelogEntrySchema, ChangelogEntryRequest, ChangelogEntryUpdateRequest,
    KnowledgeBaseMediaSchema,
    KnowledgeBaseModuleSchema, KnowledgeBaseModuleRequest, KnowledgeBaseModuleUpdateRequest,
    KnowledgeBaseTopicSchema, KnowledgeBaseTopicRequest, KnowledgeBaseTopicUpdateRequest,
    ProgramSimulateRequest, ProgramSimulateResponse,
)
from .services import simulate_program

router = Router(auth=partner_auth)


def _require_supervisor(request):
    if request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Supervisor or admin access required')


# Menu-permission gates for client programs. The permission matrix (Admin → Privileges) is the single source
# of truth: the frontend hides buttons from it, and these make the API refuse the same requests.
_PROGRAM_READ_PERMISSIONS = (
    'client_programs', 'client_sessions', 'session_start', 'client_progress', 'client_history', 'client_report',
)


def _require_client_programs(request, action: str) -> None:
    """action: 'create' | 'edit' | 'delete' — for endpoints that only ever concern a client's programs."""
    require_permission(request, f'client_programs_{action}')


def _require_program_write(request, action: str) -> None:
    """Early gate for endpoints on an existing program: either kind of programs permission. The exact one
    (client_programs_* or org_programs_*) is enforced by _check_program_write once the program is loaded."""
    _require_any_permission(request, (f'client_programs_{action}', f'org_programs_{action}'))


def _atomic_program_edit(view):
    """Authorize edits before opening the mutation transaction."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        _require_program_write(request, 'edit')
        with transaction.atomic():
            from .instruction_versions import ensure_instruction_revision
            arguments = signature(view).bind(request, *args, **kwargs).arguments
            program_id = arguments.get('program_id')
            if program_id is None and 'target_id' in arguments:
                program_id = _get_target_or_404(request, arguments['target_id']).program_id
            if program_id is None and 'material_id' in arguments:
                material = ProgramMaterial.objects.filter(pk=arguments['material_id']).first()
                if material is None:
                    raise HttpError(404, 'Learning material not found')
                program_id = material.program_id
            program = _get_program_or_404(request, program_id)
            _check_program_write(request, program, 'edit')
            ensure_instruction_revision(program.pk)
            result = view(request, *args, **kwargs)
            ensure_instruction_revision(program.pk, request.user)
            return result
    return wrapped


def _atomic_prompting_instruction_edit(action):
    """Capture affected client packages before and after a shared prompt edit."""
    def decorate(view):
        @wraps(view)
        def wrapped(request, template_id, *args, **kwargs):
            _require_settings_permission(request, f'settings_prompting_templates_{action}')
            if not _settings_qs(PromptingTemplate, request).filter(pk=template_id).exists():
                raise HttpError(404, 'Template not found')
            from .instruction_versions import ensure_instruction_revision
            with transaction.atomic():
                program_ids = list(Program.objects.filter(
                    models.Q(prompting_template_id=template_id) | models.Q(targets__prompting_template_id=template_id),
                    is_template=False).order_by('id').values_list('id', flat=True).distinct())
                for program_id in program_ids:
                    ensure_instruction_revision(program_id)
                result = view(request, template_id, *args, **kwargs)
                for program_id in program_ids:
                    ensure_instruction_revision(program_id, request.user)
                return result
        return wrapped
    return decorate


def _check_program_write(request, program: Program, action: str) -> None:
    """Library (template) programs need org_programs_<action>; a client's programs need client_programs_<action>."""
    require_permission(request, f"{'org' if program.is_template else 'client'}_programs_{action}")
    if action == 'edit' and program.is_locked:
        raise HttpError(423, 'This program is locked. Unlock it before making changes.')


def _require_any_permission(request, permissions: tuple[str, ...]) -> None:
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    organization = resolve_permission_organization(request)
    if not any(user_has_permission(request.user, organization, p) for p in permissions):
        raise HttpError(403, 'Insufficient permissions')


def _require_program_read(request) -> None:
    """Reading a client's programs and targets: the Programs menu, or the screens that run or report on them."""
    _require_any_permission(request, _PROGRAM_READ_PERMISSIONS)


def _require_org_program_read(request) -> None:
    """Program Library: its own menu, or anyone who can add programs to a client (the 'From Library' picker)."""
    _require_any_permission(request, ('org_programs_view', 'org_programs_create', 'org_programs_edit', 'client_programs_create'))


def _accessible_external_client_ids(request) -> set[int]:
    from apps.clients.api import _get_accessible_clients

    ids: set[int] = set()
    for client_id, external_id in _get_accessible_clients(request).values_list('id', 'external_id'):
        ids.add(client_id)
        if external_id:
            try:
                ids.add(int(external_id))
            except (TypeError, ValueError):
                pass
    return ids


def _program_accessible(request, program: Program) -> bool:
    """Client-bound programs are scoped by practice/assignment (see
    _accessible_external_client_ids); org-level template programs have no
    external_client_id at all, so they're scoped the same way _org_qs scopes
    them — by the creating admin's facility — instead of always failing the
    client check and 404ing (which is what happened before this branch:
    every /org-programs detail open 404'd since a template's
    external_client_id is always None)."""
    if program.is_template:
        return (
            program.created_by_id is not None
            and program.created_by.external_admin_id == request.user.external_admin_id
        )
    return program.external_client_id in _accessible_external_client_ids(request)


def _get_program_or_404(request, program_id: int) -> Program:
    try:
        program = Program.objects.select_related('created_by').get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    if not _program_accessible(request, program):
        raise HttpError(404, 'Program not found')
    return program


def _get_target_or_404(request, target_id: int) -> Target:
    try:
        target = Target.objects.select_related('program', 'program__created_by').get(id=target_id)
    except Target.DoesNotExist:
        raise HttpError(404, 'Target not found')
    if not _program_accessible(request, target.program):
        raise HttpError(404, 'Target not found')
    return target


def _assert_client_accessible(request, client_id: int) -> None:
    if client_id not in _accessible_external_client_ids(request):
        raise HttpError(404, 'Client not found')


def _get_lesson_or_404(request, lesson_id: int) -> Lesson:
    try:
        lesson = Lesson.objects.get(id=lesson_id)
    except Lesson.DoesNotExist:
        raise HttpError(404, 'Lesson not found')
    if lesson.external_client_id not in _accessible_external_client_ids(request):
        raise HttpError(404, 'Lesson not found')
    return lesson


def _validate_lesson_program_ids(request, client_id: int, program_ids: list[int]) -> list[int]:
    if len(set(program_ids)) != len(program_ids):
        raise HttpError(400, 'A playlist cannot contain the same program more than once')
    programs = Program.objects.filter(
        id__in=program_ids,
        external_client_id__in=(
            client_identifier_aliases(client_id) & _accessible_external_client_ids(request)
        ),
    )
    if set(programs.values_list('id', flat=True)) != set(program_ids):
        raise HttpError(400, 'One or more selected programs are not available for this client')
    return program_ids


def _require_settings_permission(request, permission: str):
    """Enforce the fine-grained settings privilege (e.g. settings_tags_create).

    Privileges are the source of truth — do not also require role=admin.
    """
    require_permission(request, permission)


def _settings_qs(model, request, *, include_org_defaults: bool = False):
    """Practice-scoped queryset for shared facility settings (treatment areas,
    tags, statuses, prompting/fading/workflow templates,
    data fields). These carry `created_by` but were previously read/written
    with no practice filter at all — Model.objects.all() — so a TPMS practice
    sharing this org's schema with another practice (see
    tenants.OrganizationTpmsAdminId) could see and edit the other practice's
    configuration. Reuses _same_practice_q exactly as APIKey/User already do,
    reached through created_by since these settings models don't carry
    external_admin_id/organization directly on the row.

    include_org_defaults=True additionally includes created_by=NULL rows —
    ONLY correct for TargetStatus, where NULL means "org-level default
    copied at org-creation time from the platform's DefaultTargetStatus
    templates" (see apps.tenants.services.copy_default_target_statuses_to_org),
    which belongs to every practice in the org's schema. Every other
    settings model's NULL created_by rows are legacy data from before this
    practice filter existed — ownership is simply unknown for those, NOT
    "belongs to everyone" — so defaulting this to True broke practice
    isolation across every settings tab, not just statuses. Leave it False
    unless the model is TargetStatus."""
    qs = model.objects.filter(_same_practice_q(request.user, 'created_by__'))
    if include_org_defaults:
        qs = model.objects.filter(_same_practice_q(request.user, 'created_by__') | models.Q(created_by__isnull=True))
    return qs


def _validate_treatment_area_and_tags(request, treatment_area: str | None, tags: list[str] | None) -> None:
    """treatment_area and tags are free text/JSON on Program, not FKs — but
    they're meant to be drawn from the org's configured TreatmentArea/ProgramTag
    lists (see settings page), so a value that matches neither is almost
    always a typo or a stale client, not an intentional new value."""
    if treatment_area and not _settings_qs(TreatmentArea, request).filter(name=treatment_area).exists():
        raise HttpError(400, f'Unknown treatment_area: {treatment_area}')
    if tags:
        valid = set(_settings_qs(ProgramTag, request).filter(name__in=tags).values_list('name', flat=True))
        invalid = [t for t in tags if t not in valid]
        if invalid:
            raise HttpError(400, f'Unknown tag(s): {", ".join(invalid)}')


def _require_targets(category, targets: list) -> None:
    """A new program must come with at least one target — except Instructions Only programs, which are
    reference material and can't hold any."""
    if category == Program.Category.INSTRUCTIONS_ONLY:
        if targets:
            raise HttpError(400, 'Instructions Only programs cannot have targets — they store reference information only')
    elif not targets:
        raise HttpError(400, 'Add at least one target to the program')


def _validate_template_refs(request, prompting_template_id: int | None, workflow_template_id: int | None) -> None:
    """A prompt-level or workflow template id must exist in this organization — otherwise a stale or
    foreign id would either fail at the database (a 500) or link to another organization's template."""
    if prompting_template_id and not _settings_qs(PromptingTemplate, request).filter(id=prompting_template_id).exists():
        raise HttpError(400, 'Unknown prompt level template')
    if workflow_template_id and not _settings_qs(WorkflowTemplate, request).filter(id=workflow_template_id).exists():
        raise HttpError(400, 'Unknown workflow template')


def _check_unique_name(model, request, name: str, *, exclude_id: int | None = None) -> None:
    """Pre-check for the (practice, name) uniqueness constraint on settings
    entities — gives a clean 409 instead of the IntegrityError a same-name
    insert/update would otherwise raise. Scoped per-practice (see
    _settings_qs) so two practices sharing one org's schema can each have
    their own "Communication" treatment area, "Default" workflow, etc."""
    qs = _settings_qs(model, request).filter(name=name)
    if exclude_id is not None:
        qs = qs.exclude(id=exclude_id)
    if qs.exists():
        raise HttpError(409, f'{model.__name__} named "{name}" already exists')


def _set_single_org_default(model, request, instance) -> None:
    if getattr(instance, 'is_org_default', False):
        _settings_qs(model, request).exclude(id=instance.id).update(is_org_default=False)


def _default_prompting_template_id(request) -> int | None:
    template = _settings_qs(PromptingTemplate, request).filter(is_org_default=True).first()
    return template.id if template else None


def _normalize_hidden_prompt_labels(labels: list[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for label in labels or []:
        clean = str(label).strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


def _requires_prompting_template(measurement_type: str, program: Program | None = None) -> bool:
    if program and program.category == Program.Category.ABC_RECORDING:
        return False
    return measurement_type not in {
        Target.MeasurementType.INSTRUCTIONS,
    }


def _validate_prompting_required(measurement_type: str, prompting_template_id: int | None, program: Program) -> None:
    if _requires_prompting_template(measurement_type, program) and not prompting_template_id:
        raise HttpError(400, 'Prompt level template is required to collect data for this target')


def _is_probe_session_for_target(session, target_id: int) -> bool:
    snapshot = session.program_snapshot or {}
    for program in snapshot.get('programs') or []:
        for target in program.get('targets') or []:
            if target.get('id') == target_id and target.get('status') == 'probe':
                return True
    return False


def _fadeable_level_indexes(template: PromptingTemplate) -> list[int]:
    return [
        idx
        for idx, level in enumerate(template.levels)
        if not level.get('exclude_from_fading')
    ]


def _errorless_prompt_level_index(template: PromptingTemplate) -> int:
    fadeable_indexes = _fadeable_level_indexes(template)
    return fadeable_indexes[-1] if fadeable_indexes else len(template.levels) - 1


def _latest_probe_session(target: Target):
    from apps.sessions.models import SessionRun

    sessions = (
        SessionRun.objects
        .filter(
            status__in=[SessionRun.Status.SUBMITTED, SessionRun.Status.APPROVED],
            trial_events__target_id=target.id,
        )
        .distinct()
        .order_by('-submitted_at', '-started_at', '-id')
    )
    return next((session for session in sessions if _is_probe_session_for_target(session, target.id)), None)


def _last_probe_trial_prompt_level_index(template: PromptingTemplate, target: Target) -> int | None:
    session = _latest_probe_session(target)
    if not session:
        return None

    from apps.sessions.models import TrialEvent

    trial = (
        TrialEvent.objects
        .filter(session_run=session, target_id=target.id)
        .order_by('-recorded_at', '-trial_number', '-id')
        .first()
    )
    if not trial:
        return None
    return next(
        (idx for idx, level in enumerate(template.levels) if level.get('label') == trial.prompt_level_label),
        None,
    )


def _mass_trial_probe_prompt_level_index(template: PromptingTemplate, target: Target, threshold: int) -> int | None:
    session = _latest_probe_session(target)
    if not session:
        return None

    from apps.sessions.models import TrialEvent

    labels = list(
        TrialEvent.objects
        .filter(session_run=session, target_id=target.id)
        .values_list('prompt_level_label', flat=True)
    )
    if not labels:
        return None
    threshold = max(1, threshold)
    for idx in _fadeable_level_indexes(template):
        label = template.levels[idx].get('label')
        if label and labels.count(label) >= threshold:
            return idx
    return None


def _initial_prompt_level_index(template: PromptingTemplate | None, target: Target | None = None) -> int:
    if not template or not template.levels:
        return 0
    settings = template.fading_hint_settings or {}
    strategy = settings.get('initial_prompt_strategy')
    if strategy == 'last_probe_trial' and target:
        idx = _last_probe_trial_prompt_level_index(template, target)
        return idx if idx is not None else _errorless_prompt_level_index(template)
    if strategy == 'mass_trial_probe' and target:
        idx = _mass_trial_probe_prompt_level_index(template, target, int(settings.get('probe_threshold') or 1))
        return idx if idx is not None else _errorless_prompt_level_index(template)
    if strategy == 'errorless':
        return _errorless_prompt_level_index(template)

    label = settings.get('initial_prompt_level')
    if not label and template.fading_hint_mode != PromptingTemplate.FadingHintMode.NONE:
        return _errorless_prompt_level_index(template)
    if not label:
        return 0
    return next((idx for idx, level in enumerate(template.levels) if level.get('label') == label), 0)


def _serialize_saved_view(view: SavedTableView, request) -> dict:
    return {
        'id': view.id,
        'table_key': view.table_key,
        'name': view.name,
        'config': view.config,
        'visibility': view.visibility,
        'roles': view.roles,
        'display_order': view.display_order,
        'created_by_id': view.created_by_id,
        'is_mine': view.created_by_id == request.user.id,
        'created_at': view.created_at,
        'updated_at': view.updated_at,
    }


def _visible_saved_views_qs(request, table_key: str):
    """Views a user may see for a given table: their own (any visibility),
    plus anyone's 'everyone' views, plus 'roles' views naming their role."""
    return _settings_qs(SavedTableView, request).filter(table_key=table_key).filter(
        models.Q(created_by=request.user)
        | models.Q(visibility=SavedTableView.Visibility.EVERYONE)
        | models.Q(visibility=SavedTableView.Visibility.ROLES, roles__contains=[request.user.role])
    )


# Keep these static /programs/* collection routes above /programs/{program_id}.
# Some routing layers match in declaration order, and a dynamic program_id route
# can otherwise shadow /programs/saved-views and surface as a 405 on POST.
@router.get('/programs/saved-views', response=list[SavedTableViewSchema])
def list_saved_views(request, table_key: str):
    qs = _visible_saved_views_qs(request, table_key)
    return [_serialize_saved_view(v, request) for v in qs]


@router.post('/programs/saved-views', response={201: SavedTableViewSchema})
def create_saved_view(request, data: SavedTableViewCreateRequest):
    if data.visibility not in SavedTableView.Visibility.values:
        raise HttpError(400, f'Invalid visibility: {data.visibility}')
    view = SavedTableView.objects.create(
        table_key=data.table_key,
        name=data.name,
        config=data.config,
        visibility=data.visibility,
        roles=data.roles,
        display_order=data.display_order,
        created_by=request.user,
    )
    return 201, _serialize_saved_view(view, request)


@router.delete('/programs/saved-views/{view_id}', response={204: None})
def delete_saved_view(request, view_id: int):
    try:
        view = _settings_qs(SavedTableView, request).get(id=view_id)
    except SavedTableView.DoesNotExist:
        raise HttpError(404, 'Saved view not found')
    if view.created_by_id != request.user.id and request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Only the creator or a supervisor/admin can delete this saved view')
    view.delete()
    return 204, None


def _serialize_knowledge_base_module(module: KnowledgeBaseModule, request=None) -> dict:
    return {
        'id': module.id,
        'slug': module.slug,
        'title': module.title,
        'path': module.path,
        'icon': module.icon,
        'overview': module.overview,
        'video_url': request.build_absolute_uri(module.video.url) if request is not None and module.video else None,
        'video_content_type': module.video_content_type,
        'video_size': module.video_size,
        'audience': module.audience,
        'display_order': module.display_order,
        'is_active': module.is_active,
        'updated_at': module.updated_at,
        'topics': [
            _serialize_knowledge_base_topic(topic, request)
            for topic in module.topics.all()
            if topic.is_active
        ],
    }


@router.get('/knowledge-base/modules', response=list[KnowledgeBaseModuleSchema])
def list_knowledge_base_modules(request):
    with schema_context(get_public_schema_name()):
        modules = (
            KnowledgeBaseModule.objects
            .filter(is_active=True)
            .prefetch_related('topics')
            .order_by('display_order', 'title')
        )
        return [_serialize_knowledge_base_module(module, request) for module in modules]


def _require_superadmin(request) -> None:
    if not request.user.is_superuser:
        raise HttpError(403, 'Superadmin access required')


def _validate_knowledge_base_icon(icon: str) -> None:
    if icon not in KnowledgeBaseModule.Icon.values:
        raise HttpError(400, f'Invalid icon "{icon}"')


def _get_knowledge_base_module_or_404(module_id: int) -> KnowledgeBaseModule:
    try:
        return KnowledgeBaseModule.objects.prefetch_related('topics').get(id=module_id)
    except KnowledgeBaseModule.DoesNotExist:
        raise HttpError(404, 'Knowledge base article not found')


def _get_knowledge_base_topic_or_404(topic_id: int) -> KnowledgeBaseTopic:
    try:
        return KnowledgeBaseTopic.objects.select_related('module').get(id=topic_id)
    except KnowledgeBaseTopic.DoesNotExist:
        raise HttpError(404, 'Knowledge base topic not found')


def _serialize_knowledge_base_topic(topic: KnowledgeBaseTopic, request=None) -> dict:
    return {
        'id': topic.id,
        'title': topic.title,
        'summary': topic.summary,
        'items': topic.items,
        'video_url': request.build_absolute_uri(topic.video.url) if request is not None and topic.video else None,
        'video_content_type': topic.video_content_type,
        'video_size': topic.video_size,
        'display_order': topic.display_order,
    }


MAX_KNOWLEDGE_BASE_VIDEO_BYTES = 100 * 1024 * 1024


def _validate_knowledge_base_video_upload(file: UploadedFile) -> None:
    if file.size > MAX_KNOWLEDGE_BASE_VIDEO_BYTES:
        raise HttpError(400, 'Knowledge base videos must be under 100MB')
    validate_media_upload(file, 'video')


@router.get('/superadmin/knowledge-base/modules', response=list[KnowledgeBaseModuleSchema])
def superadmin_list_knowledge_base_modules(request):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        modules = (
            KnowledgeBaseModule.objects
            .prefetch_related('topics')
            .order_by('display_order', 'title')
        )
        return [_serialize_knowledge_base_module(module, request) for module in modules]


@router.post('/superadmin/knowledge-base/modules', response={201: KnowledgeBaseModuleSchema})
def superadmin_create_knowledge_base_module(request, data: KnowledgeBaseModuleRequest):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    _validate_knowledge_base_icon(data.icon)
    with schema_context(get_public_schema_name()):
        module = KnowledgeBaseModule.objects.create(
            slug=data.slug,
            title=data.title,
            path=data.path,
            icon=data.icon,
            overview=sanitize_kb_html(data.overview),
            audience=data.audience,
            display_order=data.display_order,
            is_active=data.is_active,
            created_by=request.user,
        )
        return 201, _serialize_knowledge_base_module(module, request)


@router.get('/superadmin/knowledge-base/modules/{module_id}', response=KnowledgeBaseModuleSchema)
def superadmin_get_knowledge_base_module(request, module_id: int):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        return _serialize_knowledge_base_module(_get_knowledge_base_module_or_404(module_id), request)


@router.patch('/superadmin/knowledge-base/modules/{module_id}', response=KnowledgeBaseModuleSchema)
def superadmin_update_knowledge_base_module(request, module_id: int, data: KnowledgeBaseModuleUpdateRequest):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        module = _get_knowledge_base_module_or_404(module_id)
        updates = data.dict(exclude_unset=True)
        if 'icon' in updates:
            _validate_knowledge_base_icon(updates['icon'])
        if 'overview' in updates:
            updates['overview'] = sanitize_kb_html(updates['overview'])
        for field, value in updates.items():
            setattr(module, field, value)
        module.save()
        return _serialize_knowledge_base_module(module, request)


@router.delete('/superadmin/knowledge-base/modules/{module_id}', response={204: None})
def superadmin_delete_knowledge_base_module(request, module_id: int):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        module = _get_knowledge_base_module_or_404(module_id)
        module.delete()
    return 204, None


@router.post('/superadmin/knowledge-base/modules/{module_id}/video', response=KnowledgeBaseModuleSchema)
def superadmin_upload_knowledge_base_video(request, module_id: int, file: UploadedFile = File(...)):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    _validate_knowledge_base_video_upload(file)
    with schema_context(get_public_schema_name()):
        module = _get_knowledge_base_module_or_404(module_id)
        if module.video:
            module.video.delete(save=False)
        module.video = file
        module.video_content_type = file.content_type or ''
        module.video_size = file.size
        module.save(update_fields=['video', 'video_content_type', 'video_size', 'updated_at'])
        return _serialize_knowledge_base_module(module, request)


@router.delete('/superadmin/knowledge-base/modules/{module_id}/video', response=KnowledgeBaseModuleSchema)
def superadmin_delete_knowledge_base_video(request, module_id: int):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        module = _get_knowledge_base_module_or_404(module_id)
        if module.video:
            module.video.delete(save=False)
        module.video = None
        module.video_content_type = ''
        module.video_size = 0
        module.save(update_fields=['video', 'video_content_type', 'video_size', 'updated_at'])
        return _serialize_knowledge_base_module(module, request)


@router.post('/superadmin/knowledge-base/modules/{module_id}/topics', response={201: KnowledgeBaseTopicSchema})
def superadmin_create_knowledge_base_topic(request, module_id: int, data: KnowledgeBaseTopicRequest):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        module = _get_knowledge_base_module_or_404(module_id)
        topic = KnowledgeBaseTopic.objects.create(
            module=module,
            title=data.title,
            summary=sanitize_kb_html(data.summary),
            items=[sanitize_kb_html(item) for item in data.items],
            display_order=data.display_order,
            is_active=data.is_active,
        )
        return 201, _serialize_knowledge_base_topic(topic, request)


@router.patch('/superadmin/knowledge-base/topics/{topic_id}', response=KnowledgeBaseTopicSchema)
def superadmin_update_knowledge_base_topic(request, topic_id: int, data: KnowledgeBaseTopicUpdateRequest):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        topic = _get_knowledge_base_topic_or_404(topic_id)
        updates = data.dict(exclude_unset=True)
        if 'summary' in updates:
            updates['summary'] = sanitize_kb_html(updates['summary'])
        if 'items' in updates:
            updates['items'] = [sanitize_kb_html(item) for item in updates['items']]
        for field, value in updates.items():
            setattr(topic, field, value)
        topic.save()
        return _serialize_knowledge_base_topic(topic, request)


@router.post('/superadmin/knowledge-base/topics/{topic_id}/video', response=KnowledgeBaseTopicSchema)
def superadmin_upload_knowledge_base_topic_video(request, topic_id: int, file: UploadedFile = File(...)):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    _validate_knowledge_base_video_upload(file)
    with schema_context(get_public_schema_name()):
        topic = _get_knowledge_base_topic_or_404(topic_id)
        if topic.video:
            topic.video.delete(save=False)
        topic.video = file
        topic.video_content_type = file.content_type or ''
        topic.video_size = file.size
        topic.save(update_fields=['video', 'video_content_type', 'video_size', 'updated_at'])
        return _serialize_knowledge_base_topic(topic, request)


@router.delete('/superadmin/knowledge-base/topics/{topic_id}/video', response=KnowledgeBaseTopicSchema)
def superadmin_delete_knowledge_base_topic_video(request, topic_id: int):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        topic = _get_knowledge_base_topic_or_404(topic_id)
        if topic.video:
            topic.video.delete(save=False)
        topic.video = None
        topic.video_content_type = ''
        topic.video_size = 0
        topic.save(update_fields=['video', 'video_content_type', 'video_size', 'updated_at'])
        return _serialize_knowledge_base_topic(topic, request)


@router.delete('/superadmin/knowledge-base/topics/{topic_id}', response={204: None})
def superadmin_delete_knowledge_base_topic(request, topic_id: int):
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    with schema_context(get_public_schema_name()):
        topic = _get_knowledge_base_topic_or_404(topic_id)
        topic.delete()
    return 204, None


@router.post('/superadmin/knowledge-base/media', response=KnowledgeBaseMediaSchema)
def superadmin_upload_knowledge_base_media(request, file: UploadedFile = File(...)):
    """Upload an image or video to embed inline in an article/topic's rich
    text (distinct from the single attached module/topic `video`)."""
    require_superadmin_or_delegated(request, 'manage_knowledge_base')
    content_type = file.content_type or ''
    if content_type in IMAGE_CONTENT_TYPES:
        validate_image_upload(file)
        kind = KnowledgeBaseMedia.Kind.IMAGE
    elif content_type in VIDEO_CONTENT_TYPES:
        _validate_knowledge_base_video_upload(file)
        kind = KnowledgeBaseMedia.Kind.VIDEO
    else:
        raise HttpError(400, 'File must be an image or video')

    with schema_context(get_public_schema_name()):
        media = KnowledgeBaseMedia.objects.create(
            file=file,
            kind=kind,
            content_type=content_type,
            file_size=file.size,
            created_by=request.user,
        )
        return {
            'url': request.build_absolute_uri(media.file.url),
            'kind': media.kind,
            'content_type': media.content_type,
        }


def _serialize_changelog_entry(entry: ChangelogEntry) -> dict:
    return {
        'id': entry.id,
        'version': entry.version,
        'title': entry.title,
        'release_date': entry.release_date,
        'body': entry.body,
        'is_published': entry.is_published,
    }


def _get_changelog_entry_or_404(entry_id: int) -> ChangelogEntry:
    try:
        return ChangelogEntry.objects.get(id=entry_id)
    except ChangelogEntry.DoesNotExist:
        raise HttpError(404, 'Changelog entry not found')


@router.get('/changelog', response=list[ChangelogEntrySchema])
def list_changelog_entries(request):
    with schema_context(get_public_schema_name()):
        entries = ChangelogEntry.objects.filter(is_published=True)
        return [_serialize_changelog_entry(entry) for entry in entries]


@router.get('/superadmin/changelog', response=list[ChangelogEntrySchema])
def superadmin_list_changelog_entries(request):
    require_superadmin_or_delegated(request, 'manage_changelog')
    with schema_context(get_public_schema_name()):
        return [_serialize_changelog_entry(entry) for entry in ChangelogEntry.objects.all()]


@router.post('/superadmin/changelog/import-feature-drafts', response=dict)
def superadmin_import_changelog_feature_drafts(request):
    require_superadmin_or_delegated(request, 'manage_changelog')
    from apps.central_library.changelog_notepad import import_notepad
    try:
        return import_notepad(user=request.user)
    except (OSError, ValueError):
        raise HttpError(400, 'The bundled changelog notepad could not be imported')


@router.post('/superadmin/changelog', response={201: ChangelogEntrySchema})
def superadmin_create_changelog_entry(request, data: ChangelogEntryRequest):
    require_superadmin_or_delegated(request, 'manage_changelog')
    with schema_context(get_public_schema_name()):
        entry = ChangelogEntry.objects.create(
            version=data.version.strip(),
            title=data.title,
            release_date=data.release_date,
            body=sanitize_kb_html(data.body),
            is_published=data.is_published,
            created_by=request.user,
        )
        return 201, _serialize_changelog_entry(entry)


@router.patch('/superadmin/changelog/{entry_id}', response=ChangelogEntrySchema)
def superadmin_update_changelog_entry(request, entry_id: int, data: ChangelogEntryUpdateRequest):
    require_superadmin_or_delegated(request, 'manage_changelog')
    with schema_context(get_public_schema_name()):
        entry = _get_changelog_entry_or_404(entry_id)
        updates = data.dict(exclude_unset=True)
        if 'body' in updates:
            updates['body'] = sanitize_kb_html(updates['body'])
        if 'version' in updates:
            updates['version'] = updates['version'].strip()
        for field, value in updates.items():
            setattr(entry, field, value)
        entry.save()
        return _serialize_changelog_entry(entry)


@router.delete('/superadmin/changelog/{entry_id}', response={204: None})
def superadmin_delete_changelog_entry(request, entry_id: int):
    require_superadmin_or_delegated(request, 'manage_changelog')
    with schema_context(get_public_schema_name()):
        _get_changelog_entry_or_404(entry_id).delete()
    return 204, None


PROGRAM_MATERIAL_IMAGE_TYPES = {'image/jpeg', 'image/png'}
PROGRAM_MATERIAL_VIDEO_TYPES = {'video/mp4', 'video/quicktime'}
PROGRAM_MATERIAL_DOCUMENT_TYPES = {
    'application/pdf',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-powerpoint',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
}
MAX_PROGRAM_MATERIAL_IMAGE_BYTES = 5 * 1024 * 1024
MAX_PROGRAM_MATERIAL_VIDEO_BYTES = 100 * 1024 * 1024
MAX_PROGRAM_MATERIAL_DOCUMENT_BYTES = 10 * 1024 * 1024


def _program_material_type_for(file: UploadedFile) -> str:
    content_type = file.content_type or ''
    if content_type in PROGRAM_MATERIAL_IMAGE_TYPES:
        if file.size > MAX_PROGRAM_MATERIAL_IMAGE_BYTES:
            raise HttpError(400, 'Images must be under 5MB')
        validate_image_upload(file, max_bytes=MAX_PROGRAM_MATERIAL_IMAGE_BYTES)
        return ProgramMaterial.MaterialType.IMAGE
    if content_type in PROGRAM_MATERIAL_VIDEO_TYPES:
        if file.size > MAX_PROGRAM_MATERIAL_VIDEO_BYTES:
            raise HttpError(400, 'Videos must be under 100MB')
        return ProgramMaterial.MaterialType.VIDEO
    if content_type in PROGRAM_MATERIAL_DOCUMENT_TYPES:
        if file.size > MAX_PROGRAM_MATERIAL_DOCUMENT_BYTES:
            raise HttpError(400, 'Documents must be under 10MB')
        return ProgramMaterial.MaterialType.DOCUMENT
    allowed = sorted(PROGRAM_MATERIAL_IMAGE_TYPES | PROGRAM_MATERIAL_VIDEO_TYPES | PROGRAM_MATERIAL_DOCUMENT_TYPES)
    raise HttpError(400, f'Learning material must be one of: {", ".join(allowed)}')


def _serialize_program_material(material: ProgramMaterial, request) -> ProgramMaterialSchema:
    return ProgramMaterialSchema(
        id=material.id,
        program_id=material.program_id,
        title=material.title,
        material_type=material.material_type,
        file_url=request.build_absolute_uri(material.file.url),
        content_type=material.content_type,
        file_size=material.file_size,
        uploaded_by=material.created_by.email if material.created_by_id else None,
        created_at=material.created_at,
    )


def _last_run_by_target(target_ids) -> dict:
    """target id -> most recent time data was collected for it (trial or behavior event)."""
    target_ids = list(target_ids)
    if not target_ids:
        return {}
    from apps.sessions.models import BehaviorEvent, TrialEvent
    last: dict = {}
    for model, field in ((TrialEvent, 'recorded_at'), (BehaviorEvent, 'occurred_at')):
        rows = (
            model.objects.filter(target_id__in=target_ids)
            .values_list('target_id')
            .annotate(latest=models.Max(field))
        )
        for target_id, latest in rows:
            if latest and (target_id not in last or latest > last[target_id]):
                last[target_id] = latest
    return last


def _program_last_run(program_target_ids, last_by_target: dict):
    times = [last_by_target[t] for t in program_target_ids if t in last_by_target]
    return max(times) if times else None


def _serialize_program(program: Program, request=None, include_targets: bool = False) -> dict:
    data = {
        'id': program.id,
        'client_id': program.external_client_id,
        'is_locked': program.is_locked,
        'name': program.name,
        'category': program.category,
        'status': program.status,
        'phase': program.phase,
        'treatment_area': program.treatment_area,
        'tags': program.tags,
        'baseline_notes': program.baseline_notes,
        'objective': program.objective,
        'instructions': program.instructions,
        'instructions_html': program.instructions_html,
        'professional_instructions_html': program.professional_instructions_html,
        'custom_field_values': program.custom_field_values,
        'prompting_template_id': program.prompting_template_id,
        'hidden_prompt_level_labels': program.hidden_prompt_level_labels,
        'workflow_template_id': program.workflow_template_id,
        'image_url': _optimized_program_image_url(request, program.image) if request is not None else None,
        'display_order': program.display_order,
        'archived_at': program.archived_at,
        'created_at': program.created_at,
        'updated_at': program.updated_at,
    }
    if include_targets:
        data['targets'] = list(program.targets.all().values(
            'id', 'name', 'status', 'display_order', 'is_visible_to_staff',
            'module_id', 'submodule_id',
        ))
        data['materials'] = [
            _serialize_program_material(material, request)
            for material in program.materials.select_related('created_by')
        ] if request is not None else []
    return data


def _optimized_program_image_url(request, image_field) -> str | None:
    from shared.program_images import program_card_image_url
    return program_card_image_url(request, image_field)


# ---------------------------------------------------------------------------
# Programs
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Rule simulator — read-only dry run of mastery/probe/prompt-fading rules
# against synthetic trial/session data. Never reads or writes Target,
# TargetSubItem, or audit rows, and never accepts/logs patient data (callers
# send only synthetic trial scores/metrics, not client-identifying content).
# Registered before '/programs/{program_id}' so the literal path wins the
# route match (ninja groups same-path operations into one view, so a later
# '/programs/{program_id}' would otherwise swallow this with a 405).
# ---------------------------------------------------------------------------

@router.post('/programs/simulate', response=ProgramSimulateResponse)
def simulate_program_rules(request, data: ProgramSimulateRequest):
    _require_any_permission(request, (
        'settings_workflows_view', 'org_programs_view', 'client_programs',
    ))

    payload = data.dict()

    if data.workflow_template_id is not None:
        try:
            template = _settings_qs(WorkflowTemplate, request).get(id=data.workflow_template_id)
        except WorkflowTemplate.DoesNotExist:
            raise HttpError(404, 'Workflow template not found')
        payload['workflow_phases'] = template.phases
    elif not data.workflow_phases:
        raise HttpError(400, 'Either workflow_template_id or workflow_phases is required')

    if data.prompting_template_id is not None:
        try:
            template = _settings_qs(PromptingTemplate, request).get(id=data.prompting_template_id)
        except PromptingTemplate.DoesNotExist:
            raise HttpError(404, 'Prompting template not found')
        payload['prompting_levels'] = template.levels
        payload['fading_hint_mode'] = template.fading_hint_mode
        payload['fading_hint_settings'] = template.fading_hint_settings
    elif data.prompting_levels:
        payload['fading_hint_mode'] = payload.get('fading_hint_mode') or 'none'
        payload.setdefault('fading_hint_settings', {})
    else:
        payload['prompting_levels'] = []
        payload['fading_hint_mode'] = 'none'
        payload.setdefault('fading_hint_settings', {})

    if not payload.get('initial_status'):
        phases = payload.get('workflow_phases') or []
        payload['initial_status'] = phases[0].get('phase') if phases else None
        if not payload['initial_status']:
            raise HttpError(400, 'initial_status is required when workflow_phases has no phases')

    payload['sessions'] = [s.dict() if hasattr(s, 'dict') else s for s in data.sessions]

    result = simulate_program(payload)
    return result


@router.get('/programs', response=list[ProgramListSchema])
def list_programs(request, client_id: int, category: str | None = None, status: str | None = None, include_archived: bool = False):
    _require_program_read(request)
    qs = Program.objects.filter(
        external_client_id__in=(
            client_identifier_aliases(client_id) & _accessible_external_client_ids(request)
        ),
    )
    if not include_archived:
        qs = qs.filter(archived_at__isnull=True)
    if category:
        qs = qs.filter(category=category)
    if status:
        qs = qs.filter(phase=status)
    result = []
    programs = list(qs.prefetch_related('targets'))
    last_by_target = _last_run_by_target(t.id for p in programs for t in p.targets.all())
    for p in programs:
        targets = list(p.targets.all())
        status_counts: dict[str, int] = {}
        for t in targets:
            status_counts[t.status] = status_counts.get(t.status, 0) + 1
        result.append({
            **_serialize_program(p, request),
            'last_run_at': _program_last_run((t.id for t in targets), last_by_target),
            'target_count': len(targets),
            'target_status_counts': status_counts,
        })
    return result


@router.post('/programs', response={201: ProgramSchema})
def create_program(request, data: ProgramCreateRequest):
    _require_client_programs(request, 'create')
    _assert_client_accessible(request, data.client_id)
    _validate_treatment_area_and_tags(request, data.treatment_area, data.tags)
    _validate_template_refs(request, data.prompting_template_id, data.workflow_template_id)
    _require_targets(data.category, data.targets)
    prompting_template_id = data.prompting_template_id or _default_prompting_template_id(request)
    with transaction.atomic():
        program = Program.objects.create(
            external_client_id=data.client_id,
            name=data.name,
            category=data.category,
            phase=data.phase,
            treatment_area=data.treatment_area,
            tags=data.tags,
            baseline_notes=data.baseline_notes,
            objective=data.objective,
            instructions=data.instructions,
            instructions_html=data.instructions_html,
            professional_instructions_html=data.professional_instructions_html,
            custom_field_values=data.custom_field_values,
            prompting_template_id=prompting_template_id,
            hidden_prompt_level_labels=_normalize_hidden_prompt_labels(data.hidden_prompt_level_labels),
            workflow_template_id=data.workflow_template_id,
            display_order=data.display_order,
            created_by=request.user,
        )
        for target_data in data.targets:
            _build_target(request, program, target_data)
        result = _serialize_program(program, request, include_targets=True)
    return 201, result


@router.get('/programs/{program_id}', response=ProgramSchema)
def get_program(request, program_id: int):
    _require_program_read(request)
    program = _get_program_or_404(request, program_id)
    last_by_target = _last_run_by_target(program.targets.values_list('id', flat=True))
    return {
        **_serialize_program(program, request, include_targets=True),
        'last_run_at': _program_last_run(last_by_target.keys(), last_by_target),
    }


@router.patch('/programs/{program_id}', response=ProgramSchema)
@_atomic_program_edit
def update_program(request, program_id: int, data: ProgramUpdateRequest):
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    if program.is_locked:
        raise HttpError(400, 'This program is locked. Unlock it before making changes.')
    updates = data.dict(exclude_none=True)
    if updates.get('prompting_template_id') == program.prompting_template_id:
        updates.pop('prompting_template_id', None)
    targets = list(program.targets.all())
    protected = protected_target_ids(t.id for t in targets)
    if protected and 'category' in updates and updates['category'] != program.category:
        raise HttpError(409, DATA_PROTECTION_MESSAGE)
    if 'prompting_template_id' in updates:
        for target in targets:
            guard_target_changes(target, {'prompting_template_id': updates['prompting_template_id']}, protected)
    _validate_template_refs(request, updates.get('prompting_template_id'), updates.get('workflow_template_id'))
    if updates.get('category') == Program.Category.INSTRUCTIONS_ONLY and program.targets.exists():
        raise HttpError(400, 'Cannot switch to Instructions Only while this program still has targets — remove them first')
    if 'treatment_area' in updates or 'tags' in updates:
        _validate_treatment_area_and_tags(
            request,
            updates.get('treatment_area', program.treatment_area),
            updates.get('tags', program.tags),
        )
    for field, value in updates.items():
        if field == 'hidden_prompt_level_labels':
            value = _normalize_hidden_prompt_labels(value)
        setattr(program, field, value)
    program.save()
    if 'workflow_template_id' in updates:
        _apply_program_workflow_to_compatible_targets(request, program)
    if 'prompting_template_id' in updates:
        template = _settings_qs(PromptingTemplate, request).filter(id=program.prompting_template_id).first()
        program.targets.update(prompting_template_id=program.prompting_template_id)
        for target in program.targets.all():
            target.current_prompt_level_index = _initial_prompt_level_index(template, target)
            target.save(update_fields=['current_prompt_level_index', 'updated_at'])

    if updates:
        from apps.notifications.service import notify_program_modified
        notify_program_modified(program, request.user)

    return {**_serialize_program(program, request, include_targets=True)}


@router.post('/programs/{program_id}/image', response=ProgramSchema)
def upload_program_image(request, program_id: int, file: UploadedFile = File(...)):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    validate_image_upload(file)
    program.image = file
    program.save(update_fields=['image'])
    return {**_serialize_program(program, request, include_targets=True)}


@router.get('/programs/{program_id}/materials', response=list[ProgramMaterialSchema])
def list_program_materials(request, program_id: int):
    _require_program_read(request)
    program = _get_program_or_404(request, program_id)
    return [
        _serialize_program_material(material, request)
        for material in program.materials.select_related('created_by')
    ]


@router.post('/programs/{program_id}/materials', response={201: ProgramMaterialSchema})
@_atomic_program_edit
def upload_program_material(
    request,
    program_id: int,
    file: UploadedFile = File(...),
    title: str = Form(''),
):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    material_type = _program_material_type_for(file)
    material = ProgramMaterial.objects.create(
        program=program,
        title=(title or file.name).strip()[:255],
        material_type=material_type,
        file=file,
        content_type=file.content_type or '',
        file_size=file.size,
        created_by=request.user,
    )
    return 201, _serialize_program_material(material, request)


@router.delete('/program-materials/{material_id}', response={204: None})
@_atomic_program_edit
def delete_program_material(request, material_id: int):
    _require_program_write(request, 'edit')
    try:
        material = ProgramMaterial.objects.select_related('program').get(id=material_id)
    except ProgramMaterial.DoesNotExist:
        raise HttpError(404, 'Learning material not found')
    program = _get_program_or_404(request, material.program_id)
    _check_program_write(request, program, 'edit')
    material.delete()
    return 204, None


@router.delete('/programs/{program_id}', response={204: None})
def archive_program(request, program_id: int):
    _require_program_write(request, 'delete')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'delete')
    program.status = Program.Status.ARCHIVED
    program.archived_at = timezone.now()
    program.save(update_fields=['status', 'archived_at'])
    return 204, None


@router.delete('/programs/{program_id}/permanent', response={204: None})
def delete_program_permanently(request, program_id: int):
    """Permanently delete a program that has already been archived. Refused when any of its targets has
    recorded session data: that is clinical record data and must not silently disappear."""
    _require_program_write(request, 'delete')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'delete')
    if program.archived_at is None:
        raise HttpError(400, 'Archive the program first — only archived programs can be permanently deleted')
    if protected_target_ids(program.targets.values_list('id', flat=True)):
        raise HttpError(409, 'This program has recorded data or saved sessions, so it cannot be permanently deleted. Leave it archived.')
    try:
        with transaction.atomic():
            program.delete()
    except models.ProtectedError:
        raise HttpError(409, 'This program is still in use and cannot be permanently deleted. Leave it archived.')
    return 204, None


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

_SUB_ITEM_MEASUREMENT_TYPES = {
    Target.MeasurementType.TASK_ANALYSIS,
    Target.MeasurementType.SET_OF_TARGETS,
    Target.MeasurementType.SHAPING,
}


def _require_sub_items_if_needed(measurement_type: str, sub_items: list) -> None:
    if measurement_type in _SUB_ITEM_MEASUREMENT_TYPES and not sub_items:
        raise HttpError(400, f'{measurement_type} targets require at least one sub_item')


# Values that older targets may still carry after the MeasurementType enum was
# consolidated — tolerated on update so an unrelated edit to such a target
# doesn't fail, but not offered for new targets.
_LEGACY_MEASUREMENT_TYPES = {'trial_by_trial', 'frequency', 'whole_interval', 'partial_interval'}


def _validate_interval_warning_sound(value: str | None) -> None:
    if value and value not in Target.IntervalWarningSound.values:
        raise HttpError(
            400,
            f'Invalid interval_warning_sound "{value}"; choose one of: '
            f'{", ".join(Target.IntervalWarningSound.values)}',
        )


def _validate_measurement_type(value: str, *, allow_legacy: bool) -> None:
    if value in Target.MeasurementType.values:
        return
    if allow_legacy and value in _LEGACY_MEASUREMENT_TYPES:
        return
    raise HttpError(
        400,
        f'Invalid measurement_type "{value}"; choose one of: '
        f'{", ".join(Target.MeasurementType.values)}',
    )


def _resolve_measurement_fields(
    measurement_type: str,
    measurement: str | None,
    timer_type: str | None,
    timer_duration_seconds: int | None = None,
) -> tuple[str, str, int | None]:
    """Normalize (measurement, timer_type, timer_duration_seconds) against the target type.

    - blank/None measurement -> the default for this target type
    - a measurement not valid for this target type -> 400
    - timer_type is only kept for target types in TIMER_TARGET_TYPES (rate); an
      explicit timer_type on any other target type is a 400. A rate target with
      no timer_type falls back to count_up.
    - timer_duration_seconds is only kept (and required, > 0) when the resolved
      timer_type is COUNTDOWN; it's cleared to None for every other timer_type.
    """
    valid = allowed_measurements(measurement_type)
    resolved_measurement = measurement or default_measurement(measurement_type)
    if resolved_measurement not in valid:
        raise HttpError(
            400,
            f'measurement "{resolved_measurement}" is not valid for a '
            f'{measurement_type} target; choose one of: {", ".join(valid)}',
        )

    resolved_timer = (timer_type or '').strip()
    if measurement_type in TIMER_TARGET_TYPES:
        if resolved_timer and resolved_timer not in Target.TimerType.values:
            raise HttpError(400, f'Invalid timer_type: {resolved_timer}')
        resolved_timer = resolved_timer or Target.TimerType.COUNT_UP
    elif resolved_timer:
        raise HttpError(400, 'timer_type only applies to rate targets')

    resolved_duration: int | None = None
    if resolved_timer == Target.TimerType.COUNTDOWN:
        if not timer_duration_seconds or timer_duration_seconds <= 0:
            raise HttpError(400, 'timer_duration_seconds is required when timer_type is countdown')
        resolved_duration = timer_duration_seconds
    elif timer_duration_seconds:
        raise HttpError(400, 'timer_duration_seconds only applies when timer_type is countdown')

    return resolved_measurement, resolved_timer, resolved_duration


def _workflow_objective_key(template: WorkflowTemplate) -> str:
    for phase in template.phases or []:
        objective_key = str(phase.get('objective_key') or '')
        if objective_key:
            return objective_key
    return ''


def _workflow_matches_measurement(template: WorkflowTemplate, measurement: str) -> bool:
    expected = {
        Target.Measurement.PERCENT_CORRECT: 'percent_correct',
        Target.Measurement.FREQUENCY: 'frequency',
        Target.Measurement.RATE_PER_HOUR: 'rate_per_hour',
        Target.Measurement.RATE_PER_MINUTE: 'rate_per_minute',
        Target.Measurement.TOTAL_OBSERVED_DURATION: 'total_duration',
        Target.Measurement.MIN_OBSERVED_DURATION: 'min_duration',
        Target.Measurement.MAX_OBSERVED_DURATION: 'max_duration',
        Target.Measurement.AVG_OBSERVED_DURATION: 'avg_duration',
    }.get(measurement, 'percent_correct')
    key = _workflow_objective_key(template)
    if expected == 'percent_correct':
        return key in {'', 'increase_percent_correct', 'reduce_percentage'} or 'percent' in key
    return expected in key


def _validate_workflow_matches_measurement(
    request,
    workflow_template_id: int | None,
    measurement: str,
    field_name: str = 'workflow_template_id',
) -> None:
    if workflow_template_id is None:
        return
    template = _settings_qs(WorkflowTemplate, request).filter(id=workflow_template_id).first()
    if not template:
        raise HttpError(400, f'Invalid {field_name}: {workflow_template_id}')
    if not _workflow_matches_measurement(template, measurement):
        raise HttpError(400, f'{field_name} does not match the selected measurement')


def _apply_program_workflow_to_compatible_targets(request, program: Program) -> None:
    if not program.workflow_template_id:
        program.targets.update(workflow_template_id=None)
        return

    template = _settings_qs(WorkflowTemplate, request).filter(id=program.workflow_template_id).first()
    if not template:
        return
    for target in program.targets.all():
        next_workflow_id = program.workflow_template_id if _workflow_matches_measurement(template, target.measurement) else None
        if target.workflow_template_id != next_workflow_id:
            target.workflow_template_id = next_workflow_id
            target.save(update_fields=['workflow_template_id', 'updated_at'])


def _default_sub_item_status(target: Target, index: int, total: int) -> str:
    if target.sub_item_progression == Target.SubItemProgression.TOTAL_TASK:
        return TargetSubItem.Status.ACQUISITION
    if target.sub_item_progression == Target.SubItemProgression.BACKWARD:
        return TargetSubItem.Status.ACQUISITION if index == total - 1 else TargetSubItem.Status.WAITING
    return TargetSubItem.Status.ACQUISITION if index == 0 else TargetSubItem.Status.WAITING


def _resolve_sub_item_config(request, target: Target, raw: dict) -> dict:
    """Per-step ('step to target') config, inheriting the parent Target's
    default_sub_* when a field is absent. Returns
    {measurement_type, measurement, prompting_template_id, workflow_template_id}."""
    mt = str(raw.get('measurement_type') or target.default_sub_measurement_type or SubTargetMeasurementType.DISCRETE_TRIAL)
    if mt not in SubTargetMeasurementType.values:
        raise HttpError(400, f'A step\'s measurement_type must be one of: {", ".join(SubTargetMeasurementType.values)}')

    measurement = str(raw.get('measurement') or '') or target.default_sub_measurement or default_measurement(mt)
    if measurement not in allowed_measurements(mt):
        raise HttpError(
            400,
            f'measurement "{measurement}" is not valid for a {mt} step; '
            f'choose one of: {", ".join(allowed_measurements(mt))}',
        )

    pt_id = raw.get('prompting_template_id')
    pt_id = target.default_sub_prompting_template_id if pt_id is None else pt_id
    wf_id = raw.get('workflow_template_id')
    wf_id = target.default_sub_workflow_template_id if wf_id is None else wf_id
    # request is None for server-side copy/import paths — the FK ids there
    # already come from same-org rows, so skip the practice-scoped check.
    if request is not None:
        if pt_id is not None and not _settings_qs(PromptingTemplate, request).filter(id=pt_id).exists():
            raise HttpError(400, f'Invalid prompting_template_id on step: {pt_id}')
        _validate_workflow_matches_measurement(request, wf_id, measurement, 'workflow_template_id on step')

    return {
        'measurement_type': mt,
        'measurement': measurement,
        'prompting_template_id': pt_id,
        'workflow_template_id': wf_id,
    }


def _validate_default_sub_fields(request, data: dict) -> None:
    """Validate/normalize a target's default_sub_* config in-place (the values a
    newly added step inherits). Only relevant for sub_item target types."""
    mt = data.get('default_sub_measurement_type') or SubTargetMeasurementType.DISCRETE_TRIAL
    if mt not in SubTargetMeasurementType.values:
        raise HttpError(400, f'default_sub_measurement_type must be one of: {", ".join(SubTargetMeasurementType.values)}')
    data['default_sub_measurement_type'] = mt

    measurement = data.get('default_sub_measurement') or ''
    if measurement and measurement not in allowed_measurements(mt):
        raise HttpError(400, f'default_sub_measurement "{measurement}" is not valid for a {mt} step')
    data['default_sub_measurement'] = measurement or default_measurement(mt)

    for field, model in (
        ('default_sub_prompting_template_id', PromptingTemplate),
    ):
        fk_id = data.get(field)
        if fk_id is not None and not _settings_qs(model, request).filter(id=fk_id).exists():
            raise HttpError(400, f'Invalid {field}: {fk_id}')
    _validate_workflow_matches_measurement(
        request,
        data.get('default_sub_workflow_template_id'),
        data['default_sub_measurement'],
        'default_sub_workflow_template_id',
    )


def _guard_recorded_sub_items(request, target, items):
    existing = list(target.child_items.order_by('display_order', 'id'))
    if not existing:
        original = Target.objects.get(id=target.id)
        before = original.sub_items
        fields = ('key', 'measurement_type', 'measurement', 'prompting_template_id')
        if [[raw.get(field) for field in fields] for raw in before] != [[raw.get(field) for field in fields] for raw in items]:
            raise HttpError(409, DATA_PROTECTION_MESSAGE)
        return
    if [item.key for item in existing] != [str(raw.get('key') or f'item_{i + 1}')[:100] for i, raw in enumerate(items)]:
        raise HttpError(409, DATA_PROTECTION_MESSAGE)
    for child, raw in zip(existing, items):
        config = _resolve_sub_item_config(request, target, raw)
        if any(config[field] != getattr(child, field) for field in ('measurement_type', 'measurement', 'prompting_template_id')):
            raise HttpError(409, DATA_PROTECTION_MESSAGE)


def _sync_target_sub_items(request, target: Target, items: list[dict], user=None) -> None:
    existing = {item.key: item for item in target.child_items.all()}
    seen: set[str] = set()
    normalized: list[dict] = []
    total = len(items)

    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            continue
        key = str(raw.get('key') or f'item_{idx + 1}')[:100]
        label = str(raw.get('label') or key)[:200]
        status = str(raw.get('status') or '')
        if status and not TargetSubItem.Status.values.__contains__(status):
            raise HttpError(400, f'Invalid sub item status: {status}')
        status = status or _default_sub_item_status(target, idx, total)
        cfg = _resolve_sub_item_config(request, target, raw)
        seen.add(key)

        child = existing.get(key)
        if child:
            old_status = child.status
            child.label = label
            child.status = status
            child.display_order = idx
            child.measurement_type = cfg['measurement_type']
            child.measurement = cfg['measurement']
            child.prompting_template_id = cfg['prompting_template_id']
            child.workflow_template_id = cfg['workflow_template_id']
            child.save(update_fields=[
                'label', 'status', 'display_order', 'measurement_type',
                'measurement', 'prompting_template', 'workflow_template', 'updated_at',
            ])
            if old_status != status:
                TargetSubItemStatusChange.objects.create(
                    sub_item=child,
                    from_status=old_status,
                    to_status=status,
                    trigger=TargetSubItemStatusChange.Trigger.MANUAL,
                    created_by=user,
                )
        else:
            child = TargetSubItem.objects.create(
                target=target,
                key=key,
                label=label,
                status=status,
                display_order=idx,
                measurement_type=cfg['measurement_type'],
                measurement=cfg['measurement'],
                prompting_template_id=cfg['prompting_template_id'],
                workflow_template_id=cfg['workflow_template_id'],
                created_by=user,
            )
            TargetSubItemStatusChange.objects.create(
                sub_item=child,
                from_status='',
                to_status=status,
                trigger=TargetSubItemStatusChange.Trigger.MANUAL,
                created_by=user,
            )
        normalized.append({'key': key, 'label': label, 'status': status, **cfg})

    target.child_items.exclude(key__in=seen).delete()
    if target.sub_items != normalized:
        target.sub_items = normalized
        target.save(update_fields=['sub_items', 'updated_at'])


def _refresh_target_sub_items_json(target: Target) -> None:
    children = list(target.child_items.all().order_by('display_order', 'id'))
    if not children:
        return
    serialized = [
        {
            'key': item.key, 'label': item.label, 'status': item.status,
            'measurement_type': item.measurement_type,
            'measurement': item.measurement,
            'prompting_template_id': item.prompting_template_id,
            'workflow_template_id': item.workflow_template_id,
        }
        for item in children
    ]
    if target.sub_items != serialized:
        target.sub_items = serialized
        target.save(update_fields=['sub_items', 'updated_at'])


def _validate_target_status(request, status: str) -> None:
    if status and not _settings_qs(TargetStatus, request, include_org_defaults=True).filter(key=status).exists():
        raise HttpError(400, f'Invalid status: {status}')


@router.get('/programs/{program_id}/targets', response=list[TargetSchema])
def list_targets(request, program_id: int, staff_view: bool = False):
    _require_program_read(request)
    program = _get_program_or_404(request, program_id)
    qs = program.targets.all()
    if staff_view:
        qs = qs.visible_to_staff()
    targets = list(qs)
    protected = protected_target_ids(t.id for t in targets)
    for target in targets:
        target.data_definition_locked = target.id in protected
    last_by_target = _last_run_by_target(t.id for t in targets)
    for target in targets:
        target.last_run_at = last_by_target.get(target.id)
    return targets


def _build_target(request, program: Program, data: TargetCreateRequest) -> Target:
    """Validate and create one target on `program` — shared by the add-target endpoint and by program
    creation, which creates the program and its targets together."""
    target_data = data.dict()
    _validate_template_refs(request, target_data.get('prompting_template_id'), target_data.get('workflow_template_id'))
    if program.prompting_template_id and not target_data.get('prompting_template_id'):
        target_data['prompting_template_id'] = program.prompting_template_id
    if target_data.get('status'):
        _validate_target_status(request, target_data['status'])
    else:
        default_status = _settings_qs(TargetStatus, request, include_org_defaults=True).filter(is_default=True).first()
        target_data['status'] = default_status.key if default_status else 'waiting'
    _validate_measurement_type(target_data['measurement_type'], allow_legacy=False)
    _validate_prompting_required(target_data['measurement_type'], target_data.get('prompting_template_id'), program)
    if target_data.get('prompting_template_id'):
        template = _settings_qs(PromptingTemplate, request).filter(id=target_data['prompting_template_id']).first()
        target_data['current_prompt_level_index'] = _initial_prompt_level_index(template)
    _validate_interval_warning_sound(target_data.get('interval_warning_sound'))
    _require_sub_items_if_needed(target_data['measurement_type'], target_data['sub_items'])
    target_data['measurement'], target_data['timer_type'], target_data['timer_duration_seconds'] = _resolve_measurement_fields(
        target_data['measurement_type'],
        target_data.get('measurement'),
        target_data.get('timer_type'),
        target_data.get('timer_duration_seconds'),
    )
    if target_data.get('workflow_template_id'):
        _validate_workflow_matches_measurement(request, target_data.get('workflow_template_id'), target_data['measurement'])
    elif program.workflow_template_id:
        program_workflow = _settings_qs(WorkflowTemplate, request).filter(id=program.workflow_template_id).first()
        if program_workflow and _workflow_matches_measurement(program_workflow, target_data['measurement']):
            target_data['workflow_template_id'] = program.workflow_template_id
    _validate_default_sub_fields(request, target_data)
    target = Target.objects.create(
        program=program,
        created_by=request.user,
        **target_data,
    )
    if target.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES:
        _sync_target_sub_items(request, target, target.sub_items, request.user)
    return target


@router.post('/programs/{program_id}/targets', response={201: TargetSchema})
@_atomic_program_edit
def create_target(request, program_id: int, data: TargetCreateRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    if program.category == Program.Category.INSTRUCTIONS_ONLY:
        raise HttpError(400, 'Instructions Only programs cannot have targets — they store reference information only')
    return 201, _build_target(request, program, data)


@router.get('/targets/{target_id}', response=TargetSchema)
def get_target(request, target_id: int):
    _require_program_read(request)
    target = _get_target_or_404(request, target_id)
    target.data_definition_locked = bool(protected_target_ids([target.id]))
    return target


@router.patch('/targets/{target_id}', response=TargetSchema)
@_atomic_program_edit
def update_target(request, target_id: int, data: TargetUpdateRequest):
    target = _get_target_or_404(request, target_id)
    _check_program_write(request, target.program, 'edit')
    original = copy(target)
    protected = protected_target_ids([target.id])
    updates = data.dict(exclude_none=True)
    if updates.get('prompting_template_id') == target.prompting_template_id:
        updates.pop('prompting_template_id', None)
    _validate_template_refs(request, updates.get('prompting_template_id'), updates.get('workflow_template_id'))
    old_status = target.status
    for field, value in updates.items():
        setattr(target, field, value)
    if 'prompting_template_id' in updates:
        # Swapping the level hierarchy invalidates whatever level index the
        # target was previously faded to. Use the template's configured
        # initial prompt level when present.
        template = _settings_qs(PromptingTemplate, request).filter(id=target.prompting_template_id).first()
        target.current_prompt_level_index = _initial_prompt_level_index(template, target)
    if 'status' in updates:
        _validate_target_status(request, updates['status'])
    if 'interval_warning_sound' in updates:
        _validate_interval_warning_sound(updates['interval_warning_sound'])
    mt_changed = 'measurement_type' in updates and updates['measurement_type'] != original.measurement_type
    if mt_changed:
        _validate_measurement_type(updates['measurement_type'], allow_legacy=True)
    _validate_prompting_required(
        updates.get('measurement_type', target.measurement_type),
        updates.get('prompting_template_id', target.prompting_template_id),
        target.program,
    )
    if mt_changed or 'measurement' in updates or 'timer_type' in updates or 'timer_duration_seconds' in updates:
        # When the target type changes without an explicit measurement/timer,
        # reset those to the new type's default rather than carrying over a
        # now-invalid value.
        target.measurement, target.timer_type, target.timer_duration_seconds = _resolve_measurement_fields(
            target.measurement_type,
            updates['measurement'] if 'measurement' in updates else (None if mt_changed else target.measurement),
            updates['timer_type'] if 'timer_type' in updates else (None if mt_changed else target.timer_type),
            updates['timer_duration_seconds'] if 'timer_duration_seconds' in updates else (None if mt_changed else target.timer_duration_seconds),
        )
    if target.workflow_template_id:
        if 'workflow_template_id' in updates:
            _validate_workflow_matches_measurement(request, target.workflow_template_id, target.measurement)
        else:
            template = _settings_qs(WorkflowTemplate, request).filter(id=target.workflow_template_id).first()
            if template and not _workflow_matches_measurement(template, target.measurement):
                target.workflow_template_id = None
    default_sub_changed = any(
        k in updates for k in (
            'default_sub_measurement_type', 'default_sub_measurement',
            'default_sub_prompting_template_id', 'default_sub_workflow_template_id',
        )
    )
    if default_sub_changed:
        resolved = {
            'default_sub_measurement_type': target.default_sub_measurement_type,
            'default_sub_measurement': target.default_sub_measurement,
            'default_sub_prompting_template_id': target.default_sub_prompting_template_id,
            'default_sub_workflow_template_id': target.default_sub_workflow_template_id,
        }
        _validate_default_sub_fields(request, resolved)
        for k, v in resolved.items():
            if k in updates:
                setattr(target, k, v)
    _require_sub_items_if_needed(target.measurement_type, target.sub_items)
    guard_target_changes(original, {field: getattr(target, field) for field in updates}, protected)
    if target.id in protected and 'sub_items' in updates:
        _guard_recorded_sub_items(request, target, target.sub_items)
    target.data_definition_locked = target.id in protected
    target.save()
    if target.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES and (
        'sub_items' in updates or 'sub_item_progression' in updates or default_sub_changed
    ):
        _sync_target_sub_items(request, target, target.sub_items, request.user)
    elif target.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES:
        _refresh_target_sub_items_json(target)

    if updates:
        from apps.notifications.service import (
            _TERMINAL_TARGET_STATUS_KEYS,
            notify_program_modified,
            notify_target_reopened,
        )
        notify_program_modified(target.program, request.user)
        if (
            'status' in updates
            and old_status in _TERMINAL_TARGET_STATUS_KEYS
            and target.status not in _TERMINAL_TARGET_STATUS_KEYS
        ):
            notify_target_reopened(target, old_status, target.status, request.user)

    return target


@router.delete('/targets/{target_id}', response={204: None})
@_atomic_program_edit
def delete_target(request, target_id: int):
    _require_program_write(request, 'edit')
    target = _get_target_or_404(request, target_id)
    _check_program_write(request, target.program, 'edit')
    if protected_target_ids([target.id]):
        raise HttpError(409, 'This target has session history. Close or archive it instead of deleting it.')
    target.delete()
    return 204, None


@router.get('/targets/{target_id}/history', response=list[TargetStatusChangeSchema])
def target_history(request, target_id: int):
    _require_program_read(request)
    _get_target_or_404(request, target_id)
    qs = (
        TargetStatusChange.objects
        .filter(target_id=target_id)
        .select_related('created_by')
        .order_by('-created_at')[:50]
    )
    result = []
    for entry in qs:
        changed_by = None
        if entry.created_by_id:
            u = entry.created_by
            changed_by = (
                f'{u.first_name} {u.last_name}'.strip()
                or u.email
            )
        result.append(TargetStatusChangeSchema(
            id=entry.id,
            from_status=entry.from_status,
            to_status=entry.to_status,
            trigger=entry.trigger,
            session_run_id=entry.session_run_id,
            changed_by=changed_by,
            created_at=entry.created_at,
        ))
    return result


@router.get('/clients/{client_id}/target-history', response=list[ClientTargetStatusChangeSchema])
def client_target_history(request, client_id: int):
    _require_program_read(request)
    _assert_client_accessible(request, client_id)
    qs = (
        TargetStatusChange.objects
        .filter(target__program__external_client_id__in=client_identifier_aliases(client_id))
        .select_related('target', 'target__program', 'created_by')
        .order_by('-created_at')[:200]
    )
    result = []
    for entry in qs:
        changed_by = None
        if entry.created_by_id:
            u = entry.created_by
            changed_by = f'{u.first_name} {u.last_name}'.strip() or u.email
        result.append(ClientTargetStatusChangeSchema(
            id=entry.id,
            target_id=entry.target_id,
            target_name=entry.target.name,
            program_id=entry.target.program_id,
            program_name=entry.target.program.name,
            from_status=entry.from_status,
            to_status=entry.to_status,
            trigger=entry.trigger,
            session_run_id=entry.session_run_id,
            changed_by=changed_by,
            created_at=entry.created_at,
        ))
    return result


@router.get('/targets/{target_id}/prompt-level-history', response=list[TargetPromptLevelChangeSchema])
def target_prompt_level_history(request, target_id: int):
    _require_program_read(request)
    _get_target_or_404(request, target_id)
    qs = (
        TargetPromptLevelChange.objects
        .filter(target_id=target_id)
        .select_related('created_by')
        .order_by('-created_at')[:50]
    )
    result = []
    for entry in qs:
        changed_by = None
        if entry.created_by_id:
            u = entry.created_by
            changed_by = (
                f'{u.first_name} {u.last_name}'.strip()
                or u.email
            )
        result.append(TargetPromptLevelChangeSchema(
            id=entry.id,
            from_level_index=entry.from_level_index,
            to_level_index=entry.to_level_index,
            from_level_label=entry.from_level_label,
            to_level_label=entry.to_level_label,
            trigger=entry.trigger,
            session_run_id=entry.session_run_id,
            changed_by=changed_by,
            created_at=entry.created_at,
        ))
    return result


@router.get('/clients/{client_id}/program-audit', response=list[ClientProgramAuditSchema])
def client_program_audit(request, client_id: int):
    _require_supervisor(request)
    _assert_client_accessible(request, client_id)
    if request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Supervisor or admin access required')

    from apps.audit.models import AuditLog

    program_ids = list(
        Program.objects.filter(external_client_id__in=client_identifier_aliases(client_id))
        .values_list('id', flat=True)
    )
    target_ids = list(Target.objects.filter(program_id__in=program_ids).values_list('id', flat=True))
    qs = (
        AuditLog.objects
        .filter(
            models.Q(model='Program', object_id__in=[str(i) for i in program_ids])
            | models.Q(model='Target', object_id__in=[str(i) for i in target_ids])
        )
        .order_by('-timestamp')[:200]
    )
    return [
        ClientProgramAuditSchema(
            id=log.id,
            model=log.model,
            object_id=log.object_id,
            object_repr=log.object_repr,
            action=log.action,
            actor_email=log.actor_email,
            changes=log.changes,
            timestamp=log.timestamp,
        )
        for log in qs
    ]



# FK id fields bulk_update_targets accepts, mapped to the org-scoped manager
# each must be re-validated against — QuerySet.update() skips Target.save()'s
# _validate_cross_org_fks(), so a template id belonging to another org (ids
# are enumerable) would otherwise be written with no check at all.
_BULK_UPDATE_FK_MODELS = {
    'prompting_template_id': PromptingTemplate,
    'workflow_template_id': WorkflowTemplate,
}


@router.post('/programs/{program_id}/targets/bulk-update', response=BulkUpdateResult)
@_atomic_program_edit
def bulk_update_targets(request, program_id: int, data: BulkUpdateTargetsRequest):
    """Update specific fields across multiple targets without touching unspecified fields."""
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    updates = data.dict(exclude={'target_ids'}, exclude_none=True)
    if not updates:
        raise HttpError(400, 'No fields to update were provided')

    for field_name, model in _BULK_UPDATE_FK_MODELS.items():
        fk_id = updates.get(field_name)
        if fk_id is not None and not model.objects.filter(id=fk_id).exists():
            raise HttpError(400, f'Invalid {field_name}: {fk_id}')

    if updates.get('status'):
        _validate_target_status(request, updates['status'])

    if 'measurement_type' in updates:
        _validate_measurement_type(updates['measurement_type'], allow_legacy=True)

    if ('measurement_type' in updates or 'prompting_template_id' in updates) and _requires_prompting_template(
        updates.get('measurement_type') or Target.MeasurementType.DISCRETE_TRIAL,
        program,
    ) and updates.get('prompting_template_id') is None:
        missing_prompt_templates = Target.objects.filter(
            id__in=data.target_ids,
            program_id=program_id,
            prompting_template_id__isnull=True,
        ).exists()
        if missing_prompt_templates:
            raise HttpError(400, 'Prompt level template is required to collect data for these targets')

    if updates.get('measurement_type') in _SUB_ITEM_MEASUREMENT_TYPES:
        missing_sub_items = Target.objects.filter(
            id__in=data.target_ids, program_id=program_id, sub_items=[],
        ).exists()
        if missing_sub_items:
            raise HttpError(400, f'{updates["measurement_type"]} requires targets to already have sub_items')

    if 'measurement' in updates or 'timer_type' in updates or 'timer_duration_seconds' in updates:
        # The valid set depends on the target type — require it in the same
        # request so the combination is unambiguous across the whole batch.
        if 'measurement_type' not in updates:
            raise HttpError(400, 'measurement_type is required when bulk-setting measurement, timer_type, or timer_duration_seconds')
        updates['measurement'], updates['timer_type'], updates['timer_duration_seconds'] = _resolve_measurement_fields(
            updates['measurement_type'], updates.get('measurement'), updates.get('timer_type'), updates.get('timer_duration_seconds'),
        )
    elif 'measurement_type' in updates:
        # Target type changed without an explicit measurement — reset both to
        # the new type's default so no row is left on an invalid combination.
        updates['measurement'], updates['timer_type'], updates['timer_duration_seconds'] = _resolve_measurement_fields(
            updates['measurement_type'], None, None, None,
        )

    selected = list(Target.objects.filter(id__in=data.target_ids, program_id=program_id))
    protected = protected_target_ids(target.id for target in selected)
    for target in selected:
        guard_target_changes(target, updates, protected)

    template_for_prompt_index = None
    if 'prompting_template_id' in updates:
        template = _settings_qs(PromptingTemplate, request).filter(id=updates['prompting_template_id']).first()
        template_for_prompt_index = template
    updates['updated_at'] = timezone.now()
    updated = Target.objects.filter(
        id__in=data.target_ids,
        program_id=program_id,
    ).update(**updates)
    if updated == 0:
        raise HttpError(400, 'No matching targets found for this program')
    if template_for_prompt_index:
        changed_prompt_ids = [target.id for target in selected if target.prompting_template_id != updates['prompting_template_id']]
        for target in Target.objects.filter(id__in=changed_prompt_ids, program_id=program_id):
            target.current_prompt_level_index = _initial_prompt_level_index(template_for_prompt_index, target)
            target.save(update_fields=['current_prompt_level_index', 'updated_at'])
    return BulkUpdateResult(updated_count=updated, target_ids=data.target_ids)


@router.post('/programs/{program_id}/targets/reorder', response={200: None})
def reorder_targets(request, program_id: int, data: ReorderTargetsRequest):
    """Set display_order on targets based on the submitted ordered list of IDs."""
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    for order, target_id in enumerate(data.ordered_ids):
        Target.objects.filter(id=target_id, program_id=program_id).update(display_order=order)
    return 200, None


# ---------------------------------------------------------------------------
# Prompting templates
# ---------------------------------------------------------------------------

@router.get('/programs/templates/prompting', response=list[PromptingTemplateSchema])
def list_prompting_templates(request):
    return list(_settings_qs(PromptingTemplate, request))


def _normalize_prompting_template_settings(payload: dict, template: PromptingTemplate | None = None) -> dict:
    outcome = payload.get('outcome_measurement') or (
        template.outcome_measurement if template else PromptingTemplate.OutcomeMeasurement.BINARY
    )
    if outcome == PromptingTemplate.OutcomeMeasurement.RATING_SCALE:
        payload['fading_hint_mode'] = PromptingTemplate.FadingHintMode.NONE
        payload['fading_hint_settings'] = {}
    return payload


@router.post('/programs/templates/prompting', response={201: PromptingTemplateSchema})
def create_prompting_template(request, data: PromptingTemplateCreateRequest):
    _require_settings_permission(request, 'settings_prompting_templates_create')
    _check_unique_name(PromptingTemplate, request, data.name)
    payload = _normalize_prompting_template_settings(data.dict())
    template = PromptingTemplate.objects.create(created_by=request.user, **payload)
    _set_single_org_default(PromptingTemplate, request, template)
    return 201, template


@router.patch('/programs/templates/prompting/{template_id}', response=PromptingTemplateSchema)
@_atomic_prompting_instruction_edit('edit')
def update_prompting_template(request, template_id: int, data: PromptingTemplateUpdateRequest):
    _require_settings_permission(request, 'settings_prompting_templates_edit')
    try:
        template = _settings_qs(PromptingTemplate, request).get(id=template_id)
    except PromptingTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')
    payload = data.dict(exclude_none=True)
    if template.is_locked:
        unlocked_fields = set(payload) - {'is_locked'}
        if unlocked_fields:
            raise HttpError(423, 'Prompting template is locked')
    if data.name:
        _check_unique_name(PromptingTemplate, request, data.name, exclude_id=template_id)
    payload = _normalize_prompting_template_settings(payload, template)
    scoring_changed = (
        ('levels' in payload and scoring_signature(payload['levels']) != scoring_signature(template.levels))
        or ('outcome_measurement' in payload and payload['outcome_measurement'] != template.outcome_measurement)
    )
    if scoring_changed and template_has_history(template.id):
        raise HttpError(409, 'This prompt template has session history. Duplicate it to change its scoring or levels.')
    for field, value in payload.items():
        setattr(template, field, value)
    template.save()
    _set_single_org_default(PromptingTemplate, request, template)
    return template


@router.delete('/programs/templates/prompting/{template_id}', response={204: None})
@_atomic_prompting_instruction_edit('delete')
def delete_prompting_template(request, template_id: int):
    _require_settings_permission(request, 'settings_prompting_templates_delete')
    try:
        template = _settings_qs(PromptingTemplate, request).get(id=template_id)
    except PromptingTemplate.DoesNotExist:
        raise HttpError(404, 'Template not found')
    if template.is_locked:
        raise HttpError(423, 'Prompting template is locked')
    if template_has_history(template.id):
        raise HttpError(409, 'This prompt template has session history and cannot be deleted.')
    template.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Workflow templates
# ---------------------------------------------------------------------------

@router.get('/programs/templates/workflow', response=list[WorkflowTemplateSchema])
def list_workflow_templates(request, include_inactive: bool = False):
    qs = _settings_qs(WorkflowTemplate, request)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)


@router.post('/programs/templates/workflow', response={201: WorkflowTemplateSchema})
def create_workflow_template(request, data: WorkflowTemplateCreateRequest):
    _require_settings_permission(request, 'settings_workflows_create')
    _check_unique_name(WorkflowTemplate, request, data.name)
    template = WorkflowTemplate.objects.create(created_by=request.user, **data.dict())
    return 201, template


@router.get('/programs/templates/workflow/{template_id}', response=WorkflowTemplateSchema)
def get_workflow_template(request, template_id: int):
    try:
        return _settings_qs(WorkflowTemplate, request).get(id=template_id)
    except WorkflowTemplate.DoesNotExist:
        raise HttpError(404, 'Workflow template not found')


@router.patch('/programs/templates/workflow/{template_id}', response=WorkflowTemplateSchema)
def update_workflow_template(request, template_id: int, data: WorkflowTemplateUpdateRequest):
    _require_settings_permission(request, 'settings_workflows_edit')
    try:
        template = _settings_qs(WorkflowTemplate, request).get(id=template_id)
    except WorkflowTemplate.DoesNotExist:
        raise HttpError(404, 'Workflow template not found')
    if data.name:
        _check_unique_name(WorkflowTemplate, request, data.name, exclude_id=template_id)
    for field, value in data.dict(exclude_none=True).items():
        setattr(template, field, value)
    template.save()
    return template


@router.delete('/programs/templates/workflow/{template_id}', response={204: None})
def delete_workflow_template(request, template_id: int):
    _require_settings_permission(request, 'settings_workflows_delete')
    try:
        _settings_qs(WorkflowTemplate, request).get(id=template_id).delete()
    except WorkflowTemplate.DoesNotExist:
        raise HttpError(404, 'Workflow template not found')
    return 204, None


# ---------------------------------------------------------------------------
# Lessons
# ---------------------------------------------------------------------------

def _serialize_lesson(lesson: Lesson) -> dict:
    programs = [
        {
            'id': lp.id,
            'program_id': lp.program_id,
            'program_name': lp.program.name,
            'display_order': lp.display_order,
            'is_pinned': lp.is_pinned,
        }
        for lp in lesson.lesson_programs.select_related('program').all()
    ]
    return {
        'id': lesson.id,
        'client_id': lesson.external_client_id,
        'name': lesson.name,
        'therapist_message': lesson.therapist_message,
        'lesson_type': lesson.lesson_type,
        'is_active': lesson.is_active,
        'is_reusable': lesson.is_reusable,
        'is_default': lesson.is_default,
        'programs': programs,
        'created_at': lesson.created_at,
        'updated_at': lesson.updated_at,
    }


def _session_setup_client(request, client_id: int):
    from apps.clients.api import _get_accessible_clients
    clients = _get_accessible_clients(request).select_for_update()
    client = clients.filter(id=client_id).first() or clients.filter(external_id=str(client_id)).first()
    if client is None:
        raise HttpError(404, 'Client not found')
    return client


def _get_session_setup_or_404(request, lesson_id: int) -> Lesson:
    lesson = _get_lesson_or_404(request, lesson_id)
    if not lesson.is_reusable or not lesson.is_active:
        raise HttpError(404, 'Session setup not found')
    return lesson


def _require_session_setup_write(request):
    _require_supervisor(request)
    require_permission(request, 'sessions_edit')


def _validate_setup_pins(program_ids, pinned_ids):
    if len(set(pinned_ids)) != len(pinned_ids) or not set(pinned_ids).issubset(program_ids):
        raise HttpError(400, 'Pinned programs must belong to this session setup')


@router.get('/lessons', response=list[LessonSchema])
def list_lessons(request, client_id: int):
    _require_any_permission(request, ('client_sessions', 'session_start'))
    _assert_client_accessible(request, client_id)
    lessons = Lesson.objects.filter(
        external_client_id__in=client_identifier_aliases(client_id), is_active=True, is_reusable=True,
    ).prefetch_related('lesson_programs__program')
    return [_serialize_lesson(lesson) for lesson in lessons]


@router.post('/lessons', response={201: LessonSchema})
@transaction.atomic
def create_lesson(request, data: LessonCreateRequest):
    _require_session_setup_write(request)
    client = _session_setup_client(request, data.client_id)
    if not data.program_ids:
        raise HttpError(400, 'Select at least one program for the session setup')
    program_ids = _validate_lesson_program_ids(request, client.id, data.program_ids)
    _validate_setup_pins(program_ids, data.pinned_program_ids)
    defaults = Lesson.objects.filter(external_client_id__in=client_identifier_aliases(client.id), is_default=True)
    make_default = data.is_default or not defaults.exists()
    if make_default:
        defaults.update(is_default=False)
    lesson = Lesson.objects.create(
        external_client_id=client.id, name=data.name, therapist_message=data.therapist_message,
        lesson_type=Lesson.LessonType.OPEN, is_reusable=True, is_default=make_default, created_by=request.user,
    )
    for order, program_id in enumerate(program_ids):
        LessonProgram.objects.create(lesson=lesson, program_id=program_id, display_order=order, is_pinned=program_id in data.pinned_program_ids)
    return 201, _serialize_lesson(lesson)


@router.get('/lessons/{lesson_id}', response=LessonSchema)
def get_lesson(request, lesson_id: int):
    _require_any_permission(request, ('client_sessions', 'session_start'))
    return _serialize_lesson(_get_session_setup_or_404(request, lesson_id))


@router.patch('/lessons/{lesson_id}', response=LessonSchema)
@transaction.atomic
def update_lesson(request, lesson_id: int, data: LessonUpdateRequest):
    _require_session_setup_write(request)
    lesson = _get_session_setup_or_404(request, lesson_id)
    client = _session_setup_client(request, lesson.external_client_id)
    lesson = Lesson.objects.select_for_update().get(pk=lesson.pk)
    if not lesson.is_active:
        raise HttpError(404, 'Session setup not found')
    payload = data.dict(exclude_none=True)
    payload.pop('lesson_type', None)
    program_ids = payload.pop('program_ids', None)
    pinned_ids = payload.pop('pinned_program_ids', None)
    if program_ids is not None:
        if not program_ids:
            raise HttpError(400, 'Select at least one program for the session setup')
        program_ids = _validate_lesson_program_ids(request, client.id, program_ids)
    effective_ids = program_ids if program_ids is not None else list(lesson.lesson_programs.values_list('program_id', flat=True))
    if pinned_ids is None:
        pinned_ids = list(lesson.lesson_programs.filter(is_pinned=True, program_id__in=effective_ids).values_list('program_id', flat=True))
    _validate_setup_pins(effective_ids, pinned_ids)
    if payload.get('is_active') is False:
        payload['is_default'] = False
    if payload.get('is_default'):
        Lesson.objects.filter(external_client_id__in=client_identifier_aliases(client.id), is_default=True).exclude(pk=lesson.pk).update(is_default=False)
    for field, value in payload.items():
        setattr(lesson, field, value)
    lesson.save()
    if program_ids is not None:
        LessonProgram.objects.filter(lesson=lesson).delete()
        for order, program_id in enumerate(program_ids):
            LessonProgram.objects.create(lesson=lesson, program_id=program_id, display_order=order, is_pinned=program_id in pinned_ids)
    elif data.pinned_program_ids is not None:
        lesson.lesson_programs.update(is_pinned=False)
        lesson.lesson_programs.filter(program_id__in=pinned_ids).update(is_pinned=True)
    return _serialize_lesson(lesson)


@router.delete('/lessons/{lesson_id}', response={204: None})
@transaction.atomic
def delete_lesson(request, lesson_id: int):
    _require_session_setup_write(request)
    lesson = _get_session_setup_or_404(request, lesson_id)
    _session_setup_client(request, lesson.external_client_id)
    lesson = Lesson.objects.select_for_update().get(pk=lesson.pk)
    lesson.is_active = False
    lesson.is_default = False
    lesson.save(update_fields=['is_active', 'is_default'])
    return 204, None


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Org-level program library (facility-wide templates)
# ---------------------------------------------------------------------------

def _serialize_org_program(program: Program, request, include_targets: bool = False) -> dict:
    targets = list(program.targets.all().values(
        'id', 'name', 'status', 'display_order', 'is_visible_to_staff',
    )) if include_targets else []
    return {
        'id': program.id,
        'is_template': program.is_template,
        'is_locked': program.is_locked,
        'name': program.name,
        'category': program.category,
        'status': program.status,
        'phase': program.phase,
        'treatment_area': program.treatment_area,
        'tags': program.tags,
        'objective': program.objective,
        'instructions': program.instructions,
        'instructions_html': program.instructions_html,
        'professional_instructions_html': program.professional_instructions_html,
        'custom_field_values': program.custom_field_values,
        'prompting_template_id': program.prompting_template_id,
        'workflow_template_id': program.workflow_template_id,
        'folder_id': program.folder_id,
        'image_url': _optimized_program_image_url(request, program.image),
        'display_order': program.display_order,
        'target_count': program.targets.count(),
        'targets': targets,
        'created_at': program.created_at,
        'updated_at': program.updated_at,
    }


def _org_qs(request):
    """Return org-template programs scoped to the authenticated user's facility."""
    return Program.objects.filter(
        is_template=True,
        external_client_id__isnull=True,
        created_by__external_admin_id=request.user.external_admin_id,
    )


@router.get('/org-programs', response=list[OrgProgramSchema])
def list_org_programs(
    request, category: str | None = None, status: str | None = None,
    folder_id: int | None = None, unfiled: bool = False,
):
    _require_org_program_read(request)
    # Readable by anyone authenticated — used by Program Library and the
    # client "From Library" picker. Mutations are gated separately.
    qs = _org_qs(request).filter(archived_at__isnull=True)
    if category:
        qs = qs.filter(category=category)
    if status:
        qs = qs.filter(phase=status)
    if folder_id is not None:
        qs = qs.filter(folder_id=folder_id)
    elif unfiled:
        qs = qs.filter(folder_id__isnull=True)
    return [_serialize_org_program(p, request) for p in qs.prefetch_related('targets')]


@router.post('/org-programs', response={201: OrgProgramSchema})
def create_org_program(request, data: OrgProgramCreateRequest):
    require_permission(request, 'org_programs_create')
    _validate_treatment_area_and_tags(request, data.treatment_area, data.tags)
    _validate_template_refs(request, data.prompting_template_id, data.workflow_template_id)
    _require_targets(data.category, data.targets)
    with transaction.atomic():
        program = Program.objects.create(
            is_template=True,
            external_client_id=None,
            name=data.name,
            category=data.category,
            phase=data.phase,
            treatment_area=data.treatment_area,
            tags=data.tags,
            objective=data.objective,
            instructions=data.instructions,
            instructions_html=data.instructions_html,
            professional_instructions_html=data.professional_instructions_html,
            custom_field_values=data.custom_field_values,
            prompting_template_id=data.prompting_template_id,
            workflow_template_id=data.workflow_template_id,
            hidden_prompt_level_labels=data.hidden_prompt_level_labels,
            baseline_notes=data.baseline_notes,
            display_order=data.display_order,
            created_by=request.user,
        )
        for target_data in data.targets:
            _build_target(request, program, target_data)
        result = _serialize_org_program(program, request, include_targets=True)
    return 201, result


ASSESSMENT_STARTER_NAME = 'Skills Assessment (Starter)'
ASSESSMENT_STARTER_AREAS = ['Language', 'Social', 'Play', 'Daily Living', 'Motor']
ASSESSMENT_RATING_TEMPLATE_NAME = 'Assessment Rating (0–2)'
ASSESSMENT_RATING_LEVELS = [
    {'label': 'Not present', 'score': 0, 'weight': 0, 'color': '#e74c3c', 'abbreviation': '0', 'is_success': False, 'exclude_from_fading': False},
    {'label': 'Emerging', 'score': 1, 'weight': 1, 'color': '#f59e0b', 'abbreviation': '1', 'is_success': False, 'exclude_from_fading': False},
    {'label': 'Present', 'score': 2, 'weight': 2, 'color': '#10b981', 'abbreviation': '2', 'is_success': True, 'exclude_from_fading': False},
]


def _assessment_rating_template(request) -> PromptingTemplate:
    rating = _settings_qs(PromptingTemplate, request).filter(name=ASSESSMENT_RATING_TEMPLATE_NAME).first()
    if rating is None:
        rating = PromptingTemplate.objects.create(
            name=ASSESSMENT_RATING_TEMPLATE_NAME,
            description='Scores a skill as not present (0), emerging (1) or present (2).',
            levels=ASSESSMENT_RATING_LEVELS,
            outcome_measurement=PromptingTemplate.OutcomeMeasurement.RATING_SCALE,
            created_by=request.user,
        )
    return rating


def _create_assessment_program(request, name: str, objective: str, areas: list[tuple[str, list[str]]]) -> Program:
    """An org-library assessment program: each area is a module, each skill a target scored 0–2."""
    rating = _assessment_rating_template(request)
    default_status = _settings_qs(TargetStatus, request, include_org_defaults=True).filter(is_default=True).first()
    status = default_status.key if default_status else 'waiting'
    with transaction.atomic():
        program = Program.objects.create(
            is_template=True,
            external_client_id=None,
            name=name,
            category=Program.Category.ASSESSMENT,
            phase=Program.Phase.ACTIVE,
            objective=objective,
            prompting_template=rating,
            created_by=request.user,
        )
        for area_index, (area_name, skills) in enumerate(areas):
            module = ProgramModule.objects.create(
                program=program, name=area_name, display_order=area_index * 10, created_by=request.user,
            )
            for skill_index, skill_name in enumerate(skills, start=1):
                Target.objects.create(
                    program=program,
                    module=module,
                    name=skill_name,
                    measurement_type='discrete_trial',
                    measurement=default_measurement('discrete_trial'),
                    status=status,
                    prompting_template=rating,
                    display_order=area_index * 100 + skill_index,
                    created_by=request.user,
                )
    return program


@router.post('/org-programs/assessment-starter', response={200: OrgProgramSchema, 201: OrgProgramSchema})
def create_assessment_starter(request):
    """A blank, editable skills-assessment program for the program library: five
    common areas as modules, placeholder skills as targets, scored 0–2 with a
    rating scale. It contains no content from any published assessment. Safe to
    call twice — an existing starter is returned instead of creating another."""
    require_permission(request, 'org_programs_create')
    existing = (
        Program.objects
        .filter(_same_practice_q(request.user, 'created_by__'), is_template=True,
                name=ASSESSMENT_STARTER_NAME, archived_at__isnull=True)
        .first()
    )
    if existing:
        return 200, _serialize_org_program(existing, request, include_targets=True)
    program = _create_assessment_program(
        request,
        ASSESSMENT_STARTER_NAME,
        'Replace the placeholder skills with your own, then copy this program to a client to score it.',
        [
            (area, [f'{area}: skill {n} (replace with your own)' for n in range(1, 4)])
            for area in ASSESSMENT_STARTER_AREAS
        ],
    )
    return 201, _serialize_org_program(program, request, include_targets=True)


@router.post('/org-programs/assessment-draft', response=AssessmentDraftSchema)
def draft_assessment_with_ai(request, data: AssessmentDraftRequest):
    """Ask the AI for a draft assessment from a short description. Nothing is saved:
    the draft goes back to the person to review and edit first."""
    require_permission(request, 'org_programs_create')
    try:
        ai_client.ensure_enabled_for_user(request.user)
        return generate_assessment_draft(data.description)
    except AIError as exc:
        raise HttpError(exc.status, str(exc)) from exc


@router.post('/org-programs/assessment-from-draft', response={201: OrgProgramSchema})
def create_assessment_from_draft(request, data: AssessmentDraftSchema):
    """Save a reviewed (and possibly edited) draft as an assessment program in the library."""
    require_permission(request, 'org_programs_create')
    try:
        clean = normalize_assessment_draft(data.dict())
    except AIError as exc:
        raise HttpError(400, str(exc)) from exc
    program = _create_assessment_program(
        request, clean['name'], clean['objective'], [(area['name'], area['skills']) for area in clean['areas']],
    )
    return 201, _serialize_org_program(program, request, include_targets=True)


# ---------------------------------------------------------------------------
# Org program folders
#
# Registered before the /org-programs/{program_id} routes below — Django's
# resolver matches URL patterns in registration order, and an untyped path
# param matches any segment, so 'folders' would otherwise be swallowed by
# {program_id} and 405 (method not allowed on that operation) instead of
# reaching these handlers.
# ---------------------------------------------------------------------------

def _serialize_program_folder(folder: ProgramFolder) -> dict:
    return {
        'id': folder.id,
        'name': folder.name,
        'display_order': folder.display_order,
        'program_count': folder.programs.exclude(status='archived').count(),
        'created_at': folder.created_at,
        'updated_at': folder.updated_at,
    }


@router.get('/org-programs/folders', response=list[ProgramFolderSchema])
def list_program_folders(request):
    _require_org_program_read(request)
    return [_serialize_program_folder(f) for f in _settings_qs(ProgramFolder, request)]


@router.post('/org-programs/folders', response={201: ProgramFolderSchema})
def create_program_folder(request, data: ProgramFolderRequest):
    require_permission(request, 'org_programs_create')
    _check_unique_name(ProgramFolder, request, data.name)
    folder = ProgramFolder.objects.create(created_by=request.user, **data.dict())
    return 201, _serialize_program_folder(folder)


@router.patch('/org-programs/folders/{folder_id}', response=ProgramFolderSchema)
def update_program_folder(request, folder_id: int, data: ProgramFolderRequest):
    require_permission(request, 'org_programs_edit')
    try:
        folder = _settings_qs(ProgramFolder, request).get(id=folder_id)
    except ProgramFolder.DoesNotExist:
        raise HttpError(404, 'Folder not found')
    _check_unique_name(ProgramFolder, request, data.name, exclude_id=folder_id)
    for k, v in data.dict().items():
        setattr(folder, k, v)
    folder.save()
    return _serialize_program_folder(folder)


@router.delete('/org-programs/folders/{folder_id}', response={204: None})
def delete_program_folder(request, folder_id: int):
    require_permission(request, 'org_programs_delete')
    try:
        folder = _settings_qs(ProgramFolder, request).get(id=folder_id)
    except ProgramFolder.DoesNotExist:
        raise HttpError(404, 'Folder not found')
    # Programs inside fall back to unfiled (Program.folder is on_delete=SET_NULL)
    folder.delete()
    return 204, None


@router.post('/org-programs/{program_id}/folder', response=OrgProgramSchema)
def set_org_program_folder(request, program_id: int, data: SetProgramFolderRequest):
    require_permission(request, 'org_programs_edit')
    try:
        program = _org_qs(request).get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    if data.folder_id is not None and not ProgramFolder.objects.filter(id=data.folder_id).exists():
        raise HttpError(404, 'Folder not found')
    program.folder_id = data.folder_id
    program.save(update_fields=['folder'])
    return _serialize_org_program(program, request, include_targets=True)


@router.get('/org-programs/{program_id}', response=OrgProgramSchema)
def get_org_program(request, program_id: int):
    _require_org_program_read(request)
    try:
        program = _org_qs(request).prefetch_related('targets').get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    return _serialize_org_program(program, request, include_targets=True)


@router.patch('/org-programs/{program_id}', response=OrgProgramSchema)
def update_org_program(request, program_id: int, data: ProgramUpdateRequest):
    require_permission(request, 'org_programs_edit')
    try:
        program = _org_qs(request).get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    if program.is_locked:
        raise HttpError(400, 'This program is locked. Unlock it before making changes.')
    updates = data.dict(exclude_none=True)
    if 'treatment_area' in updates or 'tags' in updates:
        _validate_treatment_area_and_tags(
            request,
            updates.get('treatment_area', program.treatment_area),
            updates.get('tags', program.tags),
        )
    for field, value in updates.items():
        setattr(program, field, value)
    program.save()
    if 'prompting_template_id' in updates:
        program.targets.update(
            prompting_template_id=program.prompting_template_id,
            current_prompt_level_index=0,
        )
    if 'workflow_template_id' in updates:
        _apply_program_workflow_to_compatible_targets(request, program)
    return _serialize_org_program(program, request, include_targets=True)


@router.post('/org-programs/{program_id}/image', response=OrgProgramSchema)
def upload_org_program_image(request, program_id: int, file: UploadedFile = File(...)):
    require_permission(request, 'org_programs_edit')
    try:
        program = _org_qs(request).get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    validate_image_upload(file)
    program.image = file
    program.save(update_fields=['image'])
    return _serialize_org_program(program, request, include_targets=True)


@router.delete('/org-programs/{program_id}', response={204: None})
def archive_org_program(request, program_id: int):
    require_permission(request, 'org_programs_delete')
    try:
        program = _org_qs(request).get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    if program.is_locked:
        raise HttpError(400, 'This program is locked. Unlock it before deleting.')
    program.status = Program.Status.ARCHIVED
    program.archived_at = timezone.now()
    program.save(update_fields=['status', 'archived_at'])
    return 204, None


@router.post('/org-programs/{program_id}/lock', response=OrgProgramSchema)
def set_org_program_lock(request, program_id: int, data: SetOrgProgramLockRequest):
    require_permission(request, 'org_programs_edit')
    try:
        program = _org_qs(request).get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    program.is_locked = data.locked
    program.save(update_fields=['is_locked'])
    return _serialize_org_program(program, request, include_targets=True)


def _copy_image(source_image, dest) -> None:
    """Duplicates an image file's bytes onto `dest.image` (own storage key,
    own upload path) rather than pointing at the source's file — so later
    replacing/deleting one copy never affects the other."""
    if not source_image:
        return
    filename = source_image.name.rsplit('/', 1)[-1]
    dest.image.save(filename, ContentFile(source_image.read()), save=True)


def _copy_materials(source: Program, dest: Program, user) -> None:
    for material in source.materials.all():
        filename = material.file.name.rsplit('/', 1)[-1]
        copied = ProgramMaterial.objects.create(
            program=dest,
            title=material.title,
            material_type=material.material_type,
            content_type=material.content_type,
            file_size=material.file_size,
            created_by=user,
        )
        copied.file.save(filename, ContentFile(material.file.read()), save=True)


def _copy_program_to_client(source: Program, client_id: int, user) -> Program:
    """Deep-copy a program (+ modules, submodules, targets) to a different client."""
    dest = Program.objects.create(
        is_template=False,
        external_client_id=client_id,
        name=source.name,
        category=source.category,
        phase=source.phase,
        status=Program.Status.ACTIVE,
        treatment_area=source.treatment_area,
        tags=source.tags,
        objective=source.objective,
        instructions=source.instructions,
        instructions_html=source.instructions_html,
        professional_instructions_html=source.professional_instructions_html,
        custom_field_values=source.custom_field_values,
        prompting_template=source.prompting_template,
        workflow_template=source.workflow_template,
        display_order=source.display_order,
        created_by=user,
    )
    _copy_image(source.image, dest)
    _copy_materials(source, dest, user)
    # Clone modules + submodules, keeping a mapping from source id → dest instance
    module_map: dict[int, ProgramModule] = {}
    submodule_map: dict[int, ProgramSubmodule] = {}
    for mod in source.modules.prefetch_related('submodules').all():
        dest_mod = ProgramModule.objects.create(
            program=dest, name=mod.name, display_order=mod.display_order, created_by=user,
        )
        module_map[mod.id] = dest_mod
        for sub in mod.submodules.all():
            dest_sub = ProgramSubmodule.objects.create(
                module=dest_mod, name=sub.name, display_order=sub.display_order, created_by=user,
            )
            submodule_map[sub.id] = dest_sub
    for t in source.targets.all():
        reset_sub_items = [
            {k: v for k, v in item.items() if k != 'status'}
            for item in t.sub_items
        ]
        copied = Target.objects.create(
            program=dest,
            name=t.name,
            measurement_type=t.measurement_type,
            measurement=t.measurement,
            timer_type=t.timer_type,
            timer_duration_seconds=t.timer_duration_seconds,
            sub_items=reset_sub_items,
            sub_item_progression=t.sub_item_progression,
            default_sub_measurement_type=t.default_sub_measurement_type,
            default_sub_measurement=t.default_sub_measurement,
            default_sub_prompting_template=t.default_sub_prompting_template,
            default_sub_workflow_template=t.default_sub_workflow_template,
            prompting_template=t.prompting_template,
            sd_text=t.sd_text,
            teaching_instructions=t.teaching_instructions,
            instructions_html=t.instructions_html,
            interval_seconds=t.interval_seconds,
            interval_sync_with_session=t.interval_sync_with_session,
            interval_warn_before_end=t.interval_warn_before_end,
            interval_pause_on_warning=t.interval_pause_on_warning,
            interval_warn_seconds_before=t.interval_warn_seconds_before,
            interval_warning_sound=t.interval_warning_sound,
            status='waiting',
            display_order=t.display_order,
            is_visible_to_staff=t.is_visible_to_staff,
            module=module_map.get(t.module_id) if t.module_id else None,
            submodule=submodule_map.get(t.submodule_id) if t.submodule_id else None,
            created_by=user,
        )
        if copied.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES:
            _sync_target_sub_items(None, copied, copied.sub_items, user)
    dest.refresh_from_db()
    return dest


@router.post('/org-programs/{program_id}/assign', response={201: ProgramSchema})
def assign_org_program_to_client(request, program_id: int, data: AssignOrgProgramRequest):
    """Copy a facility-level program template to a specific client."""
    require_permission(request, 'client_programs_create')
    _assert_client_accessible(request, data.client_id)
    try:
        template = _org_qs(request).prefetch_related('targets').get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    dest = _copy_program_to_client(template, data.client_id, request.user)
    return 201, {**_serialize_program(dest, request, include_targets=True)}


@router.post('/org-programs/{program_id}/assign-bulk', response={201: list[ProgramSchema]})
def assign_org_program_to_clients_bulk(request, program_id: int, data: AssignOrgProgramBulkRequest):
    """Copy a facility-level program template to several clients at once."""
    require_permission(request, 'client_programs_create')
    try:
        template = _org_qs(request).prefetch_related('targets').get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    client_ids = list(dict.fromkeys(data.client_ids))  # de-dupe, keep order
    for client_id in client_ids:
        _assert_client_accessible(request, client_id)
    with transaction.atomic():
        dests = [_copy_program_to_client(template, client_id, request.user) for client_id in client_ids]
    return 201, [_serialize_program(dest, request, include_targets=True) for dest in dests]


@router.post('/programs/{program_id}/copy', response={201: ProgramSchema})
def copy_program_to_client(request, program_id: int, data: AssignOrgProgramRequest):
    """Copy any client program to another client."""
    _require_client_programs(request, 'create')
    _assert_client_accessible(request, data.client_id)
    source = _get_program_or_404(request, program_id)
    if source.is_template:
        raise HttpError(404, 'Program not found')
    dest = _copy_program_to_client(source, data.client_id, request.user)
    return 201, {**_serialize_program(dest, request, include_targets=True)}


def _duplicate_org_program(source: Program, user, name: str | None = None) -> Program:
    """Deep-copy an org-template program into a new template row, same shape
    as _copy_program_to_client but staying a template (no client)."""
    dest = Program.objects.create(
        is_template=True,
        external_client_id=None,
        name=name or f'{source.name} (Copy)',
        category=source.category,
        phase=source.phase,
        status=Program.Status.ACTIVE,
        treatment_area=source.treatment_area,
        tags=source.tags,
        objective=source.objective,
        instructions=source.instructions,
        instructions_html=source.instructions_html,
        professional_instructions_html=source.professional_instructions_html,
        custom_field_values=source.custom_field_values,
        prompting_template=source.prompting_template,
        workflow_template=source.workflow_template,
        display_order=source.display_order,
        folder=source.folder,
        created_by=user,
    )
    _copy_image(source.image, dest)
    _copy_materials(source, dest, user)
    module_map: dict[int, ProgramModule] = {}
    submodule_map: dict[int, ProgramSubmodule] = {}
    for mod in source.modules.prefetch_related('submodules').all():
        dest_mod = ProgramModule.objects.create(
            program=dest, name=mod.name, display_order=mod.display_order, created_by=user,
        )
        module_map[mod.id] = dest_mod
        for sub in mod.submodules.all():
            dest_sub = ProgramSubmodule.objects.create(
                module=dest_mod, name=sub.name, display_order=sub.display_order, created_by=user,
            )
            submodule_map[sub.id] = dest_sub
    for t in source.targets.all():
        copied = Target.objects.create(
            program=dest,
            name=t.name,
            measurement_type=t.measurement_type,
            measurement=t.measurement,
            timer_type=t.timer_type,
            timer_duration_seconds=t.timer_duration_seconds,
            sub_items=t.sub_items,
            sub_item_progression=t.sub_item_progression,
            default_sub_measurement_type=t.default_sub_measurement_type,
            default_sub_measurement=t.default_sub_measurement,
            default_sub_prompting_template=t.default_sub_prompting_template,
            default_sub_workflow_template=t.default_sub_workflow_template,
            prompting_template=t.prompting_template,
            sd_text=t.sd_text,
            teaching_instructions=t.teaching_instructions,
            instructions_html=t.instructions_html,
            interval_seconds=t.interval_seconds,
            interval_sync_with_session=t.interval_sync_with_session,
            interval_warn_before_end=t.interval_warn_before_end,
            interval_pause_on_warning=t.interval_pause_on_warning,
            interval_warn_seconds_before=t.interval_warn_seconds_before,
            interval_warning_sound=t.interval_warning_sound,
            status=t.status,
            display_order=t.display_order,
            is_visible_to_staff=t.is_visible_to_staff,
            module=module_map.get(t.module_id) if t.module_id else None,
            submodule=submodule_map.get(t.submodule_id) if t.submodule_id else None,
            created_by=user,
        )
        if copied.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES:
            _sync_target_sub_items(None, copied, copied.sub_items, user)
    dest.refresh_from_db()
    return dest


@router.post('/org-programs/{program_id}/duplicate', response={201: OrgProgramSchema})
def duplicate_org_program(request, program_id: int, data: DuplicateOrgProgramRequest):
    """Create a new template program in the Library from an existing one.
    Allowed even if the source is locked — locking only blocks edits to the
    source row itself, not making copies of it."""
    require_permission(request, 'org_programs_create')
    try:
        template = _org_qs(request).prefetch_related('targets').get(id=program_id)
    except Program.DoesNotExist:
        raise HttpError(404, 'Program not found')
    dest = _duplicate_org_program(template, request.user, name=data.name)
    return 201, _serialize_org_program(dest, request, include_targets=True)


# ---------------------------------------------------------------------------
# Central library (platform-owned reference programs, importable by any org)
#
# Backed by apps.central_library.CentralProgram/CentralTarget — a plain
# shared-schema model (SHARED_APPS), not a tenant-scoped one. There's exactly
# one catalog, authored by superusers via Django admin; no per-org schema
# switching is needed to read it, unlike apps.programs (still a TENANT_APP).
# ---------------------------------------------------------------------------

def _central_qs():
    return CentralProgram.objects.filter(status=CentralProgram.Status.ACTIVE)


def _central_import_progress(request) -> dict[int, int]:
    """central_program_id -> how many of its targets are already copied into
    the caller's linked org program (0 if there's no linked program at all).
    Used both to show "Already in Library" only once every target has been
    pulled in, and to render a partial-progress fill bar otherwise."""
    rows = (
        Program.objects
        .filter(
            _same_practice_q(request.user, 'created_by__'),
            source_central_program_id__isnull=False,
            is_template=True,
        )
        .annotate(copied_count=models.Count('targets'))
        .values_list('source_central_program_id', 'copied_count')
    )
    return {central_id: count for central_id, count in rows}


def _serialize_central_program(
    program: CentralProgram, request, include_targets: bool = False, import_progress: dict[int, int] = {},
) -> dict:
    targets = []
    if include_targets:
        linked = _find_linked_org_program(program, request.user)
        copied_names = set(linked.targets.values_list('name', flat=True)) if linked else set()
        targets = [
            {
                'id': target.id, 'name': target.name, 'status': 'waiting',
                'measurement_type': target.measurement_type,
                'measurement': target.measurement, 'timer_type': target.timer_type,
                'timer_duration_seconds': target.timer_duration_seconds,
                'display_order': target.display_order, 'is_visible_to_staff': target.is_visible_to_staff,
                'already_copied': target.name in copied_names,
                'setting_ids': [setting.pk for setting in target.settings.all()],
            }
            for target in program.targets.all()
        ]
    target_count = program.targets.count()
    imported_target_count = min(import_progress.get(program.id, 0), target_count)
    return {
        'id': program.id,
        'is_template': True,
        'name': program.name,
        'setting_ids': [setting.pk for setting in program.settings.all()],
        'configuration': program.configuration,
        'instructions_html': program.configuration.get('instructions_html', ''),
        'professional_instructions_html': program.configuration.get('professional_instructions_html', ''),
        'custom_field_values': program.configuration.get('custom_field_values', {}),
        'category': program.category,
        'status': program.status,
        'phase': program.phase,
        'treatment_area': program.treatment_area,
        'tags': program.tags,
        'objective': program.objective,
        'instructions': program.instructions,
        'prompting_template_id': None,
        'folder_id': program.folder_id,
        'image_url': _optimized_program_image_url(request, program.image),
        'already_imported': target_count > 0 and imported_target_count >= target_count,
        'imported_target_count': imported_target_count,
        'display_order': program.display_order,
        'target_count': target_count,
        'targets': targets,
        'created_at': program.created_at,
        'updated_at': program.updated_at,
    }


def _get_central_folder_or_404(folder_id: int) -> CentralProgramFolder:
    try:
        return CentralProgramFolder.objects.get(id=folder_id)
    except CentralProgramFolder.DoesNotExist:
        raise HttpError(404, 'Folder not found')


def _get_superadmin_central_program_or_404(program_id: int) -> CentralProgram:
    try:
        return CentralProgram.objects.prefetch_related('targets', 'settings', 'targets__settings').get(id=program_id)
    except CentralProgram.DoesNotExist:
        raise HttpError(404, 'Program not found')


def _get_central_target_or_404(target_id: int) -> CentralTarget:
    try:
        return CentralTarget.objects.select_related('program').get(id=target_id)
    except CentralTarget.DoesNotExist:
        raise HttpError(404, 'Target not found')


def _clean_central_configuration(configuration):
    result = dict(configuration or {})
    for key in ('instructions_html', 'professional_instructions_html'):
        if key in result:
            result[key] = sanitize_kb_html(result[key])
    return result


def _sync_central_labels(program):
    area = program.settings.filter(kind='treatment_area').first()
    tags = list(program.settings.filter(kind='tag').values_list('name', flat=True))
    if area:
        program.treatment_area = area.name
    if tags:
        program.tags = tags
    program.save()
    sync_legacy_links(program)


def _validate_central_target_settings(settings, measurement):
    for setting in settings:
        if setting.kind == 'workflow' and not _workflow_matches_measurement(
                SimpleNamespace(phases=setting.configuration['phases']), measurement):
            raise HttpError(400, 'Central workflow does not match the selected measurement')


def _validate_central_sub_items(items):
    for item in items:
        if {'prompting_template_id', 'workflow_template_id'}.intersection(item):
            raise HttpError(400, 'Central steps must link central setting_ids, not facility template IDs')
        linked = validate_setting_links(item.get('setting_ids', []), target=True)
        if any(setting.kind not in {'prompting', 'workflow'} for setting in linked):
            raise HttpError(400, 'Steps accept prompting and workflow settings only')


def _validate_central_program_fields(data) -> None:
    category = getattr(data, 'category', None)
    if category is not None and category not in CentralProgram.Category.values:
        raise HttpError(400, f'Invalid category "{category}"')
    phase = getattr(data, 'phase', None)
    if phase is not None and phase not in CentralProgram.Phase.values:
        raise HttpError(400, f'Invalid phase "{phase}"')
    status = getattr(data, 'status', None)
    if status is not None and status not in CentralProgram.Status.values:
        raise HttpError(400, f'Invalid status "{status}"')
    folder_id = getattr(data, 'folder_id', None)
    if folder_id is not None and not CentralProgramFolder.objects.filter(id=folder_id).exists():
        raise HttpError(404, 'Folder not found')


def _serialize_superadmin_central_target(target: CentralTarget) -> dict:
    return {
        'id': target.id,
        'program_id': target.program_id,
        'name': target.name,
        'setting_ids': [setting.pk for setting in target.settings.all()],
        'configuration': target.configuration,
        'measurement_type': target.measurement_type,
        'measurement': target.measurement,
        'timer_type': target.timer_type,
        'timer_duration_seconds': target.timer_duration_seconds,
        'sub_items': target.sub_items,
        'sd_text': target.sd_text,
        'teaching_instructions': target.teaching_instructions,
        'prompting_levels': target.prompting_levels,
        'display_order': target.display_order,
        'is_visible_to_staff': target.is_visible_to_staff,
    }


def _serialize_superadmin_central_program(program: CentralProgram, request, include_targets: bool = False) -> dict:
    target_count = program.targets.count()
    return {
        'id': program.id,
        'is_template': True,
        'name': program.name,
        'setting_ids': [setting.pk for setting in program.settings.all()],
        'configuration': program.configuration,
        'category': program.category,
        'status': program.status,
        'phase': program.phase,
        'treatment_area': program.treatment_area,
        'tags': program.tags,
        'objective': program.objective,
        'instructions': program.instructions,
        'prompting_template_id': None,
        'folder_id': program.folder_id,
        'image_url': _optimized_program_image_url(request, program.image),
        'already_imported': False,
        'imported_target_count': 0,
        'display_order': program.display_order,
        'target_count': target_count,
        'targets': [
            {
                'id': target.id,
                'name': target.name,
                'setting_ids': [setting.pk for setting in target.settings.all()],
                'status': 'waiting',
                'measurement_type': target.measurement_type,
                'measurement': target.measurement,
                'timer_type': target.timer_type,
                'timer_duration_seconds': target.timer_duration_seconds,
                'display_order': target.display_order,
                'is_visible_to_staff': target.is_visible_to_staff,
            }
            for target in program.targets.all()
        ] if include_targets else [],
        'created_at': program.created_at,
        'updated_at': program.updated_at,
    }


def _normalize_central_target_payload(payload) -> tuple[str, str, int | None]:
    measurement_type = payload.measurement_type
    _validate_measurement_type(measurement_type, allow_legacy=False)
    return _resolve_measurement_fields(
        measurement_type,
        payload.measurement,
        payload.timer_type,
        payload.timer_duration_seconds,
    )


@router.get('/superadmin/central-program-folders', response=list[CentralProgramFolderSchema])
def superadmin_list_central_program_folders(request):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    return [
        {
            'id': folder.id,
            'name': folder.name,
            'display_order': folder.display_order,
            'program_count': folder.programs.count(),
        }
        for folder in CentralProgramFolder.objects.all()
    ]


@router.post('/superadmin/central-program-folders', response={201: CentralProgramFolderSchema})
def superadmin_create_central_program_folder(request, data: CentralProgramFolderRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    folder = CentralProgramFolder.objects.create(
        name=data.name,
        display_order=data.display_order,
        created_by=request.user,
    )
    return 201, {
        'id': folder.id,
        'name': folder.name,
        'display_order': folder.display_order,
        'program_count': 0,
    }


@router.patch('/superadmin/central-program-folders/{folder_id}', response=CentralProgramFolderSchema)
def superadmin_update_central_program_folder(request, folder_id: int, data: CentralProgramFolderRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    folder = _get_central_folder_or_404(folder_id)
    folder.name = data.name
    folder.display_order = data.display_order
    folder.save(update_fields=['name', 'display_order', 'updated_at'])
    return {
        'id': folder.id,
        'name': folder.name,
        'display_order': folder.display_order,
        'program_count': folder.programs.count(),
    }


@router.delete('/superadmin/central-program-folders/{folder_id}', response={204: None})
def superadmin_delete_central_program_folder(request, folder_id: int):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    folder = _get_central_folder_or_404(folder_id)
    folder.delete()
    return 204, None


@router.get('/superadmin/central-programs', response=list[OrgProgramSchema])
def superadmin_list_central_programs(request):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    qs = CentralProgram.objects.prefetch_related('targets', 'settings', 'targets__settings').all()
    return [_serialize_superadmin_central_program(program, request) for program in qs]


@router.post('/superadmin/central-programs', response={201: OrgProgramSchema})
@transaction.atomic
def superadmin_create_central_program(request, data: CentralProgramRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    _validate_central_program_fields(data)
    linked_settings = validate_setting_links(data.setting_ids)
    program = CentralProgram.objects.create(
        configuration=_clean_central_configuration(data.configuration.model_dump()),
        name=data.name,
        category=data.category,
        phase=data.phase,
        status=data.status,
        treatment_area=data.treatment_area,
        tags=data.tags,
        objective=data.objective,
        instructions=data.instructions,
        folder_id=data.folder_id,
        display_order=data.display_order,
        created_by=request.user,
    )
    program.settings.set(linked_settings)
    _sync_central_labels(program)
    for index, target_data in enumerate(data.targets):
        _create_central_target(program, target_data, display_order=index)
    return 201, _serialize_superadmin_central_program(program, request, include_targets=True)


@router.get('/superadmin/central-programs/{program_id}', response=OrgProgramSchema)
def superadmin_get_central_program(request, program_id: int):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    program = _get_superadmin_central_program_or_404(program_id)
    return _serialize_superadmin_central_program(program, request, include_targets=True)


@router.patch('/superadmin/central-programs/{program_id}', response=OrgProgramSchema)
@transaction.atomic
def superadmin_update_central_program(request, program_id: int, data: CentralProgramUpdateRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    _validate_central_program_fields(data)
    program = _get_superadmin_central_program_or_404(program_id)
    updates = data.dict(exclude_unset=True)
    ids = updates.pop('setting_ids', None)
    if ids is not None:
        program.settings.set(validate_setting_links(ids))
    for field, value in updates.items():
        setattr(program, field, _clean_central_configuration(value) if field == 'configuration' else value)
    program.save()
    _sync_central_labels(program)
    return _serialize_superadmin_central_program(program, request, include_targets=True)


@router.post('/superadmin/central-programs/{program_id}/image', response=OrgProgramSchema)
def superadmin_upload_central_program_image(request, program_id: int, file: UploadedFile = File(...)):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    program = _get_superadmin_central_program_or_404(program_id)
    validate_image_upload(file)
    program.image = file
    program.save(update_fields=['image', 'updated_at'])
    return _serialize_superadmin_central_program(program, request, include_targets=True)


@router.delete('/superadmin/central-programs/{program_id}', response={204: None})
def superadmin_delete_central_program(request, program_id: int):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    program = _get_superadmin_central_program_or_404(program_id)
    program.delete()
    return 204, None


@router.get('/superadmin/central-programs/{program_id}/targets', response=list[CentralTargetSchema])
def superadmin_list_central_targets(request, program_id: int):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    program = _get_superadmin_central_program_or_404(program_id)
    return [_serialize_superadmin_central_target(target) for target in program.targets.all()]


@router.post('/superadmin/central-programs/{program_id}/targets', response={201: CentralTargetSchema})
@transaction.atomic
def superadmin_create_central_target(request, program_id: int, data: CentralTargetRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    program = _get_superadmin_central_program_or_404(program_id)
    target = _create_central_target(program, data)
    return 201, _serialize_superadmin_central_target(target)


def _create_central_target(program, data: CentralTargetRequest, *, display_order=None):
    measurement, timer_type, timer_duration_seconds = _normalize_central_target_payload(data)
    linked_settings = validate_setting_links(data.setting_ids, target=True)
    _validate_central_target_settings(linked_settings, measurement)
    _validate_central_sub_items(data.sub_items)
    target = CentralTarget.objects.create(
        configuration=_clean_central_configuration(data.configuration.model_dump()),
        program=program,
        name=data.name,
        measurement_type=data.measurement_type,
        measurement=measurement,
        timer_type=timer_type,
        timer_duration_seconds=timer_duration_seconds,
        sub_items=data.sub_items,
        sd_text=data.sd_text,
        teaching_instructions=data.teaching_instructions,
        prompting_levels=data.prompting_levels,
        display_order=data.display_order if display_order is None else display_order,
        is_visible_to_staff=data.is_visible_to_staff,
    )
    target.settings.set(linked_settings)
    sync_legacy_links(target)
    return target


@router.patch('/superadmin/central-targets/{target_id}', response=CentralTargetSchema)
@transaction.atomic
def superadmin_update_central_target(request, target_id: int, data: CentralTargetUpdateRequest):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    target = _get_central_target_or_404(target_id)
    updates = data.dict(exclude_unset=True)
    ids = updates.pop('setting_ids', None)
    linked_settings = validate_setting_links(ids, target=True) if ids is not None else list(target.settings.all())
    if 'sub_items' in updates:
        _validate_central_sub_items(updates['sub_items'])
    next_measurement_type = updates.get('measurement_type', target.measurement_type)
    measurement_payload = SimpleNamespace(
        measurement_type=next_measurement_type,
        measurement=updates.get('measurement', target.measurement),
        timer_type=updates.get('timer_type', target.timer_type),
        timer_duration_seconds=updates.get('timer_duration_seconds', target.timer_duration_seconds),
    )
    measurement, timer_type, timer_duration_seconds = _normalize_central_target_payload(measurement_payload)
    _validate_central_target_settings(linked_settings, measurement)
    for field, value in updates.items():
        if field not in {'measurement', 'timer_type', 'timer_duration_seconds'}:
            setattr(target, field, _clean_central_configuration(value) if field == 'configuration' else value)
    target.measurement = measurement
    target.timer_type = timer_type
    target.timer_duration_seconds = timer_duration_seconds
    target.save()
    if ids is not None:
        target.settings.set(linked_settings)
    if 'prompting_levels' in updates and ids is None:
        target.settings.remove(*target.settings.filter(kind='prompting'))
        sync_legacy_links(target)
    return _serialize_superadmin_central_target(target)


@router.delete('/superadmin/central-targets/{target_id}', response={204: None})
def superadmin_delete_central_target(request, target_id: int):
    require_superadmin_or_delegated(request, 'manage_central_programs')
    target = _get_central_target_or_404(target_id)
    target.delete()
    return 204, None


@router.get('/central-programs', response=list[OrgProgramSchema])
def list_central_programs(
    request, category: str | None = None,
    folder_id: int | None = None, unfiled: bool = False,
):
    require_permission(request, 'central_library_view')
    qs = _central_qs()
    if category:
        qs = qs.filter(category=category)
    if folder_id is not None:
        qs = qs.filter(folder_id=folder_id)
    elif unfiled:
        qs = qs.filter(folder_id__isnull=True)
    import_progress = _central_import_progress(request)
    return [_serialize_central_program(p, request, import_progress=import_progress) for p in qs.prefetch_related('targets', 'settings', 'targets__settings')]


# Registered before /central-programs/{program_id} below — same routing
# gotcha as apps.programs.api's org-program folders: Django's resolver
# matches in registration order, and an untyped path param would otherwise
# swallow the literal 'folders' segment and 405 instead of reaching these.
@router.get('/central-programs/folders', response=list[CentralProgramFolderSchema])
def list_central_program_folders(request):
    require_permission(request, 'central_library_view')
    return [
        {
            'id': f.id,
            'name': f.name,
            'display_order': f.display_order,
            'program_count': f.programs.filter(status=CentralProgram.Status.ACTIVE).count(),
        }
        for f in CentralProgramFolder.objects.all()
    ]


@router.post('/central-programs/folders/{folder_id}/import', response={201: ImportCentralFolderResult})
@transaction.atomic
def import_central_folder(request, folder_id: int):
    """Import every not-yet-imported program in a Central Library folder into
    the caller's org library in one shot, filing them all into a same-named
    org ProgramFolder (created if it doesn't already exist)."""
    require_permission(request, 'central_library_import')
    try:
        central_folder = CentralProgramFolder.objects.get(id=folder_id)
    except CentralProgramFolder.DoesNotExist:
        raise HttpError(404, 'Folder not found')

    org_folder, _created = ProgramFolder.objects.get_or_create(
        name=central_folder.name,
        defaults={'created_by': request.user},
    )
    import_progress = _central_import_progress(request)
    imported_count = 0
    skipped_count = 0
    for central_program in central_folder.programs.filter(status=CentralProgram.Status.ACTIVE):
        target_count = central_program.targets.count()
        copied_count = import_progress.get(central_program.id, 0)
        if target_count > 0 and copied_count >= target_count:
            skipped_count += 1
            continue
        # Also covers a program only partially copied so far (e.g. via a
        # prior single-target copy) — _clone_central_program tops it up
        # with whatever targets it's still missing rather than duplicating it.
        dest = _clone_central_program(central_program.id, request.user)
        if dest.folder_id is None:  # don't move a program the caller already filed elsewhere
            dest.folder = org_folder
            dest.save(update_fields=['folder'])
        imported_count += 1

    return 201, {
        'folder_id': org_folder.id,
        'folder_name': org_folder.name,
        'imported_count': imported_count,
        'skipped_count': skipped_count,
    }


@router.get('/central-programs/{program_id}', response=OrgProgramSchema)
def get_central_program(request, program_id: int):
    require_permission(request, 'central_library_view')
    try:
        program = _central_qs().prefetch_related('targets', 'settings', 'targets__settings').get(id=program_id)
    except CentralProgram.DoesNotExist:
        raise HttpError(404, 'Program not found')
    return _serialize_central_program(program, request, include_targets=True, import_progress=_central_import_progress(request))


def _find_linked_org_program(source: CentralProgram, user) -> Program | None:
    """The caller's own program already linked to this Central Library
    program, if any — whether that link was made by a prior whole-program
    import or by a prior single-target copy. Both funnel through this so a
    central program never ends up duplicated across multiple org programs."""
    return (
        Program.objects
        .filter(_same_practice_q(user, 'created_by__'), source_central_program_id=source.id, is_template=True)
        .order_by('id')
        .first()
    )


def _create_linked_org_program(source: CentralProgram, user) -> Program:
    dest = Program.objects.create(
        is_template=True,
        external_client_id=None,
        status=Program.Status.ACTIVE,
        name=source.name,
        category=source.category,
        phase=source.phase,
        treatment_area=source.treatment_area,
        tags=source.tags,
        objective=source.objective,
        instructions=source.instructions,
        source_central_program_id=source.id,
        display_order=source.display_order,
        created_by=user,
    )
    apply_program_settings(dest, source, user)
    _copy_image(source.image, dest)
    return dest


def _append_central_targets(dest: Program, targets, user) -> None:
    """Copy linked settings into this facility, then attach local IDs only."""
    start_order = dest.targets.count()
    for i, t in enumerate(targets):
        sync_legacy_links(t)
        linked = pull_links(t, user)
        prompting = linked.get('prompting', [(None, dest.prompting_template)])[0][1]
        workflow = linked.get('workflow', [(None, dest.workflow_template)])[0][1]
        measurement, timer_type, timer_duration_seconds = _resolve_measurement_fields(
            t.measurement_type, t.measurement or None, t.timer_type or None, t.timer_duration_seconds,
        )
        if workflow and not _workflow_matches_measurement(workflow, measurement):
            if linked.get('workflow'):
                raise HttpError(400, f'Workflow does not match target "{t.name}" measurement')
            workflow = None  # mixed-measurement programs inherit only compatible defaults
        starting = linked.get('target_status', [])
        if not starting:
            source_status = t.program.settings.filter(kind='target_status').first()
            if source_status:
                starting = [(source_status.pk, pull_setting(source_status, user))]
        fallback = _settings_qs(TargetStatus, SimpleNamespace(user=user), include_org_defaults=True).filter(is_default=True).first()
        status = starting[0][1].key if starting else (fallback.key if fallback else 'waiting')
        sub_items = []
        for raw in t.sub_items:
            step = dict(raw)
            ids = step.pop('setting_ids', [])
            for setting in validate_setting_links(ids, target=True):
                if setting.kind not in {'prompting', 'workflow'}:
                    raise HttpError(400, 'Steps accept prompting and workflow settings')
                local = pull_setting(setting, user)
                step['prompting_template_id' if setting.kind == 'prompting' else 'workflow_template_id'] = local.pk
            sub_items.append(step)
        config = dict(t.configuration)
        if config.get('mastery_mode') == 'automatic' and workflow is None:
            raise HttpError(400, f'Automatic mastery for "{t.name}" requires a compatible workflow')
        copied = Target.objects.create(
            program=dest, name=t.name, measurement_type=t.measurement_type,
            measurement=measurement, timer_type=timer_type, timer_duration_seconds=timer_duration_seconds,
            sub_items=sub_items,
            sd_text=t.sd_text, teaching_instructions=t.teaching_instructions,
            display_order=start_order + i, is_visible_to_staff=t.is_visible_to_staff,
            prompting_template=prompting, workflow_template=workflow, status=status,
            current_prompt_level_index=_initial_prompt_level_index(prompting),
            created_by=user, **config,
        )
        if copied.measurement_type in _SUB_ITEM_MEASUREMENT_TYPES:
            _sync_target_sub_items(SimpleNamespace(user=user), copied, copied.sub_items, user)


@transaction.atomic
def _clone_central_program(program_id: int, user) -> Program:
    """Deep-copies a Central Library program (+ targets) into the calling
    user's own organization. A target's optional `prompting_levels` becomes
    a new org-owned PromptingTemplate — PromptingTemplate is tenant-scoped,
    so cloning (not referencing) is the only option, and it also means each
    org gets its own editable copy rather than a shared read-only one.

    If this central program is already linked to one of the caller's own
    programs — e.g. because a target was copied individually before the
    whole program was — this tops that program up with whatever targets it
    is still missing, rather than creating a second, duplicate program.
    """
    try:
        source = _central_qs().select_for_update().prefetch_related('targets', 'settings', 'targets__settings').get(id=program_id)
    except CentralProgram.DoesNotExist:
        raise HttpError(404, 'Program not found')

    dest = _find_linked_org_program(source, user)
    if dest is not None:
        existing_names = set(dest.targets.values_list('name', flat=True))
        missing = [t for t in source.targets.all() if t.name not in existing_names]
        if not missing:
            raise HttpError(409, f'"{source.name}" is already in your Program Library.')
        _append_central_targets(dest, missing, user)
        dest.refresh_from_db()
        return dest

    dest = _create_linked_org_program(source, user)
    # Central programs have no modules/submodules, so no mapping needed here.
    _append_central_targets(dest, source.targets.all(), user)
    dest.refresh_from_db()
    return dest


@router.post('/central-programs/{program_id}/import', response={201: OrgProgramSchema})
def import_central_program(request, program_id: int):
    """Import a Central Library program into the caller's own org library."""
    require_permission(request, 'central_library_import')
    dest = _clone_central_program(program_id, request.user)
    return 201, _serialize_org_program(dest, request, include_targets=True)


@transaction.atomic
def _clone_central_target_as_program(program_id: int, target_id: int, user) -> Program:
    """Copy a single target out of a Central Library program into the
    caller's Library. If this central program is already linked to one of
    the caller's own programs — a prior whole-program import, or a prior
    single-target copy — the target is pulled into that same program
    instead of spinning up a duplicate. Only when no linked program exists
    yet is a new one created, mirroring the source program's metadata
    (name, category, image, etc.) so it starts out as a coherent program
    rather than an orphaned single target."""
    try:
        source = _central_qs().select_for_update().get(id=program_id)
    except CentralProgram.DoesNotExist:
        raise HttpError(404, 'Program not found')
    try:
        t = source.targets.get(id=target_id)
    except ObjectDoesNotExist:
        raise HttpError(404, 'Target not found')

    dest = _find_linked_org_program(source, user)
    if dest is not None:
        if dest.targets.filter(name=t.name).exists():
            return dest  # already pulled in — nothing new to do
        _append_central_targets(dest, [t], user)
        dest.refresh_from_db()
        return dest

    dest = _create_linked_org_program(source, user)
    _append_central_targets(dest, [t], user)
    dest.refresh_from_db()
    return dest


@router.post('/central-programs/{program_id}/targets/{target_id}/import', response={201: OrgProgramSchema})
def import_central_target(request, program_id: int, target_id: int):
    """Copy a single target out of a Central Library program — lands as its
    own new program in the caller's Library (see import_central_program to
    copy the whole program with all its targets instead)."""
    require_permission(request, 'central_library_import')
    dest = _clone_central_target_as_program(program_id, target_id, request.user)
    return 201, _serialize_org_program(dest, request, include_targets=True)


# ---------------------------------------------------------------------------
# Program Modules & Submodules
# ---------------------------------------------------------------------------

def _serialize_module(module: ProgramModule) -> dict:
    submodule_target_counts = {
        row['submodule_id']: row['count']
        for row in module.targets.filter(submodule_id__isnull=False)
        .values('submodule_id')
        .annotate(count=models.Count('id'))
    }
    return {
        'id': module.id,
        'program_id': module.program_id,
        'name': module.name,
        'display_order': module.display_order,
        'target_count': module.targets.count(),
        'submodules': [
            {
                'id': s.id,
                'module_id': s.module_id,
                'name': s.name,
                'display_order': s.display_order,
                'target_count': submodule_target_counts.get(s.id, 0),
                'created_at': s.created_at,
                'updated_at': s.updated_at,
            }
            for s in module.submodules.all()
        ],
        'created_at': module.created_at,
        'updated_at': module.updated_at,
    }


@router.get('/programs/{program_id}/modules', response=list[ProgramModuleSchema])
def list_modules(request, program_id: int):
    _require_program_read(request)
    _get_program_or_404(request, program_id)
    return [_serialize_module(m) for m in ProgramModule.objects.filter(program_id=program_id).prefetch_related('submodules')]


@router.post('/programs/{program_id}/modules', response={201: ProgramModuleSchema})
def create_module(request, program_id: int, data: ProgramModuleRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    module = ProgramModule.objects.create(
        program=program,
        name=data.name,
        display_order=data.display_order,
        created_by=request.user,
    )
    return 201, _serialize_module(module)


@router.patch('/programs/{program_id}/modules/{module_id}', response=ProgramModuleSchema)
def update_module(request, program_id: int, module_id: int, data: ProgramModuleRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    try:
        module = ProgramModule.objects.prefetch_related('submodules').get(id=module_id, program_id=program_id)
    except ProgramModule.DoesNotExist:
        raise HttpError(404, 'Module not found')
    for k, v in data.dict().items():
        setattr(module, k, v)
    module.save()
    return _serialize_module(module)


@router.delete('/programs/{program_id}/modules/{module_id}', response={204: None})
def delete_module(request, program_id: int, module_id: int):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    try:
        ProgramModule.objects.get(id=module_id, program_id=program_id).delete()
    except ProgramModule.DoesNotExist:
        raise HttpError(404, 'Module not found')
    return 204, None


@router.post('/programs/{program_id}/modules/reorder', response={200: None})
def reorder_modules(request, program_id: int, data: ReorderModulesRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    for order, module_id in enumerate(data.ordered_ids):
        ProgramModule.objects.filter(id=module_id, program_id=program_id).update(display_order=order)
    return 200, None


@router.post('/programs/{program_id}/modules/{module_id}/submodules', response={201: ProgramSubmoduleSchema})
def create_submodule(request, program_id: int, module_id: int, data: ProgramSubmoduleRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    try:
        module = ProgramModule.objects.get(id=module_id, program_id=program_id)
    except ProgramModule.DoesNotExist:
        raise HttpError(404, 'Module not found')
    submodule = ProgramSubmodule.objects.create(
        module=module,
        name=data.name,
        display_order=data.display_order,
        created_by=request.user,
    )
    return 201, {
        'id': submodule.id,
        'module_id': submodule.module_id,
        'name': submodule.name,
        'display_order': submodule.display_order,
        'created_at': submodule.created_at,
        'updated_at': submodule.updated_at,
    }


@router.patch('/programs/{program_id}/modules/{module_id}/submodules/{submodule_id}', response=ProgramSubmoduleSchema)
def update_submodule(request, program_id: int, module_id: int, submodule_id: int, data: ProgramSubmoduleRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    try:
        submodule = ProgramSubmodule.objects.get(id=submodule_id, module_id=module_id)
    except ProgramSubmodule.DoesNotExist:
        raise HttpError(404, 'Submodule not found')
    for k, v in data.dict().items():
        setattr(submodule, k, v)
    submodule.save()
    return {
        'id': submodule.id,
        'module_id': submodule.module_id,
        'name': submodule.name,
        'display_order': submodule.display_order,
        'created_at': submodule.created_at,
        'updated_at': submodule.updated_at,
    }


@router.delete('/programs/{program_id}/modules/{module_id}/submodules/{submodule_id}', response={204: None})
def delete_submodule(request, program_id: int, module_id: int, submodule_id: int):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    try:
        ProgramSubmodule.objects.get(id=submodule_id, module_id=module_id).delete()
    except ProgramSubmodule.DoesNotExist:
        raise HttpError(404, 'Submodule not found')
    return 204, None


@router.post('/programs/{program_id}/modules/{module_id}/submodules/reorder', response={200: None})
def reorder_submodules(request, program_id: int, module_id: int, data: ReorderSubmodulesRequest):
    _require_program_write(request, 'edit')
    program = _get_program_or_404(request, program_id)
    _check_program_write(request, program, 'edit')
    for order, submodule_id in enumerate(data.ordered_ids):
        ProgramSubmodule.objects.filter(id=submodule_id, module_id=module_id).update(display_order=order)
    return 200, None


# ---------------------------------------------------------------------------
# Treatment Areas
# ---------------------------------------------------------------------------

@router.get('/programs/settings/treatment-areas', response=list[TreatmentAreaSchema])
def list_treatment_areas(request, include_inactive: bool = False):
    qs = _settings_qs(TreatmentArea, request)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)


@router.post('/programs/settings/treatment-areas', response={201: TreatmentAreaSchema})
def create_treatment_area(request, data: TreatmentAreaRequest):
    _require_settings_permission(request, 'settings_treatment_areas_create')
    _check_unique_name(TreatmentArea, request, data.name)
    return 201, TreatmentArea.objects.create(created_by=request.user, **data.dict())


@router.patch('/programs/settings/treatment-areas/{pk}', response=TreatmentAreaSchema)
def update_treatment_area(request, pk: int, data: TreatmentAreaRequest):
    _require_settings_permission(request, 'settings_treatment_areas_edit')
    try:
        obj = _settings_qs(TreatmentArea, request).get(id=pk)
    except TreatmentArea.DoesNotExist:
        raise HttpError(404, 'Not found')
    _check_unique_name(TreatmentArea, request, data.name, exclude_id=pk)
    for k, v in data.dict(exclude_none=True).items():
        setattr(obj, k, v)
    obj.save()
    return obj


@router.delete('/programs/settings/treatment-areas/{pk}', response={204: None})
def delete_treatment_area(request, pk: int):
    _require_settings_permission(request, 'settings_treatment_areas_delete')
    try:
        _settings_qs(TreatmentArea, request).get(id=pk).delete()
    except TreatmentArea.DoesNotExist:
        raise HttpError(404, 'Not found')
    return 204, None


# ---------------------------------------------------------------------------
# Program Tags
# ---------------------------------------------------------------------------

@router.get('/programs/settings/tags', response=list[ProgramTagSchema])
def list_program_tags(request, include_inactive: bool = False):
    qs = _settings_qs(ProgramTag, request)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)


@router.post('/programs/settings/tags', response={201: ProgramTagSchema})
def create_program_tag(request, data: ProgramTagRequest):
    _require_settings_permission(request, 'settings_tags_create')
    _check_unique_name(ProgramTag, request, data.name)
    return 201, ProgramTag.objects.create(created_by=request.user, **data.dict())


@router.patch('/programs/settings/tags/{pk}', response=ProgramTagSchema)
def update_program_tag(request, pk: int, data: ProgramTagRequest):
    _require_settings_permission(request, 'settings_tags_edit')
    try:
        obj = _settings_qs(ProgramTag, request).get(id=pk)
    except ProgramTag.DoesNotExist:
        raise HttpError(404, 'Not found')
    _check_unique_name(ProgramTag, request, data.name, exclude_id=pk)
    for k, v in data.dict(exclude_none=True).items():
        setattr(obj, k, v)
    obj.save()
    return obj


@router.delete('/programs/settings/tags/{pk}', response={204: None})
def delete_program_tag(request, pk: int):
    _require_settings_permission(request, 'settings_tags_delete')
    try:
        _settings_qs(ProgramTag, request).get(id=pk).delete()
    except ProgramTag.DoesNotExist:
        raise HttpError(404, 'Not found')
    return 204, None


# ---------------------------------------------------------------------------
# Program Prototypes
# ---------------------------------------------------------------------------

def _validate_prototype_templates(request, payload: dict) -> None:
    for field, model in (('prompting_template_id', PromptingTemplate), ('workflow_template_id', WorkflowTemplate)):
        template_id = payload.get(field)
        if template_id is not None and not _settings_qs(model, request).filter(id=template_id).exists():
            raise HttpError(400, f'Unknown {model.__name__}')


@router.get('/programs/settings/prototypes', response=list[ProgramPrototypeSchema])
def list_program_prototypes(request, include_inactive: bool = False):
    qs = _settings_qs(ProgramPrototype, request)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)


@router.post('/programs/settings/prototypes', response={201: ProgramPrototypeSchema})
def create_program_prototype(request, data: ProgramPrototypeRequest):
    _require_settings_permission(request, 'settings_program_prototypes_create')
    _check_unique_name(ProgramPrototype, request, data.name)
    payload = data.dict()
    _validate_prototype_templates(request, payload)
    return 201, ProgramPrototype.objects.create(created_by=request.user, **payload)


@router.patch('/programs/settings/prototypes/{pk}', response=ProgramPrototypeSchema)
def update_program_prototype(request, pk: int, data: ProgramPrototypeUpdateRequest):
    _require_settings_permission(request, 'settings_program_prototypes_edit')
    try:
        obj = _settings_qs(ProgramPrototype, request).get(id=pk)
    except ProgramPrototype.DoesNotExist:
        raise HttpError(404, 'Not found')
    updates = data.dict(exclude_unset=True)
    if updates.get('name'):
        _check_unique_name(ProgramPrototype, request, updates['name'], exclude_id=pk)
    _validate_prototype_templates(request, updates)
    for field, value in updates.items():
        if value is None and field not in ('prompting_template_id', 'workflow_template_id'):
            continue
        setattr(obj, field, value)
    obj.save()
    return obj


@router.delete('/programs/settings/prototypes/{pk}', response={204: None})
def delete_program_prototype(request, pk: int):
    _require_settings_permission(request, 'settings_program_prototypes_delete')
    try:
        _settings_qs(ProgramPrototype, request).get(id=pk).delete()
    except ProgramPrototype.DoesNotExist:
        raise HttpError(404, 'Not found')
    return 204, None


# ---------------------------------------------------------------------------
# AI program draft
# ---------------------------------------------------------------------------

@router.post('/programs/settings/ai-draft', response=ProgramDraftSchema)
def draft_program_with_ai(request, data: ProgramDraftRequest):
    """Draft a program from a short description. Nothing is saved: the form fills in and
    the person reviews it. The model only sees the description and this organization's
    treatment-area and tag names."""
    from apps.accounts.permissions import resolve_permission_organization, user_has_permission
    organization = resolve_permission_organization(request)
    if not any(user_has_permission(request.user, organization, p) for p in ('client_programs_create', 'org_programs_create')):
        raise HttpError(403, 'Insufficient permissions')
    areas = list(_settings_qs(TreatmentArea, request).filter(is_active=True).values_list('name', flat=True))
    tags = list(_settings_qs(ProgramTag, request).filter(is_active=True).values_list('name', flat=True))
    try:
        ai_client.ensure_enabled_for_user(request.user)
        return generate_program_draft(data.description, areas, tags)
    except AIError as exc:
        raise HttpError(exc.status, str(exc)) from exc


# ---------------------------------------------------------------------------
# Target Statuses
# ---------------------------------------------------------------------------

@router.get('/programs/settings/statuses', response=list[TargetStatusSchema])
def list_target_statuses(request, include_inactive: bool = False):
    qs = _settings_qs(TargetStatus, request, include_org_defaults=True)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)

@router.post('/programs/settings/statuses', response={201: TargetStatusSchema})
def create_target_status(request, data: TargetStatusRequest):
    if not request.user.is_superuser:
        raise HttpError(403, 'Only a superuser can add a status')
    if _settings_qs(TargetStatus, request, include_org_defaults=True).filter(key=data.key).exists():
        raise HttpError(409, f'A status with key "{data.key}" already exists')
    payload = data.dict()
    if payload['is_default'] and not payload['is_active']:
        raise HttpError(400, 'An inactive status cannot be the default')
    if payload['is_default']:
        _settings_qs(TargetStatus, request, include_org_defaults=True).filter(is_default=True).update(is_default=False)
    return 201, TargetStatus.objects.create(created_by=request.user, **payload)


@router.patch('/programs/settings/statuses/{pk}', response=TargetStatusSchema)
def update_target_status(request, pk: int, data: TargetStatusUpdateRequest):
    _require_settings_permission(request, 'settings_statuses_edit')
    try:
        obj = _settings_qs(TargetStatus, request, include_org_defaults=True).get(id=pk)
    except TargetStatus.DoesNotExist:
        raise HttpError(404, 'Not found')
    update = data.dict(exclude_none=True)
    is_default = update.get('is_default', obj.is_default)
    is_active = update.get('is_active', obj.is_active)
    if is_default and not is_active:
        raise HttpError(400, 'An inactive status cannot be the default')
    if update.get('is_default'):
        _settings_qs(TargetStatus, request, include_org_defaults=True).filter(is_default=True).exclude(id=pk).update(is_default=False)
    for k, v in update.items():
        setattr(obj, k, v)
    obj.save()
    return obj


@router.delete('/programs/settings/statuses/{pk}', response={204: None})
def delete_target_status(request, pk: int):
    _require_settings_permission(request, 'settings_statuses_delete')
    try:
        obj = _settings_qs(TargetStatus, request, include_org_defaults=True).get(id=pk)
    except TargetStatus.DoesNotExist:
        raise HttpError(404, 'Not found')
    if obj.created_by_id is None and not request.user.is_superuser:
        raise HttpError(403, 'Only a superuser can delete a built-in default status')
    obj.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Program Data Fields
# ---------------------------------------------------------------------------

@router.get('/programs/settings/data-fields', response=list[ProgramDataFieldSchema])
def list_data_fields(request, include_inactive: bool = False):
    qs = _settings_qs(ProgramDataField, request)
    if not include_inactive:
        qs = qs.filter(is_active=True)
    return list(qs)


@router.post('/programs/settings/data-fields', response={201: ProgramDataFieldSchema})
def create_data_field(request, data: ProgramDataFieldRequest):
    _require_settings_permission(request, 'settings_data_fields_create')
    _check_unique_name(ProgramDataField, request, data.name)
    return 201, ProgramDataField.objects.create(created_by=request.user, **data.dict())


@router.patch('/programs/settings/data-fields/{pk}', response=ProgramDataFieldSchema)
def update_data_field(request, pk: int, data: ProgramDataFieldRequest):
    _require_settings_permission(request, 'settings_data_fields_edit')
    try:
        obj = _settings_qs(ProgramDataField, request).get(id=pk)
    except ProgramDataField.DoesNotExist:
        raise HttpError(404, 'Not found')
    _check_unique_name(ProgramDataField, request, data.name, exclude_id=pk)
    for k, v in data.dict(exclude_none=True).items():
        setattr(obj, k, v)
    obj.save()
    return obj


@router.delete('/programs/settings/data-fields/{pk}', response={204: None})
def delete_data_field(request, pk: int):
    _require_settings_permission(request, 'settings_data_fields_delete')
    try:
        _settings_qs(ProgramDataField, request).get(id=pk).delete()
    except ProgramDataField.DoesNotExist:
        raise HttpError(404, 'Not found')
    return 204, None

# Platform settings use the same authenticated API surface as central programs.
from apps.central_library.settings_api import router as central_settings_router
router.add_router('', central_settings_router)
