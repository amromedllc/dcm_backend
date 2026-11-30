"""Versioned training content and append-only evidence of staff development."""
from django.conf import settings
from django.db import models
from shared.models import TenantAwareModel


class TrainingCourse(TenantAwareModel):
    external_admin_id = models.IntegerField(null=True, blank=True, db_index=True)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    lessons = models.JSONField(default=list)
    questions = models.JSONField(default=list)
    criteria = models.JSONField(default=list)
    pass_percent = models.PositiveSmallIntegerField(default=80)
    validity_days = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=12, default='draft', choices=[
        ('draft', 'Draft'), ('published', 'Published'), ('archived', 'Archived')])

    class Meta(TenantAwareModel.Meta):
        ordering = ['-created_at', '-id']

    def __str__(self):
        return self.title


class TrainingAssignment(TenantAwareModel):
    course = models.ForeignKey(TrainingCourse, on_delete=models.PROTECT)
    learner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                related_name='training_assignments', db_constraint=False)
    due_date = models.DateField()
    completed_lessons = models.JSONField(default=list)
    completed_at = models.DateTimeField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    cancellation_reason = models.CharField(max_length=500, blank=True)
    _org_scoped_fk_fields = ('course', 'learner')

    class Meta(TenantAwareModel.Meta):
        ordering = ['due_date', '-id']
        constraints = [models.UniqueConstraint(
            fields=['organization', 'course', 'learner'],
            condition=models.Q(completed_at__isnull=True, cancellation_reason=''),
            name='training_one_open_assignment')]

    def __str__(self):
        return f'Training assignment #{self.pk}'


class TrainingAttempt(TenantAwareModel):
    assignment = models.ForeignKey(TrainingAssignment, on_delete=models.PROTECT, related_name='attempts')
    answers = models.JSONField(default=list)
    score = models.PositiveSmallIntegerField()
    passed = models.BooleanField()
    _org_scoped_fk_fields = ('assignment',)


class CompetencyAssessment(TenantAwareModel):
    assignment = models.ForeignKey(TrainingAssignment, on_delete=models.PROTECT, related_name='assessments')
    assessor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                 related_name='+', db_constraint=False)
    results = models.JSONField(default=list)
    passed = models.BooleanField()
    notes = models.TextField(blank=True)
    _org_scoped_fk_fields = ('assignment', 'assessor')


class TrainingReminder(TenantAwareModel):
    assignment = models.ForeignKey(TrainingAssignment, on_delete=models.PROTECT)
    kind = models.CharField(max_length=20)
    _org_scoped_fk_fields = ('assignment',)

    class Meta(TenantAwareModel.Meta):
        constraints = [models.UniqueConstraint(fields=['organization', 'assignment', 'kind'],
                                               name='training_reminder_once')]
