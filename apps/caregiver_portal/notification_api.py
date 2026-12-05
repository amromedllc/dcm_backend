"""Identity-scoped caregiver inbox. Staff notification routes stay separate."""
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.accounts.auth import caregiver_auth
from .api import _scope
from .models import CaregiverNotification

router = Router(auth=caregiver_auth)


def _inbox(request):
    _, client = _scope(request)
    return CaregiverNotification.objects.filter(client=client, recipient=request.user)


def _output(row):
    return dict(id=row.pk, event_type=row.event_type, title=row.title, body=row.body,
        read_at=row.read_at, created_at=row.created_at,
        href='/portal' if row.event_type == CaregiverNotification.EventType.APPOINTMENT_REMINDER
             else '/portal/notes' if row.event_type == 'form_signature_requested' else '/portal/home-practice')


@router.get('')
def list_notifications(request, offset: int = 0, unread_only: bool = False):
    if offset < 0:
        raise HttpError(400, 'Invalid offset')
    qs = _inbox(request)
    unread_count = qs.filter(read_at__isnull=True).count()
    if unread_only:
        qs = qs.filter(read_at__isnull=True)
    return dict(count=qs.count(), unread_count=unread_count,
        items=[_output(row) for row in qs[offset:offset + 25]])


@router.post('/read-all')
def read_all(request):
    count = _inbox(request).filter(read_at__isnull=True).update(read_at=timezone.now())
    return dict(updated=count)


@router.post('/{notification_id}/read')
def mark_read(request, notification_id: int):
    qs = _inbox(request).filter(pk=notification_id)
    if not qs.exists():
        raise HttpError(404, 'Notification not found')
    qs.filter(read_at__isnull=True).update(read_at=timezone.now())
    return _output(qs.get())
