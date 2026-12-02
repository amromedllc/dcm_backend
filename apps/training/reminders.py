"""In-app reminders only. Caller establishes schema and organization contexts."""
from datetime import timedelta

from django.db import transaction
from apps.notifications.models import Notification
from apps.notifications.service import _channel_enabled
from .dates import learner_today
from .models import TrainingAssignment, TrainingReminder


def send_organization_reminders():
    rows = TrainingAssignment.objects.filter(cancellation_reason='', learner__is_active=True).select_related('learner', 'course')
    for row in rows.iterator():
        today = learner_today(row.learner)
        if row.learner.organization_id != row.organization_id or row.learner.external_admin_id != row.course.external_admin_id:
            continue
        kind = None
        if not row.completed_at:
            if row.due_date < today:
                kind = 'overdue'
            elif row.due_date <= today + timedelta(days=7):
                kind = 'due_soon'
        elif row.expires_on:
            # A newer uncancelled assignment is the renewal; don't nag about the old one.
            if TrainingAssignment.objects.filter(course_id=row.course_id, learner_id=row.learner_id,
                                                   cancellation_reason='', id__gt=row.id).exists():
                continue
            if row.expires_on < today:
                kind = 'expired'
            elif row.expires_on <= today + timedelta(days=30):
                kind = 'renewal_due'
        if not kind or not _channel_enabled(row.learner, 'training_reminder', 'web'):
            continue
        with transaction.atomic():
            # Lock and recheck closure so a concurrent completion/cancellation cannot emit a stale reminder.
            current = TrainingAssignment.objects.select_for_update().get(pk=row.pk)
            if current.cancellation_reason or current.completed_at != row.completed_at:
                continue
            _, created = TrainingReminder.objects.get_or_create(assignment=current, kind=kind)
            if created:
                titles = {'due_soon': 'Training due soon', 'overdue': 'Training overdue',
                          'renewal_due': 'Training renewal due soon', 'expired': 'Training completion expired'}
                Notification.objects.create(recipient_id=row.learner_id, event_type='training_reminder',
                                            title=titles[kind], body='Open Staff Training to review your assigned learning and renewal dates.',
                                            data={'url': '/training'})
