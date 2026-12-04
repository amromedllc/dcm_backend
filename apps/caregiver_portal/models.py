"""Home practice evidence is separate from clinical session measurements."""
import uuid

from django.conf import settings
from django.db import models
from shared.models import TenantAwareModel


class PracticeAssignment(TenantAwareModel):
    client = models.ForeignKey('clients.Client', on_delete=models.PROTECT)
    caregiver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                  related_name='+', db_constraint=False)
    program = models.ForeignKey('programs.Program', on_delete=models.PROTECT, null=True, blank=True)
    target = models.ForeignKey('programs.Target', on_delete=models.PROTECT, null=True, blank=True)
    program_name = models.CharField(max_length=255, blank=True)
    target_name = models.CharField(max_length=500, blank=True)
    title = models.CharField(max_length=200)
    instructions = models.TextField()
    due_date = models.DateField()
    version = models.PositiveIntegerField(default=1)
    previous = models.OneToOneField('self', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='successor')
    archived_at = models.DateTimeField(null=True, blank=True)
    archive_reason = models.CharField(max_length=500, blank=True)
    _org_scoped_fk_fields = ('client', 'caregiver', 'program', 'target', 'previous')

    def _derive_organization_id(self):
        return self.client.organization_id

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['organization', 'client', 'caregiver'], name='practice_client_caregiver_idx')]


class PracticeSubmission(TenantAwareModel):
    assignment = models.ForeignKey(PracticeAssignment, on_delete=models.PROTECT, related_name='submissions')
    request_id = models.UUIDField(default=uuid.uuid4)
    practice_date = models.DateField()
    unable_to_practice = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(null=True, blank=True)
    successes = models.PositiveIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=500, blank=True)
    notes = models.TextField(blank=True)
    _org_scoped_fk_fields = ('assignment',)

    def _derive_organization_id(self):
        return self.assignment.organization_id

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['assignment', 'request_id'], name='practice_submission_retry_unique'),
            models.CheckConstraint(name='practice_submission_counts_valid', condition=(
                models.Q(unable_to_practice=True, attempts__isnull=True, successes__isnull=True)
                | models.Q(unable_to_practice=False, attempts__gt=0, successes__gte=0,
                           attempts__isnull=False, successes__isnull=False, successes__lte=models.F('attempts')))),
        ]


class PracticeReview(TenantAwareModel):
    submission = models.OneToOneField(PracticeSubmission, on_delete=models.PROTECT, related_name='review')
    feedback = models.TextField(blank=True)
    _org_scoped_fk_fields = ('submission',)

    def _derive_organization_id(self):
        return self.submission.organization_id


class CaregiverNotification(TenantAwareModel):
    class EventType(models.TextChoices):
        PRACTICE_ASSIGNED = 'practice_assigned', 'Home practice assigned'
        PRACTICE_REVISED = 'practice_revised', 'Home practice revised'
        PRACTICE_REVIEWED = 'practice_reviewed', 'Practice report reviewed'
        APPOINTMENT_REMINDER = 'appointment_reminder', 'Appointment reminder'
        FORM_SIGNATURE_REQUESTED = 'form_signature_requested', 'Form signature requested'

    client = models.ForeignKey('clients.Client', on_delete=models.PROTECT)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                  db_constraint=False, related_name='caregiver_notifications')
    event_type = models.CharField(max_length=32, choices=EventType.choices)
    event_key = models.CharField(max_length=160)
    title = models.CharField(max_length=200)
    body = models.CharField(max_length=500, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    _org_scoped_fk_fields = ('client', 'recipient')

    def _derive_organization_id(self):
        return self.client.organization_id

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [models.UniqueConstraint(fields=['organization', 'recipient', 'event_key'],
                       name='caregiver_notification_event_unique')]
        indexes = [models.Index(fields=['organization', 'recipient', 'client', 'read_at'],
                    name='caregiver_inbox_scope_idx')]
