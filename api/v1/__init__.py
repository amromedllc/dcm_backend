import logging
from typing import Literal

from django.core.exceptions import ObjectDoesNotExist
from django.db.utils import IntegrityError
from ninja import NinjaAPI, Schema
from ninja.errors import HttpError
from shared.tenancy import CrossOrganizationReferenceError
from apps.accounts.api import router as accounts_router
from apps.accounts.auth import jwt_auth, partner_auth
from apps.clients.api import router as clients_router
from apps.clients.documents_api import router as client_documents_router
from apps.programs.api import router as programs_router
from apps.programs.instruction_api import router as instruction_updates_router
from apps.sessions.api import router as sessions_router
from apps.sessions.supervision_api import router as supervision_router
from apps.notes.api import router as notes_router
from apps.notes.form_signatures import staff_router as form_signature_router, portal_router as portal_form_signature_router
from apps.behavior_plans.api import router as behavior_plans_router
from apps.caregiver_portal.api import router as caregiver_portal_router
from apps.caregiver_portal.notification_api import router as caregiver_notification_router
from apps.caregiver_portal.practice_api import staff_router as practice_staff_router, portal_router as practice_portal_router
from apps.analytics.api import router as analytics_router
from apps.exports.api import router as exports_router
from apps.notifications.api import router as notifications_router
from apps.training.api import router as training_router
from apps.integrations.api import router as integrations_router
from apps.audit.api import router as audit_router
from apps.tenants.api import router as tenants_router
from apps.tenants.public_signup import router as public_signup_router

logger = logging.getLogger(__name__)

api = NinjaAPI(
    title='DCM Platform API',
    version='1.0.0',
    description=(
        'Data Collection Platform API. '
        'Authenticate with Bearer JWT (interactive users). '
        'Partner integrations use an organization-scoped X-API-Key header — '
        'read-only by default — and reach only the clients, programs, '
        'sessions, notes, analytics and exports routers.'
    ),
    docs_url='/docs',
    # jwt_auth is the default for every router that doesn't set its own.
    # X-API-Key is NOT accepted by default — the partner-reachable routers
    # opt in explicitly via apps.accounts.auth.partner_auth. This keeps the
    # auth/organization/audit/notifications/integrations surfaces JWT-only.
    # jwt_auth also excludes caregiver-role tokens by construction (see
    # apps.accounts.auth._BaseJWTAuth); apps.caregiver_portal (mounted at
    # /portal, auth=caregiver_auth) is the only caregiver-reachable surface.
    auth=jwt_auth,
)

@api.exception_handler(ObjectDoesNotExist)
def _related_object_does_not_exist(request, exc: ObjectDoesNotExist):
    """Every *explicit* `Model.objects.get(...)` call in this codebase already
    catches its own `DoesNotExist` and raises a clean HttpError. The only way
    this handler fires is an *implicit* FK descriptor access — e.g.
    `target.workflow_template` inside OrganizationScopedMixin's
    `_validate_cross_org_fks()` — when a submitted *_id references a row that
    doesn't exist at all. That's caller error, not a server error."""
    return api.create_response(request, {'detail': 'One or more referenced ids do not exist'}, status=400)


@api.exception_handler(CrossOrganizationReferenceError)
def _cross_organization_reference(request, exc: CrossOrganizationReferenceError):
    """Raised by OrganizationScopedMixin.save() when a submitted *_id exists
    but belongs to a different organization than the row being saved."""
    return api.create_response(request, {'detail': str(exc)}, status=400)


@api.exception_handler(IntegrityError)
def _integrity_error(request, exc: IntegrityError):
    """Safety net for unique-constraint races that slip past an endpoint's
    own pre-check (e.g. two concurrent requests creating the same-named
    settings entity) — surfaces as a clean conflict instead of a raw 500."""
    return api.create_response(request, {'detail': 'This conflicts with existing data'}, status=409)


api.add_router('/program-updates', instruction_updates_router, tags=['Program Updates'])
api.add_router('/training', training_router, tags=['Staff Training'])
api.add_router('/supervision', supervision_router, tags=['Supervision'])
api.add_router('/auth', accounts_router, tags=['Authentication'])
api.add_router('/clients', clients_router, tags=['Clients'])
api.add_router('/clients', client_documents_router, tags=['Client Documents'])
api.add_router('/', programs_router, tags=['Programs'])
api.add_router('/', sessions_router, tags=['Sessions'])
api.add_router('/', notes_router, tags=['Notes'])
api.add_router('/', form_signature_router, tags=['Form Signatures'])
api.add_router('/portal/form-signatures', portal_form_signature_router, tags=['Caregiver Form Signatures'])
api.add_router('/', behavior_plans_router, tags=['Behavior Plans'])
api.add_router('/portal/notifications', caregiver_notification_router, tags=['Caregiver Notifications'])
api.add_router('/portal', caregiver_portal_router, tags=['Caregiver Portal'])
api.add_router('/home-practice', practice_staff_router, tags=['Home Practice'])
api.add_router('/portal/home-practice', practice_portal_router, tags=['Caregiver Home Practice'])
api.add_router('/', analytics_router, tags=['Analytics'])
api.add_router('/', exports_router, tags=['Exports'])
api.add_router('/', notifications_router, tags=['Notifications'])
api.add_router('/integrations', integrations_router, tags=['Integrations'])
api.add_router('/', audit_router, tags=['Audit'])
api.add_router('/organization', tenants_router, tags=['Organization'])
api.add_router('/public', public_signup_router, tags=['Public Signup'])


@api.get('/partner/whoami', auth=partner_auth, tags=['Partner API'])
def partner_whoami(request):
    """Cheap read-only endpoint for verifying a partner integration credential.

    Call it with `X-API-Key: dcm_...` (or a normal Bearer token). It echoes
    back which organization the caller is scoped to and, for an API key,
    whether the key has write access. A read-only key can call this; any
    write request (POST/PUT/PATCH/DELETE) with a read-only key gets 401.
    """
    api_key = getattr(request, 'api_key', None)
    org = getattr(request, 'tenant', None)

    external_admin_id = api_key.external_admin_id if api_key is not None else None
    facility_name = None
    if external_admin_id is not None:
        from apps.tenants.models import OrganizationTpmsAdminId
        facility_name = (
            OrganizationTpmsAdminId.objects
            .filter(organization_id=api_key.organization_id, admin_id=external_admin_id)
            .values_list('facility_name', flat=True)
            .first()
        ) or None

    return {
        'authenticated': True,
        'auth_method': 'api_key' if api_key is not None else 'jwt',
        'organization_id': org.pk if org is not None else None,
        'organization_name': org.name if org is not None else None,
        'api_key_name': api_key.name if api_key is not None else None,
        'can_write': api_key.can_write if api_key is not None else True,
        'external_admin_id': external_admin_id,
        'tpms_facility_name': facility_name,
    }


@api.get('/dashboard', auth=jwt_auth, tags=['System'])
def dashboard(request):
    """
    Single endpoint that returns everything the dashboard needs in one round-trip:
    - pending review counts (sessions + notes)
    - today's appointments
    - active client count
    - unread notification count
    - recent audit activity (admin only)
    """
    from django.utils import timezone
    from django.db.models import Count, Q
    from apps.sessions.models import SessionRun
    from apps.notes.models import LessonNote
    from apps.notifications.models import Notification
    from apps.clients.api import _get_accessible_clients
    from apps.sessions.api import _accessible_external_client_ids
    from apps.accounts.api import _same_practice_q

    user = request.user
    today = timezone.now().date()

    # One Organization can front several TPMS practices at once (see
    # tenants.OrganizationTpmsAdminId) — every count below must stay within
    # the caller's own practice/assignment scope, the same boundary already
    # enforced for clients/sessions/notes/users elsewhere, or a practice
    # sharing this org's schema would see every other practice's numbers
    # baked into its own dashboard.
    accessible_client_ids = _accessible_external_client_ids(request)
    accessible_clients = _get_accessible_clients(request)

    sessions_pending = SessionRun.objects.filter(
        status='submitted', external_client_id__in=accessible_client_ids,
    ).count()

    my_open_sessions = (
        SessionRun.objects.filter(staff_id=user.id, status='open').count()
        if user.role == 'staff' else None
    )

    notes_pending = LessonNote.objects.filter(
        status='submitted', external_client_id__in=accessible_client_ids,
    ).count()

    my_draft_notes = (
        LessonNote.objects.filter(staff_id=user.id, status='draft').count()
        if user.role == 'staff' else None
    )

    active_clients = accessible_clients.filter(status='active').count()

    # Total clients (all statuses) — the admin dashboard's "Total clients" card
    total_clients = accessible_clients.count()

    unread_notifications = Notification.objects.filter(
        recipient_id=user.id, read_at__isnull=True
    ).count()

    sessions_today = SessionRun.objects.filter(
        started_at__date=today, external_client_id__in=accessible_client_ids,
    ).count()

    result = {
        'sessions_pending_review': sessions_pending,
        'notes_pending_review': notes_pending,
        'active_clients': active_clients,
        'total_clients': total_clients,
        'unread_notifications': unread_notifications,
        'sessions_today': sessions_today,
        'my_open_sessions': my_open_sessions,
        'my_draft_notes': my_draft_notes,
    }

    # Recent audit activity, daily activity trend, staff productivity — admin/supervisor only
    if user.has_role('admin', 'supervisor'):
        from datetime import timedelta
        from django.db.models.functions import TruncDate
        from apps.audit.models import AuditLog
        from apps.accounts.models import User

        # AuditLog.actor_id is a plain int (not a FK — see model comment on
        # why), so practice-scoping it means resolving the same-practice
        # user ids first rather than joining through actor_id directly.
        same_practice_user_ids = User.objects.filter(_same_practice_q(user)).values('id')

        recent = AuditLog.objects.filter(actor_id__in=same_practice_user_ids).select_related()[:10]
        result['recent_activity'] = [
            {
                'actor_email': log.actor_email,
                'action': log.action,
                'model': log.model,
                'object_repr': log.object_repr,
                'timestamp': log.timestamp,
            }
            for log in recent
        ]

        # 14-day activity trend — sessions/notes submitted vs. approved, by day
        trend_start = today - timedelta(days=13)

        def _counts_by_day(qs, date_field):
            return dict(
                qs.annotate(day=TruncDate(date_field)).values('day')
                .annotate(c=Count('id')).values_list('day', 'c')
            )

        sessions_submitted_by_day = _counts_by_day(
            SessionRun.objects.filter(
                submitted_at__date__gte=trend_start, external_client_id__in=accessible_client_ids,
            ), 'submitted_at',
        )
        sessions_approved_by_day = _counts_by_day(
            SessionRun.objects.filter(
                status='approved', reviewed_at__date__gte=trend_start, external_client_id__in=accessible_client_ids,
            ), 'reviewed_at',
        )
        notes_submitted_by_day = _counts_by_day(
            LessonNote.objects.filter(
                submitted_at__date__gte=trend_start, external_client_id__in=accessible_client_ids,
            ), 'submitted_at',
        )
        notes_approved_by_day = _counts_by_day(
            LessonNote.objects.filter(
                status='approved', approved_at__date__gte=trend_start, external_client_id__in=accessible_client_ids,
            ), 'approved_at',
        )

        daily_trend = []
        for i in range(14):
            day = trend_start + timedelta(days=i)
            daily_trend.append({
                'date': day.isoformat(),
                'sessions_submitted': sessions_submitted_by_day.get(day, 0),
                'sessions_approved': sessions_approved_by_day.get(day, 0),
                'notes_submitted': notes_submitted_by_day.get(day, 0),
                'notes_approved': notes_approved_by_day.get(day, 0),
            })
        result['daily_trend'] = daily_trend

        # Staff productivity — sessions/notes recorded in the last 30 days.
        # distinct=True on both Counts avoids the join fan-out that would
        # otherwise inflate counts (session_runs and authored_notes are two
        # separate reverse FKs joined onto the same User row).
        productivity_start = today - timedelta(days=29)
        staff_rows = (
            User.objects.filter(_same_practice_q(user), role='staff', is_active=True)
            .annotate(
                sessions_count=Count(
                    'session_runs',
                    filter=Q(session_runs__started_at__date__gte=productivity_start),
                    distinct=True,
                ),
                notes_count=Count(
                    'authored_notes',
                    filter=Q(authored_notes__note_date__gte=productivity_start),
                    distinct=True,
                ),
            )
            .order_by('-sessions_count', 'first_name')[:10]
        )
        result['staff_productivity'] = [
            {
                'staff_id': u.id,
                'staff_name': f'{u.first_name} {u.last_name}'.strip() or u.email,
                'sessions_count': u.sessions_count,
                'notes_count': u.notes_count,
            }
            for u in staff_rows
        ]

    return result


# ---------------------------------------------------------------------------
# In-app help assistant
# ---------------------------------------------------------------------------

class AssistantMessageSchema(Schema):
    role: Literal['user', 'assistant']
    content: str


class AssistantChatRequest(Schema):
    messages: list[AssistantMessageSchema]


class AssistantChatResponse(Schema):
    reply: str
    # True when the assistant couldn't resolve the question and the frontend
    # should offer a "send as a ticket" button under this reply.
    offer_ticket: bool = False


_OFFER_TICKET_MARKER = '[[OFFER_TICKET]]'


@api.post('/assistant/chat', auth=jwt_auth, response=AssistantChatResponse, tags=['System'])
def assistant_chat(request, payload: AssistantChatRequest):
    """Stateless turn for the in-app help chatbot — the frontend sends the
    whole conversation so far (including the newest user message) and gets
    one reply back. No history is persisted server-side.

    Never put client (patient) data in a prompt here: see shared/ai_client.py.
    """
    from shared.ai_client import AIError, chat
    from shared.assistant_prompt import build_messages

    if not payload.messages or payload.messages[-1].role != 'user':
        raise HttpError(400, 'The last message must be from the user.')

    # Cap history so a long-running chat can't balloon the prompt indefinitely.
    history = [{'role': m.role, 'content': m.content[:4000]} for m in payload.messages[-20:]]
    messages = build_messages(request.user.role, history)

    try:
        reply = chat(messages, max_tokens=600, temperature=0.3)
    except AIError as exc:
        raise HttpError(exc.status, str(exc))

    offer_ticket = _OFFER_TICKET_MARKER in reply
    reply = reply.replace(_OFFER_TICKET_MARKER, '').strip()

    return {'reply': reply, 'offer_ticket': offer_ticket}


class AssistantTicketRequest(Schema):
    messages: list[AssistantMessageSchema]
    note: str = ''


class AssistantTicketResponse(Schema):
    sent: bool


@api.post('/assistant/ticket', auth=jwt_auth, response=AssistantTicketResponse, tags=['System'])
def assistant_send_ticket(request, payload: AssistantTicketRequest):
    """Email the current help-chat conversation to SUPPORT_EMAIL as a ticket
    when the assistant couldn't resolve it. See AssistantChatResponse.offer_ticket."""
    from apps.notifications.service import send_assistant_ticket

    if not payload.messages:
        raise HttpError(400, 'Nothing to send — the conversation is empty.')

    try:
        send_assistant_ticket(
            request.user,
            [m.dict() for m in payload.messages],
            payload.note[:2000],
        )
    except ValueError:
        raise HttpError(503, 'Support tickets are not set up yet. Please contact your administrator directly.')
    except Exception:
        logger.exception('Failed to send assistant support ticket for user=%s', request.user.id)
        raise HttpError(502, 'Could not send the ticket. Please try again shortly.')

    return {'sent': True}
