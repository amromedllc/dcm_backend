import secrets
import hashlib
import uuid
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone


def _user_avatar_upload_path(instance, filename):
    return f'avatars/{instance.id}/{uuid.uuid4().hex}/{filename}'


class UserManager(BaseUserManager):
    def create_user(self, email: str, password: str | None = None, **extra_fields):
        if not email:
            raise ValueError('Email is required')
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('role', User.Role.ADMIN)
        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    class Role(models.TextChoices):
        ADMIN = 'admin', 'Admin'
        SUPERVISOR = 'supervisor', 'Clinical Supervisor'
        STAFF = 'staff', 'RBT / Staff'
        CAREGIVER = 'caregiver', 'Caregiver'
        REPORTING = 'reporting', 'Reporting / Audit'
        SALES = 'sales', 'Sales'

    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.STAFF)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    # Admin-set: this user must sign in with an authenticator code. Users can
    # also turn MFA on for themselves (UserMFA.is_active) without this flag.
    mfa_required = models.BooleanField(default=False)
    pin_hash = models.CharField(max_length=128, blank=True, default='')
    pin_length = models.PositiveSmallIntegerField(null=True, blank=True)
    pin_lock_enabled = models.BooleanField(default=False)
    pin_failed_attempts = models.PositiveSmallIntegerField(default=0)
    pin_locked_until = models.DateTimeField(null=True, blank=True)
    # Set when the user authenticates via a linked external PM system — scopes their client/data access
    external_admin_id = models.IntegerField(null=True, blank=True, db_index=True)
    # External system employee pk — set at login for staff/supervisor, null for admin-only logins
    external_employee_id = models.IntegerField(null=True, blank=True, db_index=True)
    external_client_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    # Local client key in the user organization schema; no FK across shared/tenant schemas.
    caregiver_client_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    caregiver_deleted_at = models.DateTimeField(null=True, blank=True)
    # Relationship describes the contact; it grants no consent or signing authority.
    caregiver_relationship = models.CharField(max_length=20, blank=True, default='', choices=[
        ('parent', 'Parent'), ('guardian', 'Guardian'), ('grandparent', 'Grandparent'),
        ('sibling', 'Sibling'), ('other', 'Other'),
    ])
    caregiver_preferred_contact = models.CharField(max_length=10, blank=True, default='', choices=[
        ('email', 'Email'), ('phone', 'Phone'),
    ])
    caregiver_preferred_language = models.CharField(max_length=64, blank=True, default='')
    # Set for native users and TPMS-linked users after login. Privileges
    # (RolePermission) are keyed by this Organization. JWT is still bound to
    # the tenant resolved at login (see accounts.auth.token_tenant_mismatch).
    organization = models.ForeignKey(
        'tenants.Organization',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='users',
    )
    timezone = models.CharField(max_length=64, null=True, blank=True)
    # BCP 47 locale tag (e.g. "en-US"), chosen in Account Settings. Null means
    # "use the app's default" — the UI itself is English-only today, so this
    # only records the preference for later use, it doesn't translate anything yet.
    language = models.CharField(max_length=16, null=True, blank=True)
    avatar = models.ImageField(upload_to=_user_avatar_upload_path, max_length=500, blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, default='', db_default='')
    signature_data = models.TextField(blank=True, default='')
    superadmin_delegated_permissions = models.JSONField(default=dict, db_default={}, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['first_name', 'last_name']

    class Meta:
        app_label = 'accounts'
        constraints = [
            models.CheckConstraint(
                name='caregiver_has_client_link',
                check=(
                    (models.Q(role='caregiver') & (models.Q(external_client_id__isnull=False) | models.Q(caregiver_client_id__isnull=False)))
                    | (~models.Q(role='caregiver') & models.Q(external_client_id__isnull=True, caregiver_client_id__isnull=True))
                ),
            ),
        ]

    @property
    def mfa_enabled(self) -> bool:
        mfa = getattr(self, 'mfa', None)
        return bool(mfa and mfa.is_active)

    @property
    def full_name(self) -> str:
        return f'{self.first_name} {self.last_name}'.strip()

    @property
    def is_caregiver(self) -> bool:
        return self.role == self.Role.CAREGIVER and (self.caregiver_client_id is not None or self.external_client_id is not None)

    @property
    def has_pin(self) -> bool:
        return bool(self.pin_hash)

    def set_pin(self, pin: str) -> None:
        from django.contrib.auth.hashers import make_password
        self.pin_hash = make_password(pin)
        self.pin_length = len(pin)
        self.pin_lock_enabled = True
        self.pin_failed_attempts = 0
        self.pin_locked_until = None

    def save(self, *args, **kwargs):
        # Delegated grants are always a mapping; treat explicit None from any
        # account-provisioning path the same as an omitted value.
        if self.superadmin_delegated_permissions is None:
            self.superadmin_delegated_permissions = {}
        return super().save(*args, **kwargs)

    def check_pin(self, pin: str) -> bool:
        from django.contrib.auth.hashers import check_password
        if not self.pin_hash:
            return False
        return check_password(pin, self.pin_hash)

    def clear_pin(self) -> None:
        self.pin_hash = ''
        self.pin_length = None
        self.pin_lock_enabled = False
        self.pin_failed_attempts = 0
        self.pin_locked_until = None

    def has_role(self, *roles: str) -> bool:
        return self.role in roles

    def __str__(self) -> str:
        return self.email


class APIKey(models.Model):
    """
    Organization-scoped API keys for partner / facility integrations.

    Each key is bound to exactly one Organization and backed by a dedicated
    service ``User`` (role ``admin``), so every ``request.user``-based
    scoping path in the API works unchanged for a keyed request. ``can_write``
    is off by default — a key can only issue GET/HEAD/OPTIONS requests until
    it is explicitly created with write access (see
    ``apps.accounts.auth.APIKeyAuth``). ``external_admin_id`` is copied from
    the creating user so keys minted by a TPMS-linked admin stay scoped to
    that admin's practice (one Organization can front several TPMS practices).

    The raw key is shown once at creation — only its SHA-256 hash is stored.
    """
    name = models.CharField(max_length=100)
    key_prefix = models.CharField(max_length=8, db_index=True)
    key_hash = models.CharField(max_length=64)
    organization = models.ForeignKey(
        'tenants.Organization',
        on_delete=models.CASCADE,
        null=True,
        related_name='api_keys',
    )
    external_admin_id = models.IntegerField(null=True, blank=True, db_index=True)
    service_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        related_name='+',
    )
    can_write = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='api_keys',
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'accounts'

    @classmethod
    def generate(
        cls,
        name: str,
        created_by: User,
        *,
        organization_id: int,
        external_admin_id: int | None = None,
        can_write: bool = False,
        expires_at=None,
    ) -> tuple['APIKey', str]:
        raw_key = f'dcm_{secrets.token_urlsafe(32)}'
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

        service_user = User.objects.create(
            email=f'apikey.{raw_key[4:12]}@service.dcm.local',
            first_name='API Key',
            last_name=name[:100],
            role=User.Role.ADMIN,
            is_active=True,
            organization_id=organization_id,
            external_admin_id=external_admin_id,
        )
        service_user.set_unusable_password()
        service_user.save(update_fields=['password'])

        instance = cls.objects.create(
            name=name,
            key_prefix=raw_key[:8],
            key_hash=key_hash,
            organization_id=organization_id,
            external_admin_id=external_admin_id,
            service_user=service_user,
            can_write=can_write,
            created_by=created_by,
            expires_at=expires_at,
        )
        return instance, raw_key

    @classmethod
    def verify(cls, raw_key: str) -> 'APIKey | None':
        if not raw_key.startswith('dcm_'):
            return None
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        try:
            key = cls.objects.select_related('service_user').get(
                key_prefix=raw_key[:8],
                key_hash=key_hash,
                is_active=True,
            )
        except cls.DoesNotExist:
            return None

        if key.expires_at and key.expires_at < timezone.now():
            return None

        # Throttle the write: one row-write per key per minute at most, not
        # one per request.
        now = timezone.now()
        if key.last_used_at is None or (now - key.last_used_at).total_seconds() > 60:
            key.last_used_at = now
            key.save(update_fields=['last_used_at'])
        return key

    @classmethod
    def org_id_for(cls, raw_key: str) -> int | None:
        """Resolve the owning organization id without verify()'s side effects
        — used by TenantResolverMiddleware to bind the request tenant before
        Ninja auth runs."""
        if not raw_key.startswith('dcm_'):
            return None
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        return (
            cls.objects.filter(
                key_prefix=raw_key[:8],
                key_hash=key_hash,
                is_active=True,
            )
            .values_list('organization_id', flat=True)
            .first()
        )

    def __str__(self) -> str:
        return f'{self.name} ({self.key_prefix}...)'


class PasswordSetLink(models.Model):
    """
    One-time, expiring link an admin generates to let a synced provider set
    their DCM login password, instead of relying on TherapyPMS's /ios/login
    at sign-in time.

    Same shape as APIKey above: the raw token is shown once at generation
    and only its SHA-256 hash is stored. token_prefix speeds up lookup the
    same way APIKey.key_prefix does. Generating a new link for a user
    expires any prior unused link for that user (see generate()) so at most
    one is ever live — the admin screen always shows the single current
    status for a provider, not a history of overlapping invites.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_set_links')
    token_prefix = models.CharField(max_length=8, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'accounts'
        ordering = ['-created_at']

    @classmethod
    def generate(cls, user: User, *, created_by: User, expires_at) -> tuple['PasswordSetLink', str]:
        cls.objects.filter(user=user, used_at__isnull=True, expires_at__gt=timezone.now()).update(
            expires_at=timezone.now()
        )

        raw_token = f'pwl_{secrets.token_urlsafe(32)}'
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        instance = cls.objects.create(
            user=user,
            token_prefix=raw_token[:8],
            token_hash=token_hash,
            created_by=created_by,
            expires_at=expires_at,
        )
        return instance, raw_token

    @classmethod
    def verify(cls, raw_token: str) -> 'PasswordSetLink | None':
        if not raw_token.startswith('pwl_'):
            return None
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        try:
            link = cls.objects.select_related('user').get(
                token_prefix=raw_token[:8],
                token_hash=token_hash,
            )
        except cls.DoesNotExist:
            return None

        if link.used_at is not None or link.expires_at < timezone.now():
            return None
        return link

    def __str__(self) -> str:
        return f'PasswordSetLink for {self.user_id} ({self.token_prefix}...)'


class PasswordResetLink(models.Model):
    """
    One-time, expiring link a user requests for themself after forgetting
    their password — the self-service counterpart to PasswordSetLink above
    (which only an admin can generate, for someone else). Same hash-and-
    prefix storage shape and same "requesting a new one expires any prior
    unused one" behavior; the distinct 'pwr_' token prefix (vs. PasswordSetLink's
    'pwl_') keeps the two kinds of token from ever being interchangeable.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_reset_links')
    token_prefix = models.CharField(max_length=8, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'accounts'
        ordering = ['-created_at']

    @classmethod
    def generate(cls, user: User, *, expires_at) -> tuple['PasswordResetLink', str]:
        cls.objects.filter(user=user, used_at__isnull=True, expires_at__gt=timezone.now()).update(
            expires_at=timezone.now()
        )

        raw_token = f'pwr_{secrets.token_urlsafe(32)}'
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        instance = cls.objects.create(
            user=user,
            token_prefix=raw_token[:8],
            token_hash=token_hash,
            expires_at=expires_at,
        )
        return instance, raw_token

    @classmethod
    def verify(cls, raw_token: str) -> 'PasswordResetLink | None':
        if not raw_token.startswith('pwr_'):
            return None
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        try:
            link = cls.objects.select_related('user').get(
                token_prefix=raw_token[:8],
                token_hash=token_hash,
            )
        except cls.DoesNotExist:
            return None

        if link.used_at is not None or link.expires_at < timezone.now():
            return None
        return link

    def __str__(self) -> str:
        return f'PasswordResetLink for {self.user_id} ({self.token_prefix}...)'


class ImpersonationLog(models.Model):
    """
    Audit record for every superadmin impersonation session.
    One row is created when impersonation starts; ended_at/status are updated
    when it ends. session_id ties the log to the impersonation JWT's 'sid' claim
    so expiry can be detected even if stop-impersonation is never called.
    """
    class Status(models.TextChoices):
        ACTIVE = 'active', 'Active'
        ENDED = 'ended', 'Ended'
        EXPIRED = 'expired', 'Expired'

    admin = models.ForeignKey(
        'accounts.User',
        on_delete=models.PROTECT,
        related_name='impersonation_sessions_initiated',
    )
    target_user = models.ForeignKey(
        'accounts.User',
        on_delete=models.PROTECT,
        related_name='impersonation_sessions_received',
    )
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    session_id = models.CharField(max_length=64, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    reason = models.TextField(blank=True, default='')

    class Meta:
        app_label = 'accounts'
        ordering = ['-started_at']

    def __str__(self) -> str:
        return f'Impersonation by {self.admin_id} of {self.target_user_id} ({self.status})'


class RolePermission(models.Model):
    """
    Facility-scoped permission matrix for a role.

    ``permissions`` is a JSON object like
    {"dashboard": true, "settings_tags_create": false, ...}.

    One row per (organization, role) pair — each Organization (facility /
    tenant) has its own matrix, loaded for the facility the user logged into.
    """
    organization = models.ForeignKey(
        'tenants.Organization',
        on_delete=models.CASCADE,
        related_name='role_permissions',
    )
    role = models.CharField(max_length=20, choices=User.Role.choices)
    permissions = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'accounts'
        unique_together = [('organization', 'role')]

    def __str__(self) -> str:
        return f'{self.organization} / {self.role}'


class UserMFA(models.Model):
    """MFA enrolment for one user — either an authenticator app (TOTP) or a
    code emailed at sign-in time. The TOTP secret is stored encrypted (see
    accounts.mfa); the email method instead stores a hash of the current
    one-time code. A row with is_active=False is a setup that was started
    but never confirmed with a valid code."""
    class Method(models.TextChoices):
        TOTP = 'totp', 'Authenticator app'
        EMAIL = 'email', 'Email'

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='mfa')
    method = models.CharField(max_length=10, choices=Method.choices, default=Method.TOTP)
    secret_encrypted = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=False)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_used_step = models.BigIntegerField(null=True, blank=True)
    otp_code_hash = models.CharField(max_length=64, null=True, blank=True)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_last_sent_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'accounts'

    def __str__(self) -> str:
        return f'MFA for {self.user_id} ({"active" if self.is_active else "pending"})'
