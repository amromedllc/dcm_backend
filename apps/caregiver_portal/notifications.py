"""In-app caregiver events; no email, push or live integration calls."""
from datetime import timedelta
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from ninja.errors import HttpError

from apps.accounts.models import User
from apps.clients.models import Client
from apps.tenants.models import Organization
from shared.tenancy import current_org_id
from .api import _scope
from .models import CaregiverNotification


def deliver(client, recipient_id, event_type, event_key, title, body):
    # Account relinking locks the same user, so eligibility is checked against
    # the current client binding before the event is persisted.
    with transaction.atomic():
        recipient = User.objects.select_for_update().filter(pk=recipient_id,
            organization_id=current_org_id(), role=User.Role.CAREGIVER,
            is_active=True, caregiver_deleted_at__isnull=True).first()
        if recipient is None:
            return None
        tenant = Organization.objects.get(pk=current_org_id())
        try:
            _, linked = _scope(SimpleNamespace(user=recipient, tenant=tenant))
        except HttpError:
            return None
        if linked.pk != client.pk or client.organization_id != tenant.pk:
            return None
        row, _ = CaregiverNotification.objects.get_or_create(recipient=recipient,
            event_key=event_key, defaults=dict(client=client, event_type=event_type, title=title, body=body))
        return row


def notify_practice(assignment, review=None):
    if review is not None:
        event_type = CaregiverNotification.EventType.PRACTICE_REVIEWED
        event_key = f'practice-review:{review.pk}'
        title = 'Your practice report has been reviewed'
        body = 'Your clinical team reviewed a home practice report. Open Home Practice to see the feedback.'
    elif assignment.previous_id:
        event_type = CaregiverNotification.EventType.PRACTICE_REVISED
        event_key = f'practice-assignment:{assignment.pk}'
        title = 'Home practice has been updated'
        body = 'Your clinical team shared a revised activity. Open Home Practice for the latest instructions.'
    else:
        event_type = CaregiverNotification.EventType.PRACTICE_ASSIGNED
        event_key = f'practice-assignment:{assignment.pk}'
        title = 'New home practice assigned'
        body = 'Your clinical team shared a new activity. Open Home Practice for instructions and the due date.'
    return deliver(assignment.client, assignment.caregiver_id, event_type, event_key, title, body)


def create_appointment_reminders():
    """Run in both the tenant schema and tenant_context; one event per start time."""
    from apps.sessions.models import Appointment
    from .practice_api import _caregivers
    now = timezone.now()
    appointment_ids = list(Appointment.objects.filter(status=Appointment.Status.SCHEDULED,
        start_time__gt=now, start_time__lte=now + timedelta(minutes=30)).values_list('pk', flat=True))
    for appointment_id in appointment_ids:
        with transaction.atomic():
            appointment = Appointment.objects.select_for_update().filter(pk=appointment_id,
                status=Appointment.Status.SCHEDULED, start_time__gt=now,
                start_time__lte=now + timedelta(minutes=30)).first()
            if appointment is None or appointment.external_client_id is None:
                continue
            candidates = Client.objects.filter(Q(pk=appointment.external_client_id)
                | Q(external_id=str(appointment.external_client_id)),
                external_admin_id=appointment.external_admin_id)
            clients = [client for client in candidates if (
                int(client.external_id) if client.external_id and client.external_id.isdigit() else client.pk
            ) == appointment.external_client_id]
            if len(clients) != 1:
                continue
            client = clients[0]
            for recipient in _caregivers(client):
                deliver(client, recipient.pk, CaregiverNotification.EventType.APPOINTMENT_REMINDER,
                    f'appointment:{appointment.pk}:{client.pk}:{appointment.start_time.isoformat()}',
                    'Your appointment starts soon',
                    'An appointment is scheduled to start within 30 minutes. Check your schedule for details.')
