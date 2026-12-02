import uuid

from django.conf import settings as django_settings
from django.db import models


def _central_program_upload_path(instance, filename):
    return f'central_library/programs/{uuid.uuid4().hex}/{filename}'


def _knowledge_base_import_upload_path(instance, filename):
    return f'central_library/knowledge_base_imports/{uuid.uuid4().hex}/{filename}'


def _knowledge_base_video_upload_path(instance, filename):
    return f'central_library/knowledge_base_videos/{instance.pk or "new"}/{uuid.uuid4().hex}/{filename}'


def _knowledge_base_topic_video_upload_path(instance, filename):
    return f'central_library/knowledge_base_topic_videos/{instance.pk or "new"}/{uuid.uuid4().hex}/{filename}'


def _knowledge_base_media_upload_path(instance, filename):
    return f'central_library/knowledge_base_media/{uuid.uuid4().hex}/{filename}'


class CentralProgramFolder(models.Model):
    """Platform-owned grouping for Central Library programs — same
    "not tenant-scoped, superuser-authored" model as CentralProgram itself.
    Importing a whole folder (see apps.programs.api) creates/reuses an
    org-owned ProgramFolder with the same name and files each cloned
    program into it."""
    name = models.CharField(max_length=200, unique=True)
    display_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['display_order', 'name']

    def __str__(self) -> str:
        return self.name


class CentralProgramSetting(models.Model):
    """Reusable platform settings; configuration uses the facility's schemas."""
    class Kind(models.TextChoices):
        PROMPTING = 'prompting', 'Prompting and Fading'
        WORKFLOW = 'workflow', 'Workflow'
        TREATMENT_AREA = 'treatment_area', 'Treatment Area'
        TAG = 'tag', 'Tag'
        TARGET_STATUS = 'target_status', 'Target Status'
        DATA_FIELD = 'data_field', 'Custom Field'

    kind = models.CharField(max_length=30, choices=Kind.choices)
    source_id = models.CharField(max_length=200, unique=True, null=True, blank=True)
    name = models.CharField(max_length=200)
    configuration = models.JSONField(default=dict, blank=True)
    dependencies = models.ManyToManyField('self', symmetrical=False, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['kind', 'name']
        constraints = [models.UniqueConstraint(fields=['kind', 'name'], name='central_setting_kind_name')]

    def __str__(self):
        return self.name


class CentralSettingCopy(models.Model):
    """Provenance, scoped to both organization and TPMS facility/practice.

    Local settings can be edited after import. Later imports reuse the copy
    without overwriting those edits. No cross-schema foreign key to local data.
    """
    setting = models.ForeignKey(CentralProgramSetting, on_delete=models.CASCADE)
    organization = models.ForeignKey('tenants.Organization', on_delete=models.CASCADE)
    practice_key = models.CharField(max_length=80)
    local_id = models.PositiveBigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['setting', 'organization', 'practice_key'], name='central_setting_facility_copy',
        )]


class CentralProgram(models.Model):
    """
    Platform-owned reference program, authored by the platform vendor
    (Django admin, superusers only) and importable read-only by every
    Organization. Lives once in the public schema — unlike `apps.programs`,
    this is NOT tenant-scoped: there is exactly one shared catalog, not one
    per organization.

    Importing clones this (+ its targets) into the importing org's own
    `apps.programs.Program`/`Target` rows — see
    `apps.programs.api._clone_central_program`.
    """
    class Category(models.TextChoices):
        SKILL_ACQUISITION = 'skill_acquisition', 'Skill Acquisition'
        BEHAVIOR_REDUCTION = 'behavior_reduction', 'Behavior Reduction'
        ABC_RECORDING = 'abc_recording', 'ABC Recording'
        TELEHEALTH = 'telehealth', 'Telehealth'
        ASSESSMENT = 'assessment', 'Assessment'

    class Phase(models.TextChoices):
        BASELINE = 'baseline', 'Baseline'
        TEACHING = 'teaching', 'Teaching'
        GENERALIZING = 'generalizing', 'Generalizing'
        MAINTENANCE = 'maintenance', 'Maintenance'
        MASTERED = 'mastered', 'Mastered'
        ON_HOLD = 'on_hold', 'On Hold'

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        ARCHIVED = 'archived', 'Archived'

    source_id = models.CharField(max_length=200, unique=True, null=True, blank=True)
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=30, choices=Category.choices, default=Category.SKILL_ACQUISITION)
    phase = models.CharField(max_length=20, choices=Phase.choices, default=Phase.TEACHING, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    treatment_area = models.CharField(max_length=200, blank=True)
    tags = models.JSONField(default=list, blank=True)
    objective = models.TextField(blank=True)
    instructions = models.TextField(blank=True)
    prompting_levels = models.JSONField(default=list, blank=True)
    settings = models.ManyToManyField(CentralProgramSetting, blank=True, related_name='programs')
    configuration = models.JSONField(default=dict, blank=True)
    image = models.ImageField(upload_to=_central_program_upload_path, max_length=500, blank=True, null=True)
    folder = models.ForeignKey(
        CentralProgramFolder,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='programs',
    )
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['display_order', 'name']

    def __str__(self) -> str:
        return self.name


class CentralTarget(models.Model):
    class MeasurementType(models.TextChoices):
        DISCRETE_TRIAL = 'discrete_trial', 'Discrete Trial'
        DURATION = 'duration', 'Duration'
        RATE = 'rate', 'Rate'
        TASK_ANALYSIS = 'task_analysis', 'Task Analysis'
        SET_OF_TARGETS = 'set_of_targets', 'Set of Targets'
        SHAPING = 'shaping', 'Shaping'
        INSTRUCTIONS = 'instructions', 'Instructions'

    program = models.ForeignKey(CentralProgram, on_delete=models.CASCADE, related_name='targets')
    source_id = models.CharField(max_length=200, unique=True, null=True, blank=True)
    name = models.CharField(max_length=200)
    measurement_type = models.CharField(
        max_length=30, choices=MeasurementType.choices, default=MeasurementType.DISCRETE_TRIAL,
    )
    measurement = models.CharField(max_length=32, blank=True, default='')
    timer_type = models.CharField(max_length=20, blank=True, default='')
    timer_duration_seconds = models.PositiveIntegerField(null=True, blank=True, default=None)
    sub_items = models.JSONField(default=list, blank=True)
    sd_text = models.TextField(blank=True, verbose_name='Discriminative Stimulus')
    teaching_instructions = models.TextField(blank=True)
    # Optional starter prompt-level scheme, same shape as
    # apps.programs.PromptingTemplate.levels. On import this becomes a new
    # org-owned PromptingTemplate — PromptingTemplate is tenant-scoped, so a
    # shared FK to one central row isn't possible (and wouldn't be desired;
    # each org should own and be able to edit its own copy).
    prompting_levels = models.JSONField(default=list, blank=True)
    settings = models.ManyToManyField(CentralProgramSetting, blank=True, related_name='targets')
    configuration = models.JSONField(default=dict, blank=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_visible_to_staff = models.BooleanField(default=True)

    class Meta:
        app_label = 'central_library'
        ordering = ['display_order', 'id']

    def __str__(self) -> str:
        return self.name


class KnowledgeBaseModule(models.Model):
    """Platform-managed product help shown on /knowledge-base.

    This lives in the shared Central Library app so sales, marketing, and
    product admins can update copy once for every organization.
    """

    class Icon(models.TextChoices):
        BAR_CHART = 'bar_chart', 'Bar chart'
        BOOK = 'book', 'Book'
        BUILDING = 'building', 'Building'
        CHECKLIST = 'checklist', 'Checklist'
        CLIPBOARD = 'clipboard', 'Clipboard'
        DOWNLOAD = 'download', 'Download'
        FILE_TEXT = 'file_text', 'File text'
        GLOBE = 'globe', 'Globe'
        LIBRARY = 'library', 'Library'
        SETTINGS = 'settings', 'Settings'
        SHIELD = 'shield', 'Shield'
        USERS = 'users', 'Users'

    slug = models.SlugField(max_length=80, unique=True)
    title = models.CharField(max_length=160)
    path = models.CharField(max_length=240, blank=True)
    icon = models.CharField(max_length=30, choices=Icon.choices, default=Icon.BOOK)
    overview = models.TextField()
    video = models.FileField(upload_to=_knowledge_base_video_upload_path, max_length=500, blank=True, null=True)
    video_content_type = models.CharField(max_length=120, blank=True)
    video_size = models.PositiveIntegerField(default=0)
    audience = models.JSONField(default=list, blank=True)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['display_order', 'title']

    def __str__(self) -> str:
        return self.title


class KnowledgeBaseTopic(models.Model):
    module = models.ForeignKey(KnowledgeBaseModule, on_delete=models.CASCADE, related_name='topics')
    title = models.CharField(max_length=180)
    summary = models.TextField(blank=True)
    items = models.JSONField(default=list, blank=True)
    video = models.FileField(upload_to=_knowledge_base_topic_video_upload_path, max_length=500, blank=True, null=True)
    video_content_type = models.CharField(max_length=120, blank=True)
    video_size = models.PositiveIntegerField(default=0)
    display_order = models.PositiveIntegerField(default=0, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'central_library'
        ordering = ['display_order', 'title']

    def __str__(self) -> str:
        return f'{self.module.title}: {self.title}'


class KnowledgeBaseImport(models.Model):
    """A Word (.docx) article uploaded for the Knowledge Base, plus the
    author/admin's in-progress mapping of its parsed blocks onto module and
    topic fields. Superuser-only, like the rest of Knowledge Base authoring.

    The parsed `blocks` and the saved `mapping` are both JSON so the mapping
    UI can be left and resumed; `apply()` is done through the API, which
    writes a KnowledgeBaseModule + KnowledgeBaseTopic rows from them.
    """

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        APPLIED = 'applied', 'Applied'
        DISCARDED = 'discarded', 'Discarded'

    file = models.FileField(upload_to=_knowledge_base_import_upload_path)
    original_filename = models.CharField(max_length=255)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True,
    )
    blocks = models.JSONField(default=list, blank=True)
    image_count = models.PositiveIntegerField(default=0)
    mapping = models.JSONField(default=dict, blank=True)
    target_module = models.ForeignKey(
        KnowledgeBaseModule,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['-updated_at']

    def __str__(self) -> str:
        return f'{self.original_filename} ({self.status})'


class KnowledgeBaseMedia(models.Model):
    """An image or video embedded inline in a Knowledge Base article/topic's
    rich-text body (as opposed to KnowledgeBaseModule/Topic's single
    attached `video` field). Superuser-only, like the rest of authoring.
    Kept as its own row (rather than an anonymous storage write) so orphaned
    uploads can be audited/cleaned up later."""

    class Kind(models.TextChoices):
        IMAGE = 'image', 'Image'
        VIDEO = 'video', 'Video'

    file = models.FileField(upload_to=_knowledge_base_media_upload_path, max_length=500)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    content_type = models.CharField(max_length=120, blank=True)
    file_size = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['-created_at']

    def __str__(self) -> str:
        return f'{self.kind}: {self.file.name}'


class ChangelogEntry(models.Model):
    """A release note shown on the in-app "What's New" page. Platform-wide
    (public schema), superuser-authored, like Knowledge Base content.
    `body` is sanitised rich-text HTML (see shared.html_sanitize)."""
    source_id = models.CharField(max_length=80, unique=True, null=True, blank=True)
    version = models.CharField(max_length=40, blank=True)
    title = models.CharField(max_length=200)
    release_date = models.DateField(db_index=True)
    body = models.TextField(blank=True)
    is_published = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )

    class Meta:
        app_label = 'central_library'
        ordering = ['-release_date', '-id']

    def __str__(self) -> str:
        return f'{self.version} {self.title}'.strip()
