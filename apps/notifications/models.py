from django.conf import settings
from django.db import models
from shared.models import TenantAwareModel
from django.core.validators import MinValueValidator, MaxValueValidator


class Notification(TenantAwareModel):
    class EventType(models.TextChoices):
        TRAINING_REMINDER = 'training_reminder', 'Training due dates and renewals'
        TRAINING_ASSIGNED = 'training_assigned', 'Staff training assigned'
        SESSION_SUBMITTED   = 'session_submitted',   'Session submitted for review'
        SESSION_APPROVED    = 'session_approved',     'Session approved'
        SESSION_REJECTED    = 'session_rejected',     'Session rejected'
        TARGET_ADVANCED     = 'target_advanced',      'Target automatically advanced'
        TARGET_PROMPT_LEVEL_CHANGED = 'target_prompt_level_changed', 'Target prompt level automatically changed'
        REPORT_REVIEW_REQUEST = 'report_review_request', 'Report review request'
        APPOINTMENT_REMINDER = 'appointment_reminder', 'Appointment reminder'
        APPOINTMENT_CHANGED = 'appointment_changed', 'Appointment changed'

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
        db_constraint=False,
    )
    event_type = models.CharField(max_length=40, choices=EventType.choices, db_index=True)
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    data = models.JSONField(default=dict)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'notifications'
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f'{self.event_type} → {self.recipient_id}'


class NotificationPreference(TenantAwareModel):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notification_preferences',
        db_constraint=False,
    )
    event_type = models.CharField(max_length=80, db_index=True)
    email_enabled = models.BooleanField(default=True)
    web_enabled = models.BooleanField(default=True)
    mobile_enabled = models.BooleanField(default=True)
    locked = models.BooleanField(null=True, blank=True, default=None)

    class Meta:
        app_label = 'notifications'
        unique_together = [('recipient', 'event_type')]
        ordering = ['event_type']

    def __str__(self) -> str:
        return f'{self.event_type} preferences for {self.recipient_id}'


class RoleNotificationPolicy(TenantAwareModel):
    """
    Facility-scoped notification matrix for a role.

    One row per (organization, role, event_type). ``locked`` means users in
    this role cannot override this notification type from their own
    Account -> Notifications page; the role policy value is enforced instead
    (both in the UI and in the send pipeline).
    """
    role = models.CharField(max_length=20, db_index=True)
    event_type = models.CharField(max_length=80, db_index=True)
    email_enabled = models.BooleanField(default=True)
    web_enabled = models.BooleanField(default=True)
    mobile_enabled = models.BooleanField(default=True)
    locked = models.BooleanField(default=False)

    class Meta:
        app_label = 'notifications'
        unique_together = [('organization', 'role', 'event_type')]
        ordering = ['role', 'event_type']

    def __str__(self) -> str:
        return f'{self.role} / {self.event_type} policy'


class FirebaseMessagingToken(TenantAwareModel):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='firebase_messaging_tokens',
        db_constraint=False,
    )
    token = models.TextField(unique=True)
    user_agent = models.TextField(blank=True)
    platform = models.CharField(max_length=10, choices=[('web', 'Web'), ('android', 'Android')], default='web')
    is_active = models.BooleanField(default=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'notifications'
        ordering = ['-updated_at']

    def __str__(self) -> str:
        return f'firebase token for {self.recipient_id}'


class AppointmentReminderSettings(TenantAwareModel):
    email_enabled = models.BooleanField(default=True)
    lead_minutes = models.PositiveIntegerField(default=30, validators=[MinValueValidator(5), MaxValueValidator(10080)])
    staff_enabled = models.BooleanField(default=True)
    caregivers_enabled = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization'], name='one_appointment_reminder_settings_per_org')]


class AppointmentEmailDelivery(TenantAwareModel):
    appointment = models.ForeignKey('dcm_sessions.Appointment', on_delete=models.CASCADE)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_constraint=False)
    scheduled_start = models.DateTimeField()
    status = models.CharField(max_length=10, default='pending', choices=[('pending', 'Pending'), ('sending', 'Sending'), ('sent', 'Sent'), ('failed', 'Failed')])
    attempts = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True)
    retry_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)

    _org_scoped_fk_fields = ('appointment', 'recipient')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['appointment', 'recipient', 'scheduled_start'], name='unique_appointment_email_occurrence')]
