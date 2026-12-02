import hashlib
import json
import logging
import zlib
from datetime import date, datetime, timedelta
from typing import Any

import redis
from ninja import Router
from ninja.errors import HttpError
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q, Count
from django.db import transaction
from django.utils import timezone

from apps.accounts.auth import partner_auth
from apps.accounts.permissions import require_any_permission, require_permission
from apps.integrations.tpms_auth_client import (
    TpmsAuthError,
    clear_tpms_access_token,
    get_tpms_access_token,
    list_providers,
)

logger = logging.getLogger(__name__)

_PATIENT_LIST_CACHE_TTL_SECONDS = 60
_redis_client: 'redis.Redis | None' = None


def _redis() -> 'redis.Redis':
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(settings.REDIS_URL)
    return _redis_client


def _cached_list_patients(access_token: str, external_admin_id: int) -> list[dict[str, Any]]:
    cache_key = f'tpms:patient-list:{external_admin_id}'
    try:
        cached = _redis().get(cache_key)
        if cached is not None:
            return json.loads(cached)
    except redis.RedisError:
        logger.warning('Redis unavailable for TPMS patient-list cache; falling back to live fetch', exc_info=True)

    patients = list_providers(access_token)

    try:
        _redis().set(cache_key, json.dumps(patients), ex=_PATIENT_LIST_CACHE_TTL_SECONDS)
    except redis.RedisError:
        logger.warning('Redis unavailable for TPMS patient-list cache; skipping cache write', exc_info=True)

    return patients
from apps.sessions.schemas import AppointmentSchema
from .models import Client, ClientFavorite, ClientDirectoryView, ClientStaffAssignment, TreatmentPlan, TreatmentPlanSignature
from .schemas import (
    SignTreatmentPlanRequest,
    ClientFilterOptionSchema,
    ClientListSchema,
    ClientSchema,
    ClientCreateRequest,
    ClientUpdateRequest,
    BulkUpdateClientsRequest,
    BulkUpdateClientsResult,
    StaffAssignmentSchema,
    AddStaffAssignmentRequest,
    TreatmentPlanSchema,
    TreatmentPlanListSchema,
    TreatmentPlanGenerateRequest,
    TreatmentPlanUpdateRequest,
    TelehealthConnectRequest,
    TelehealthConnectionDetailsSchema,
    TelehealthAdmitRequest,
    ClientDirectoryViewSchema,
    ClientDirectoryViewRequest,
    ClientDirectoryViewUpdateRequest,
)
from apps.integrations.telehealth_client import TelehealthError, get_connection_details, admit_participant

router = Router(auth=partner_auth)


def _serialize_treatment_plan(plan: TreatmentPlan) -> dict[str, Any]:
    signatures = list(plan.signatures.all())
    return {
        'id': plan.id,
        'client_id': plan.client_id,
        'title': plan.title,
        'plan_date': plan.plan_date,
        'date_from': plan.date_from,
        'date_to': plan.date_to,
        'status': plan.status,
        'sections': plan.sections,
        'source_snapshot': plan.source_snapshot,
        'finalized_at': plan.finalized_at,
        'finalized_by_id': plan.finalized_by_id,
        'is_signed': bool(signatures),
        'signatures': [
            {
                'id': sig.id,
                'signer_id': sig.signer_id,
                'signer_name': sig.signer_name,
                'signer_role': sig.signer_role,
                'signature_data': sig.signature_data,
                'signed_at': sig.signed_at,
            }
            for sig in signatures
        ],
        'created_at': plan.created_at,
        'updated_at': plan.updated_at,
    }


def _get_treatment_plan_or_404(request, client_id: int, plan_id: int) -> TreatmentPlan:
    _get_client_or_404(request, client_id)
    try:
        return TreatmentPlan.objects.get(id=plan_id, client_id=client_id)
    except TreatmentPlan.DoesNotExist:
        raise HttpError(404, 'Treatment plan not found')


def _target_status_label(status: str) -> str:
    return (status or '').replace('_', ' ').title() or 'Not Set'


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def _build_treatment_plan_sections(client: Client, report: dict[str, Any]) -> dict[str, Any]:
    active_programs = [p for p in report.get('programs', []) if p.get('status') == 'active']
    all_targets = [t for p in report.get('programs', []) for t in p.get('targets', [])]
    mastered = [t for t in all_targets if t.get('status') == 'mastered']
    active_targets = [
        t for t in all_targets
        if t.get('status') not in {'mastered', 'closed', 'discontinued'}
    ]
    improving = [t for t in all_targets if t.get('trend') == 'improving']
    declining = [t for t in all_targets if t.get('trend') == 'declining']
    behavior_programs = [
        p for p in report.get('programs', [])
        if p.get('category') == 'behavior_reduction'
    ]

    current_goals = []
    for program in active_programs:
        targets = [
            {
                'target_name': target.get('target_name', ''),
                'status': _target_status_label(target.get('status', '')),
                'avg_pct_correct': target.get('avg_pct_correct'),
                'total_sessions': target.get('total_sessions', 0),
                'trend': target.get('trend', 'insufficient_data'),
            }
            for target in program.get('targets', [])
            if target.get('status') not in {'mastered', 'closed', 'discontinued'}
        ]
        if targets:
            current_goals.append({
                'program_name': program.get('program_name', ''),
                'treatment_area': program.get('treatment_area', ''),
                'targets': targets,
            })

    return {
        'client_information': {
            'client_name': client.full_name,
            'date_of_birth': client.date_of_birth.isoformat() if client.date_of_birth else '',
            'status': client.status,
            'intake_date': client.intake_date.isoformat() if client.intake_date else '',
        },
        'progress_summary': {
            'summary': (
                f"During this review period, {client.full_name} participated in "
                f"{report.get('total_sessions', 0)} recorded sessions across "
                f"{report.get('active_programs', 0)} active programs. "
                f"{len(mastered)} of {report.get('total_targets', 0)} targets are currently mastered."
            ),
            'total_sessions': report.get('total_sessions', 0),
            'active_programs': report.get('active_programs', 0),
            'mastered_targets': len(mastered),
            'total_targets': report.get('total_targets', 0),
            'improving_target_count': len(improving),
            'declining_target_count': len(declining),
        },
        'current_goals': current_goals,
        'behavior_reduction': {
            'summary': (
                'Behavior reduction programs are included below for review.'
                if behavior_programs else
                'No active behavior reduction programs were found in the selected period.'
            ),
            'programs': [
                {
                    'program_name': program.get('program_name', ''),
                    'targets': [
                        {
                            'target_name': target.get('target_name', ''),
                            'status': _target_status_label(target.get('status', '')),
                            'trend': target.get('trend', 'insufficient_data'),
                            'avg_pct_correct': target.get('avg_pct_correct'),
                        }
                        for target in program.get('targets', [])
                    ],
                }
                for program in behavior_programs
            ],
        },
        'recommendations': {
            'items': [
                'Continue active treatment programs and review targets with insufficient data.',
                'Prioritize targets showing declining trends for clinical review.',
                'Consider advancing or closing mastered targets after supervisor review.',
            ],
            'targets_needing_review': [
                {
                    'target_name': target.get('target_name', ''),
                    'status': _target_status_label(target.get('status', '')),
                    'trend': target.get('trend', 'insufficient_data'),
                }
                for target in declining[:10]
            ],
        },
        'caregiver_training': {
            'summary': 'Review generalization opportunities and caregiver implementation priorities for current goals.',
            'focus_areas': [program.get('program_name', '') for program in active_programs[:5]],
        },
        'discharge_criteria': {
            'summary': 'Discharge or transition criteria should be reviewed by the supervising clinician based on mastery, generalization, and family priorities.',
            'remaining_active_target_count': len(active_targets),
        },
    }


_CLIENT_READ_CONTEXTS = (
    'clients_view', 'clients_create', 'clients_edit', 'clients_delete',
    'client_overview', 'client_sessions', 'client_notes', 'client_documents',
    'client_programs', 'client_progress', 'client_history', 'client_report',
    'client_treatment_plan', 'client_bip', 'client_programs_create',
    'client_programs_edit', 'client_programs_delete',
    'client_documents_manage', 'client_documents_archive', 'sessions_view',
    'session_start', 'sessions_create', 'sessions_manual_entry', 'session_approve',
    'sessions_edit_data', 'appointments_create', 'appointments_edit',
    'notes_view', 'notes_create', 'notes_edit', 'review_queue_view', 'reports_add_edit',
)


def _require_client_read(request):
    require_any_permission(request, _CLIENT_READ_CONTEXTS)


def _get_accessible_clients(request):
    """
    Return the client queryset visible to the requesting user.

    - Admins/supervisors: all clients in their TPMS practice scope.
    - Staff (native or TPMS-linked): only clients assigned to them via
      ClientStaffAssignment. TPMS-linked staff are still further
      narrowed to their practice via external_admin_id first.
    """
    qs = Client.objects.all()

    # NULL is a scope too: users not bound to a TPMS facility must see only
    # native clients, never every facility's imported clients in the org.
    qs = qs.filter(external_admin_id=request.user.external_admin_id)

    if request.user.role in ('admin', 'supervisor'):
        return qs

    # Staff (both native and TPMS-linked): scope to assigned clients only.
    assigned_client_ids = ClientStaffAssignment.objects.filter(
        user=request.user, is_active=True,
    ).values_list('client_id', flat=True)
    return qs.filter(id__in=assigned_client_ids)


def _get_client_or_404(request, client_id: int) -> Client:
    _require_client_read(request)
    qs = _get_accessible_clients(request)
    try:
        return qs.get(id=client_id)
    except Client.DoesNotExist:
        raise HttpError(404, 'Client not found')


# ---------------------------------------------------------------------------
# Client CRUD
# ---------------------------------------------------------------------------

def _list_native_clients(request, include_inactive: bool, search: str | None) -> list[Client]:
    """Native (non-TPMS) equivalent of list_clients — reads the local Client
    table directly instead of live TPMS data, reusing the same staff-scoping
    logic as _get_accessible_clients."""
    qs = _get_accessible_clients(request)
    if not include_inactive:
        qs = qs.filter(status=Client.Status.ACTIVE)
    if search:
        qs = qs.filter(
            Q(first_name__icontains=search)
            | Q(middle_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(preferred_name__icontains=search)
        )
    return list(qs.order_by('last_name', 'first_name'))


def _map_patient_fields(patient: dict[str, Any], *, fallback_admin_id: int | None) -> dict[str, Any] | None:
    """
    Maps GET /api/v1/ios/appointment/filter/providers rows — {"id", "name"}
    only — onto Client fields. "name" is split on the first space into
    first_name/last_name; with no space, the whole name goes to last_name.
    No DOB/preferred-name/active-status data is available from this
    endpoint, so those default (active, blank preferred name, no DOB).
    """
    ext_id = patient.get('id')
    if ext_id is None:
        return None

    name = str(patient.get('name') or '').strip()
    if ' ' in name:
        first, last = name.split(' ', 1)
        first, last = first.strip(), last.strip()
    else:
        first, last = '', name

    return {
        'external_id': str(ext_id),
        'first_name': first or 'Unknown',
        'last_name': last or 'Unknown',
        'preferred_name': '',
        'date_of_birth': None,
        'status': Client.Status.ACTIVE,
        'external_admin_id': fallback_admin_id,
        'is_active': True,
    }


def _upsert_clients_from_patients(
    patients: list[dict[str, Any]],
    *,
    fallback_admin_id: int | None,
    include_inactive: bool,
    search: str | None,
) -> list[Client]:
    mapped: list[dict[str, Any]] = []
    for patient in patients:
        fields = _map_patient_fields(patient, fallback_admin_id=fallback_admin_id)
        if fields is None:
            continue
        if not include_inactive and not fields['is_active']:
            continue
        if search:
            needle = search.lower()
            hay = f"{fields['first_name']} {fields['last_name']} {fields['preferred_name']}".lower()
            if needle not in hay:
                continue
        mapped.append(fields)

    mapped.sort(key=lambda row: (row['last_name'].lower(), row['first_name'].lower()))
    if not mapped:
        return []

    ext_ids = [row['external_id'] for row in mapped]
    existing = {
        (c.external_admin_id, c.external_id): c
        for c in Client.objects.filter(
            external_id__in=ext_ids,
            external_admin_id=fallback_admin_id,
        )
    }

    update_attrs = (
        'first_name', 'middle_name', 'last_name', 'preferred_name', 'gender',
        'email', 'email_type', 'phone_number', 'date_of_birth', 'status', 'external_admin_id',
    )
    to_create: list[Client] = []
    to_update: list[Client] = []

    from shared.tenancy import current_org_id_or_none

    org_id = current_org_id_or_none()

    for fields in mapped:
        fields = {k: v for k, v in fields.items() if k != 'is_active'}
        ext_id = fields['external_id']
        client_key = (fields['external_admin_id'], ext_id)
        dcm_client = existing.get(client_key)
        if dcm_client is None:
            client = Client(**fields)
            if org_id is not None:
                client.organization_id = org_id
            to_create.append(client)
            existing[client_key] = client
        else:
            changed = False
            for attr in update_attrs:
                value = fields.get(attr)
                if value is not None and getattr(dcm_client, attr) != value:
                    setattr(dcm_client, attr, value)
                    changed = True
            if changed:
                to_update.append(dcm_client)

    with transaction.atomic():
        if to_create:
            Client.objects.bulk_create(to_create, batch_size=200)
        if to_update:
            Client.objects.bulk_update(to_update, list(update_attrs), batch_size=200)
        from .status_history import record_client_statuses
        record_client_statuses([client.pk for client in to_create + to_update])

    # Prefer DB rows (with PKs) for the response when available.
    persisted = {
        (c.external_admin_id, c.external_id): c
        for c in Client.objects.filter(
            external_id__in=ext_ids,
            external_admin_id=fallback_admin_id,
        )
    }
    result = [
        persisted[(fallback_admin_id, ext_id)]
        for ext_id in ext_ids
        if (fallback_admin_id, ext_id) in persisted
    ]
    result.sort(key=lambda c: (c.last_name.lower(), c.first_name.lower()))
    return result


def _sync_clients_from_tpms(
    request,
    *,
    include_inactive: bool,
    search: str | None,
) -> list[Client]:
    """Fetch TPMS providers for this session and upsert into DCM Client rows.

    /api/v1/ios/appointment/filter/providers has no server-side search
    param, so `search` is always applied client-side in
    _upsert_clients_from_patients below."""
    token = get_tpms_access_token(request.user.id)
    if not token:
        raise HttpError(401, 'TherapyPMS session expired. Please log in again.')

    try:
        patients = _cached_list_patients(token, request.user.external_admin_id)
    except TpmsAuthError as exc:
        if exc.status_code in {401, 403}:
            clear_tpms_access_token(request.user.id)
            raise HttpError(401, 'TherapyPMS session expired. Please log in again.') from exc
        raise HttpError(502, str(exc) or 'Failed to load patients from TherapyPMS') from exc

    return _upsert_clients_from_patients(
        patients,
        fallback_admin_id=request.user.external_admin_id,
        include_inactive=include_inactive,
        search=search,
    )



# ---------------------------------------------------------------------------
# Client directory views — declared before /{client_id} routes so Django
# Ninja doesn't swallow /directory-views as a client_id path param.
# ---------------------------------------------------------------------------

def _visible_views_qs(request):
    """Return views visible to the requesting user."""
    user = request.user
    org_id = getattr(user, 'organization_id', None)
    from django.db.models import Q
    qs = ClientDirectoryView.objects.filter(organization_id=org_id)
    return qs.filter(
        Q(created_by=user)
        | Q(visibility='all')
        | Q(visibility='role', visibility_role=user.role)
    )


@router.get('/directory-views', response=list[ClientDirectoryViewSchema])
def list_directory_views(request):
    return list(_visible_views_qs(request).order_by('-id'))


@router.post('/directory-views', response={201: ClientDirectoryViewSchema})
def create_directory_view(request, data: ClientDirectoryViewRequest):
    from shared.tenancy import current_org_id_or_none
    org_id = current_org_id_or_none()
    view = ClientDirectoryView.objects.create(
        created_by=request.user,
        organization_id=org_id,
        **data.dict(),
    )
    return 201, view


@router.patch('/directory-views/{view_id}', response=ClientDirectoryViewSchema)
def update_directory_view(request, view_id: int, data: ClientDirectoryViewUpdateRequest):
    try:
        view = ClientDirectoryView.objects.get(id=view_id, created_by=request.user)
    except ClientDirectoryView.DoesNotExist:
        raise HttpError(404, 'View not found')
    for field, value in data.dict(exclude_none=True).items():
        setattr(view, field, value)
    view.save()
    return view


@router.delete('/directory-views/{view_id}', response={204: None})
def delete_directory_view(request, view_id: int):
    try:
        view = ClientDirectoryView.objects.get(id=view_id, created_by=request.user)
    except ClientDirectoryView.DoesNotExist:
        raise HttpError(404, 'View not found')
    view.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Client CRUD
# ---------------------------------------------------------------------------

@router.get('/filter-options', response=list[ClientFilterOptionSchema])
def list_client_filter_options(request, search: str | None = None):
    """Dedicated, DB-only endpoint for filter dropdowns (e.g. the sidebar's
    central client switcher) — deliberately separate from list_clients
    below, which has a sync=True mode that calls TherapyPMS live and (per
    its own docstring) actually fetches *providers*, not patients. This
    endpoint never touches TPMS and always reflects exactly what
    Integrations -> Pull Clients synced, with no sync param to misuse.

    Favorited clients (ClientFavorite, per-user) sort first, each group
    alphabetical — mirrors the client switcher's "favorites float to the
    top" behavior.
    """
    qs = _get_accessible_clients(request).filter(status=Client.Status.ACTIVE)
    if search:
        qs = qs.filter(
            Q(first_name__icontains=search)
            | Q(middle_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(preferred_name__icontains=search)
        )
    favorite_ids = set(
        ClientFavorite.objects.filter(user=request.user, client__in=qs).values_list('client_id', flat=True)
    )
    clients = list(qs.order_by('last_name', 'first_name'))
    clients.sort(key=lambda c: c.id not in favorite_ids)
    return [
        {
            'id': c.id,
            'external_id': c.external_id,
            'full_name': c.full_name,
            'is_favorite': c.id in favorite_ids,
        }
        for c in clients
    ]


@router.post('/{client_id}/favorite', response=ClientFilterOptionSchema)
def toggle_client_favorite(request, client_id: int):
    """Toggle the calling user's own favorite on a client — per-user, not
    shared with teammates. Returns the client's new favorite state."""
    client = _get_client_or_404(request, client_id)
    favorite, created = ClientFavorite.objects.get_or_create(user=request.user, client=client)
    if not created:
        favorite.delete()
    return {
        'id': client.id,
        'external_id': client.external_id,
        'full_name': client.full_name,
        'is_favorite': created,
    }


@router.get('', response=list[ClientListSchema])
def list_clients(
    request,
    include_inactive: bool = False,
    search: str | None = None,
    sync: bool = False,
):
    """
    DB-only by default: returns DCM's own Client rows (populated by
    Integrations → Pull Clients, or created natively) — same list every
    caller (web, mobile) sees, deterministic, no live TherapyPMS dependency.

    sync=True opts into a live TherapyPMS round trip instead, which — despite
    the name — actually fetches *providers*, not patients, via GET
    /api/v1/ios/appointment/filter/providers with the TPMS Bearer token
    captured at login, then upserts them into this same Client table
    (Client.external_id ends up holding a TPMS *provider* id in that case,
    not a patient id — every other endpoint in this app, including
    list_client_sessions below, expects a patient id there). Defaulting this to True
    used to mean every plain "list my clients" call — from the web sidebar's
    client switcher, the dashboard's recent-clients cards, and the mobile
    app, none of which ever pass sync explicitly — silently overwrote real
    pulled-client data with provider rows on every page load. Nothing in
    this codebase opts into sync=True; it's kept only in case an external
    caller (e.g. a partner API key) relies on it.

    Falls back to this same DB-only path when there's no cached TPMS Bearer
    token for this session even with sync=True — staff/provider logins no
    longer go through TherapyPMS at all (see accounts.api.login), so that
    cache is never populated for them; same graceful-degradation pattern
    already used by account_profile and the notifications provider list,
    rather than hard-failing with 401.
    """
    _require_client_read(request)
    if request.user.external_admin_id is None or not sync or not get_tpms_access_token(request.user.id):
        return _list_native_clients(request, include_inactive, search)

    return _sync_clients_from_tpms(
        request,
        include_inactive=include_inactive,
        search=search,
    )


@router.post('', response={201: ClientSchema})
def create_client(request, data: ClientCreateRequest):
    require_permission(request, 'clients_create')
    client = Client.objects.create(
        created_by=request.user,
        external_admin_id=request.user.external_admin_id,
        **data.dict(),
    )
    return 201, client


@router.get('/{client_id}', response=ClientSchema)
def get_client(request, client_id: int):
    return _get_client_or_404(request, client_id)


@router.patch('/{client_id}', response=ClientSchema)
def update_client(request, client_id: int, data: ClientUpdateRequest):
    require_permission(request, 'clients_edit')
    client = _get_client_or_404(request, client_id)
    for field, value in data.dict(exclude_none=True).items():
        setattr(client, field, value)
    if client.discharge_date and client.intake_date and client.discharge_date < client.intake_date:
        raise HttpError(400, 'discharge_date cannot be before intake_date')
    client.save()
    return client


@router.post('/bulk-update', response=BulkUpdateClientsResult)
def bulk_update_clients(request, data: BulkUpdateClientsRequest):
    require_permission(request, 'clients_edit')
    updates = data.dict(exclude={'client_ids'}, exclude_none=True)
    if not updates:
        raise HttpError(400, 'No fields to update were provided')

    accessible_ids = set(
        _get_accessible_clients(request).filter(id__in=data.client_ids).values_list('id', flat=True),
    )
    failed_ids = [client_id for client_id in data.client_ids if client_id not in accessible_ids]
    if accessible_ids:
        Client.objects.filter(id__in=accessible_ids).update(**updates, updated_at=timezone.now())
        if 'status' in updates:
            from .status_history import record_client_statuses
            record_client_statuses(accessible_ids)
    return BulkUpdateClientsResult(updated_ids=sorted(accessible_ids), failed_ids=failed_ids)


@router.delete('/{client_id}', response={204: None})
def delete_client(request, client_id: int):
    require_permission(request, 'clients_edit')
    client = _get_client_or_404(request, client_id)
    client.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Treatment plans
# ---------------------------------------------------------------------------

@router.get('/{client_id}/treatment-plans', response=list[TreatmentPlanListSchema])
def list_treatment_plans(request, client_id: int):
    require_permission(request, 'client_treatment_plan')
    _get_client_or_404(request, client_id)
    return list(TreatmentPlan.objects.filter(client_id=client_id))


@router.post('/{client_id}/treatment-plans/generate', response={201: TreatmentPlanSchema})
def generate_treatment_plan(request, client_id: int, data: TreatmentPlanGenerateRequest):
    require_permission(request, 'client_treatment_plan')
    client = _get_client_or_404(request, client_id)
    today = timezone.localdate()
    date_to = data.date_to or today
    date_from = data.date_from or (date_to - timedelta(days=180))
    if date_from > date_to:
        raise HttpError(400, 'date_from cannot be after date_to')

    from apps.analytics.services import get_client_progress_report

    report = get_client_progress_report(client.id, date_from, date_to)
    title = (data.title or f'{client.full_name} Treatment Plan').strip()
    if not title:
        raise HttpError(400, 'Treatment plan title is required')

    plan = TreatmentPlan.objects.create(
        client=client,
        title=title,
        plan_date=today,
        date_from=date_from,
        date_to=date_to,
        sections=_build_treatment_plan_sections(client, report),
        source_snapshot=_json_safe(report),
        created_by=request.user,
    )
    return 201, _serialize_treatment_plan(plan)


@router.get('/{client_id}/treatment-plans/{plan_id}', response=TreatmentPlanSchema)
def get_treatment_plan(request, client_id: int, plan_id: int):
    require_permission(request, 'client_treatment_plan')
    return _serialize_treatment_plan(_get_treatment_plan_or_404(request, client_id, plan_id))


@router.patch('/{client_id}/treatment-plans/{plan_id}', response=TreatmentPlanSchema)
def update_treatment_plan(request, client_id: int, plan_id: int, data: TreatmentPlanUpdateRequest):
    require_permission(request, 'client_treatment_plan')
    plan = _get_treatment_plan_or_404(request, client_id, plan_id)
    payload = data.dict(exclude_unset=True)
    if plan.is_signed:
        only_archiving = set(payload) <= {'status'} and payload.get('status') == TreatmentPlan.Status.ARCHIVED
        if not only_archiving:
            raise HttpError(409, 'This plan has been signed and can no longer be changed. Archive it and create a new plan instead.')
    status = payload.pop('status', None)
    for field, value in payload.items():
        if field == 'title' and value is not None:
            value = value.strip()
            if not value:
                raise HttpError(400, 'Treatment plan title is required')
        setattr(plan, field, value)
    if status is not None:
        if status not in TreatmentPlan.Status.values:
            raise HttpError(400, 'Invalid treatment plan status')
        plan.status = status
        if status == TreatmentPlan.Status.FINALIZED and not plan.finalized_at:
            plan.finalized_at = timezone.now()
            plan.finalized_by = request.user
        elif status == TreatmentPlan.Status.DRAFT:
            plan.finalized_at = None
            plan.finalized_by = None
    if plan.date_from and plan.date_to and plan.date_from > plan.date_to:
        raise HttpError(400, 'date_from cannot be after date_to')
    plan.save()
    return _serialize_treatment_plan(plan)


def _treatment_plan_content_hash(plan: TreatmentPlan) -> str:
    content = {
        'title': plan.title,
        'plan_date': plan.plan_date.isoformat() if plan.plan_date else None,
        'date_from': plan.date_from.isoformat() if plan.date_from else None,
        'date_to': plan.date_to.isoformat() if plan.date_to else None,
        'sections': plan.sections,
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True, cls=DjangoJSONEncoder).encode()).hexdigest()


@router.post('/{client_id}/treatment-plans/{plan_id}/sign', response={201: TreatmentPlanSchema})
def sign_treatment_plan(request, client_id: int, plan_id: int, data: SignTreatmentPlanRequest):
    """Clinician sign-off. The plan must be finalized; once signed it is locked."""
    require_permission(request, 'client_treatment_plan')
    if request.user.role not in ('admin', 'supervisor'):
        raise HttpError(403, 'Only a supervisor or administrator can sign a treatment plan')
    plan = _get_treatment_plan_or_404(request, client_id, plan_id)
    if plan.status != TreatmentPlan.Status.FINALIZED:
        raise HttpError(409, 'Finalize the treatment plan before signing it')
    if not data.attested:
        raise HttpError(400, 'Confirm that you have reviewed the plan before signing')
    typed_name = data.signature_data.strip()
    if not typed_name:
        raise HttpError(400, 'Type your full name to sign')
    if plan.signatures.filter(signer_id=request.user.id).exists():
        raise HttpError(409, 'You have already signed this plan')

    raw_ip = request.META.get('REMOTE_ADDR', '') if hasattr(request, 'META') else ''
    TreatmentPlanSignature.objects.create(
        plan=plan,
        signer_id=request.user.id,
        signer_name=request.user.full_name,
        signer_role=request.user.role,
        signature_data=typed_name[:200],
        content_hash=_treatment_plan_content_hash(plan),
        ip_address_hash=hashlib.sha256(raw_ip.encode()).hexdigest() if raw_ip else '',
    )
    return 201, _serialize_treatment_plan(plan)


@router.delete('/{client_id}/treatment-plans/{plan_id}', response={204: None})
def delete_treatment_plan(request, client_id: int, plan_id: int):
    require_permission(request, 'client_treatment_plan')
    plan = _get_treatment_plan_or_404(request, client_id, plan_id)
    if plan.is_signed:
        raise HttpError(409, 'A signed plan cannot be deleted. Archive it instead.')
    plan.delete()
    return 204, None


# ---------------------------------------------------------------------------
# Staff assignments
# ---------------------------------------------------------------------------

@router.get('/{client_id}/staff', response=list[StaffAssignmentSchema])
def list_staff(request, client_id: int):
    require_permission(request, 'clients_edit')
    _get_client_or_404(request, client_id)
    return list(ClientStaffAssignment.objects.filter(client_id=client_id, is_active=True))


@router.post('/{client_id}/staff', response={201: StaffAssignmentSchema})
def add_staff(request, client_id: int, data: AddStaffAssignmentRequest):
    require_permission(request, 'clients_edit')
    _get_client_or_404(request, client_id)
    assignment, created = ClientStaffAssignment.objects.get_or_create(
        client_id=client_id,
        user_id=data.user_id,
        defaults={'is_primary': data.is_primary},
    )
    if not created:
        assignment.is_active = True
        assignment.is_primary = data.is_primary
        assignment.save(update_fields=['is_active', 'is_primary'])
    return 201, assignment


@router.delete('/{client_id}/staff/{assignment_id}', response={204: None})
def remove_staff(request, client_id: int, assignment_id: int):
    require_permission(request, 'clients_edit')
    _get_client_or_404(request, client_id)
    try:
        assignment = ClientStaffAssignment.objects.get(id=assignment_id, client_id=client_id)
    except ClientStaffAssignment.DoesNotExist:
        raise HttpError(404, 'Assignment not found')
    assignment.is_active = False
    assignment.save(update_fields=['is_active'])
    return 204, None


# ---------------------------------------------------------------------------
# Client sessions — live from TPMS, same pattern as patient list
# ---------------------------------------------------------------------------

_TPMS_EXCLUDED_STATUSES = {'deleted', 'void', 'voided'}

def _tpms_status(raw: str | None) -> str:
    s = (raw or '').lower()
    if s in ('rendered', 'completed', 'kept'):
        return 'completed'
    if s in ('cancelled', 'canceled'):
        return 'cancelled'
    if s in ('no show', 'no-show', 'noshow'):
        return 'no_show'
    return 'scheduled'


def _dig_appointment(data: dict[str, Any], *keys: str) -> Any:
    def norm(value: str) -> str:
        return ''.join(ch for ch in value.lower() if ch.isalnum())

    for key in keys:
        if key in data and data[key] not in (None, ''):
            return data[key]
        normalized = norm(key)
        for existing, value in data.items():
            if norm(existing) == normalized and value not in (None, ''):
                return value
    for nested_key in ('appointment', 'recurring_appointment', 'session'):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            value = _dig_appointment(nested, *keys)
            if value not in (None, ''):
                return value
    return None


def _notes_text(value: Any) -> str:
    """/ios/calendar's "comment" field uses the literal string "none" as its
    empty placeholder rather than null/blank — treat that as no notes."""
    text = str(value or '').strip()
    return '' if text.lower() == 'none' else text


def _parse_appointment_datetime(value: Any) -> datetime | None:
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        pass
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d', '%m/%d/%Y %H:%M:%S', '%m/%d/%Y'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_appointment_date_only(value: Any) -> date | None:
    parsed = _parse_appointment_datetime(value)
    if parsed is not None:
        return parsed.date()
    return None


def _parse_clock_time(value: str) -> tuple[int, int] | None:
    """Parse a clock string like '10:00 am' into (hour, minute)."""
    text = str(value or '').strip().lower()
    if not text:
        return None
    for fmt in ('%I:%M %p', '%I %p', '%H:%M', '%I:%M%p'):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.hour, parsed.minute
        except ValueError:
            continue
    return None


def _parse_hours_range(value: Any) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """Parse '10:00 am to 12:30 pm' into ((10,0), (12,30))."""
    text = str(value or '').strip()
    if not text:
        return None, None
    lowered = text.lower()
    sep = ' to ' if ' to ' in lowered else ('-' if '-' in text else None)
    if sep is None:
        return _parse_clock_time(text), None
    left, _, right = text.partition(' to ') if sep == ' to ' else text.partition('-')
    return _parse_clock_time(left), _parse_clock_time(right)


def _strip_html(value: Any) -> str:
    import re

    text = str(value or '')
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('&laquo;', '').replace('&raquo;', '')
    return re.sub(r'\s+', ' ', text).strip()


def _appointment_location(appt: dict[str, Any]) -> str | None:
    return str(_dig_appointment(appt, 'location', 'pos', 'place_of_service', 'address') or '') or None


def _appointment_telehealth_link(appt: dict[str, Any]) -> str | None:
    """/ios/calendar's is_telehealth/telehealth_link fields on the
    data_all row shape — a separate join link, kept out of `location` so
    the frontend can render it as a distinct "Join" affordance."""
    if not _dig_appointment(appt, 'is_telehealth'):
        return None
    link = _dig_appointment(appt, 'telehealth_link')
    return str(link).strip() or None if link else None


def _appointment_service_name(appt: dict[str, Any]) -> str:
    direct = _dig_appointment(
        appt,
        'activity_type',
        'service_type',
        'activity_name',
        'authorization_activity_name',
        'service_hour',
        'service_name',  # /ios/calendar provider-filtered row shape (data_all)
    )
    if direct:
        return _strip_html(direct)

    service_list = _dig_appointment(appt, 'service_list', 'services')
    if isinstance(service_list, list) and service_list:
        joined = ', '.join(_strip_html(item) for item in service_list if item)
        if joined:
            return joined

    cpt = _dig_appointment(appt, 'cpt_code')
    return _strip_html(cpt) if cpt else ''


def _serialize_tpms_api_appointments(
    *,
    appointments: list[dict[str, Any]],
    dcm_client_id: int,
    status: str | None,
    from_date: date | None,
    to_date: date | None,
    provider_id: int | None = None,
) -> list[dict[str, Any]]:
    from django.utils import timezone as tz
    from apps.sessions.models import Appointment as DcmAppointment

    def _aware(dt: datetime | None):
        if dt is None:
            return None
        return tz.make_aware(dt) if tz.is_naive(dt) else dt

    ext_ids = [
        str(_dig_appointment(
            appt, 'session_id', 'id', 'appointment_id', 'recurring_appointment_id',
            'recurring_session_id',
        ) or '')
        for appt in appointments
    ]
    ext_ids = [ext_id for ext_id in ext_ids if ext_id]
    dcm_by_ext: dict[str, DcmAppointment] = {}
    if ext_ids:
        for dcm in (
            DcmAppointment.objects
            .filter(external_id__in=ext_ids)
            .annotate(_program_count=Count('lesson__lesson_programs', distinct=True))
        ):
            dcm_by_ext[dcm.external_id] = dcm

    results: list[dict[str, Any]] = []
    for appt in appointments:
        if provider_id is not None:
            # Don't trust TPMS's own provider_ids filter — it's been
            # observed folding in the caller's own schedule regardless of
            # what was requested (same quirk documented on list_appointments
            # for patients_ids), so a staff member viewing a colleague's
            # sessions saw their own sessions mixed in too. Filter rows to
            # exactly the requested provider ourselves rather than trust
            # TPMS's filtering.
            row_provider_id = _dig_appointment(appt, 'provider_id', 'providerId', 'employee_id')
            try:
                if row_provider_id is not None and int(row_provider_id) != provider_id:
                    continue
            except (TypeError, ValueError):
                pass

        raw_status = str(_dig_appointment(appt, 'status', 'appointment_status') or '')
        if raw_status.lower() in _TPMS_EXCLUDED_STATUSES:
            continue

        mapped_status = _tpms_status(raw_status)
        if status and mapped_status != status:
            continue

        start = _parse_appointment_datetime(
            _dig_appointment(
                appt,
                'from_time',
                'start_time',
                'appointment_start_time',
                'schedule_from',
                'start',  # /ios/calendar provider-filtered row shape (data_all)
            )
        )
        if start is None:
            schedule_date = _parse_appointment_date_only(
                _dig_appointment(
                    appt,
                    'start_date',
                    'schedule_date',
                    'scheduled_date',
                    'appointment_date',
                    'session_date',
                    'date',
                )
            )
            if schedule_date is not None:
                from_hm, to_hm = _parse_hours_range(_dig_appointment(appt, 'hours', 'time', 'scheduled_time'))
                if from_hm is not None:
                    start = datetime(
                        schedule_date.year, schedule_date.month, schedule_date.day,
                        from_hm[0], from_hm[1],
                    )
                else:
                    start = datetime(schedule_date.year, schedule_date.month, schedule_date.day)

        if start is None:
            continue

        end = _parse_appointment_datetime(
            _dig_appointment(appt, 'to_time', 'end_time', 'appointment_end_time', 'schedule_to', 'end')
        )
        if end is None:
            _, to_hm = _parse_hours_range(_dig_appointment(appt, 'hours', 'time', 'scheduled_time'))
            if to_hm is not None:
                end = datetime(start.year, start.month, start.day, to_hm[0], to_hm[1])
        if end is None:
            end = start

        if from_date and start.date() < from_date:
            continue
        if to_date and start.date() > to_date:
            continue

        duration_raw = _dig_appointment(appt, 'time_duration', 'duration_minutes', 'duration')
        duration_mins = 0
        if duration_raw not in (None, ''):
            try:
                duration_mins = int(duration_raw)
            except (TypeError, ValueError):
                duration_mins = 0
        if not duration_mins and end > start:
            duration_mins = int((end - start).total_seconds() / 60)

        ext_id = str(
            _dig_appointment(
                appt, 'session_id', 'id', 'appointment_id', 'recurring_appointment_id',
                'recurring_session_id',
            ) or ''
        )
        if not ext_id:
            continue

        provider_id = _dig_appointment(appt, 'provider_id', 'providerId', 'employee_id')
        try:
            staff_id = int(provider_id) if provider_id is not None else None
        except (TypeError, ValueError):
            staff_id = None

        service_name = _appointment_service_name(appt)
        dcm = dcm_by_ext.get(ext_id)
        results.append({
            # Use the local DCM id only after a row exists. For live TPMS-only
            # rows, use a negative stable temporary id. Numeric TPMS ids can
            # collide with real DCM appointment PKs; when that happened, program
            # assignment saved to the wrong local appointment while the UI still
            # showed a success toast.
            'id': dcm.id if dcm else -zlib.crc32(ext_id.encode()),
            'client_id': dcm_client_id,
            'staff_id': staff_id,
            'staff_name': str(_dig_appointment(appt, 'provider_name', 'staff_name', 'employee_name') or '') or None,
            'lesson_id': dcm.lesson_id if dcm else None,
            'assigned_program_count': dcm._program_count if dcm else 0,
            'external_id': ext_id,
            'source': 'tpms',
            'start_time': _aware(start),
            'end_time': _aware(end),
            'service_type': service_name,
            'location': _appointment_location(appt),
            'telehealth_link': _appointment_telehealth_link(appt),
            'duration_minutes': duration_mins,
            'notes': _notes_text(_dig_appointment(appt, 'notes', 'note', 'comment')),
            'status': mapped_status,
            'synced_at': None,
            'created_at': _aware(
                _parse_appointment_datetime(_dig_appointment(appt, 'created_at'))
            ) or _aware(start),
        })

    results.sort(key=lambda row: row['start_time'], reverse=True)
    return results


def _list_native_client_sessions(
    request,
    client: Client,
    status: str | None,
    from_date: date | None,
    to_date: date | None,
):
    """Native (non-TPMS) equivalent of list_client_sessions — reads the local
    Appointment table directly (external_client_id holds the local Client.id by
    convention for native-mode appointments) instead of TpmsAppointment."""
    from apps.sessions.models import Appointment as DcmAppointment

    qs = DcmAppointment.objects.filter(external_client_id=client.id).annotate(
        assigned_program_count=Count('lesson__lesson_programs', distinct=True),
    )
    if request.user.role not in ('admin', 'supervisor'):
        qs = qs.filter(staff_id=request.user.id)
    if status:
        qs = qs.filter(status=status)
    if from_date:
        qs = qs.filter(start_time__date__gte=from_date)
    if to_date:
        qs = qs.filter(start_time__date__lte=to_date)
    return list(qs.order_by('-start_time'))


@router.get('/{client_id}/sessions', response=list[AppointmentSchema])
def list_client_sessions(
    request,
    client_id: int,
    status: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
):
    """
    Return appointments for a client from DCM's own synced data
    (Integrations → Pull Appointments) — no live TherapyPMS call.

    Matched against the local Appointment table via external_client_id,
    which integrations.tpms_pull.pull_appointments populates with the TPMS
    *patient* id (see pull_appointments's external_client_id: patient_id) —
    the same convention _list_native_client_sessions below already uses for
    native-mode appointments, just keyed by client.external_id (the TPMS
    patient id) instead of client.id (the local pk) for a TPMS-linked org.

    (This used to join through Appointment.staff's external_employee_id
    instead, on the assumption that Client rows held TPMS *providers* — that
    assumption no longer holds now that Client is patient data again; see
    accounts.api.login's cutover and the Pull Clients / central-filter fixes
    from the same day. Matching on external_client_id directly is also
    simpler: no dependency on Appointment.staff being resolved at all.)

    Access is scoped the same way _get_client_or_404/_get_accessible_clients
    scopes everything else in this app: any TPMS-linked staff can reach any
    client's schedule within their own practice (external_admin_id) — see
    _get_accessible_clients's "TPMS-linked staff — practice-scoped" branch.
    There is deliberately no extra "only your own assigned clients"
    restriction here on top of that: staff routinely need to view/assign
    programs on a colleague's sessions (e.g. covering another provider's
    client), and an earlier version of this endpoint added an analogous
    provider-ownership restriction, which silently emptied the list for
    exactly that legitimate case instead of raising an error — a
    program-assign call would succeed, but the very next refetch of this
    endpoint (to show it) came back empty.
    """
    from django.db.models import Count as _Count
    from apps.sessions.models import Appointment as DcmAppointment

    client = _get_client_or_404(request, client_id)

    if not client.external_id:
        return _list_native_client_sessions(request, client, status, from_date, to_date)

    try:
        tpms_patient_id = int(client.external_id)
    except (TypeError, ValueError):
        raise HttpError(400, 'Client is missing a valid TherapyPMS patient id')

    qs = DcmAppointment.objects.filter(external_client_id=tpms_patient_id).annotate(
        assigned_program_count=_Count('lesson__lesson_programs', distinct=True),
    )
    if status:
        qs = qs.filter(status=status)
    if from_date:
        qs = qs.filter(start_time__date__gte=from_date)
    if to_date:
        qs = qs.filter(start_time__date__lte=to_date)
    return list(qs.order_by('-start_time'))


@router.post('/{client_id}/sessions/telehealth-connect', response=TelehealthConnectionDetailsSchema)
def telehealth_connect(request, client_id: int, data: TelehealthConnectRequest):
    """
    Bridge a telehealth session's join link (AppointmentSchema.telehealth_link,
    from list_client_sessions above) into a LiveKit connection the frontend
    can render in-page, next to the trial-recording panel — no separate
    Zoom/browser tab. See apps.integrations.telehealth_client for the
    zoom-backend SSO handshake this wraps.

    Called by TelehealthVideoPanel. An iframe of zoom-frontend's own page
    was tried first but ruled out (its production deployment sends
    X-Frame-Options: SAMEORIGIN at the Cloudflare/hosting layer, blocking
    embedding outright), and a window.open() popup can't be reliably forced
    into a separate window vs. a tab — so this native LiveKit embed is the
    only approach that can guarantee video and the recorder are visible
    together.
    """
    _get_client_or_404(request, client_id)  # access check only — link itself carries the room

    user_type = 'admin' if request.user.role == 'admin' else 'employee'
    display_name = f'{request.user.first_name} {request.user.last_name}'.strip() or request.user.email
    admin_id = request.user.external_employee_id or request.user.external_admin_id or request.user.id

    try:
        details = get_connection_details(
            telehealth_link=data.telehealth_link,
            email=request.user.email,
            display_name=display_name,
            admin_id=admin_id,
            user_type=user_type,
        )
    except TelehealthError as exc:
        status_code = exc.status_code if exc.status_code and exc.status_code < 500 else 502
        raise HttpError(status_code, str(exc)) from exc

    return details


@router.post('/{client_id}/sessions/telehealth-admit', response={204: None})
def telehealth_admit(request, client_id: int, data: TelehealthAdmitRequest):
    """
    Admit a waiting client/caregiver-role participant into the telehealth
    room (see apps.integrations.telehealth_client.admit_participant) —
    zoom-backend gives client-role joins no publish/subscribe rights until
    an admin/employee explicitly does this. Called by the "Admit" button
    TelehealthVideoPanel shows for any participant whose LiveKit metadata
    marks them status="waiting".
    """
    require_permission(request, 'client_sessions')
    _get_client_or_404(request, client_id)

    user_type = 'admin' if request.user.role == 'admin' else 'employee'
    display_name = f'{request.user.first_name} {request.user.last_name}'.strip() or request.user.email
    admin_id = request.user.external_employee_id or request.user.external_admin_id or request.user.id

    try:
        admit_participant(
            telehealth_link=data.telehealth_link,
            identity=data.identity,
            email=request.user.email,
            display_name=display_name,
            admin_id=admin_id,
            user_type=user_type,
        )
    except TelehealthError as exc:
        status_code = exc.status_code if exc.status_code and exc.status_code < 500 else 502
        raise HttpError(status_code, str(exc)) from exc

    return 204, None
