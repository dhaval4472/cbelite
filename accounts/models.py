import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.username_utils import derive_username, normalize_username, username_error


def hash_token(raw_token: str) -> str:
    """Return a stable digest for a one-time link token.

    Only the digest is stored. The raw token travels in the emailed URL and is
    never written to the database, an audit entry or a log line.
    """
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


class UserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email=None, password=None, role='agent', username=None,
                    **extra_fields):
        if role not in {'admin', 'agent'}:
            raise ValueError('Role must be admin or agent.')
        email = self.normalize_email(email).strip().lower() if email else None
        if email == '':
            email = None

        username = normalize_username(username) if username else None
        if role == 'agent':
            if not username:
                if not email:
                    raise ValueError('A username is required for an agent account.')
                used = set(
                    self.model.objects.exclude(username__isnull=True).values_list(
                        'username', flat=True,
                    )
                )
                username = derive_username(email, None, used)
            error = username_error(username)
            if error:
                raise ValueError(error)
        else:
            if not email:
                raise ValueError('An email address is required for an administrator.')
            username = None

        user = self.model(
            email=email, role=role, username=username, **extra_fields,
        )
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        return self.create_user(email, password, role='admin', **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    ROLE_CHOICES = [('admin', 'Admin'), ('agent', 'Agent')]

    # Agents use username + password. Email is optional until the agent adds
    # and verifies one; administrators keep email as their login identifier.
    username = models.CharField(
        max_length=30, null=True, blank=True,
        help_text='Agent sign-in username. Administrators sign in with email.',
    )
    email = models.EmailField('email address', unique=True, null=True, blank=True)
    email_verified_at = models.DateTimeField(
        null=True, blank=True,
        help_text='Set when the agent (or an admin-initiated change) verifies the address.',
    )
    # Names live on the account so admins (who have no AgentProfile) can show a
    # real name too. Agent accounts are backfilled from their profile.
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='agent')
    DESIGNATION_CHOICES = [
        ('', 'Default role label'),
        ('administrator', 'Administrator'),
        ('broker', 'Broker'),
        ('agent', 'Agent'),
    ]
    designation = models.CharField(
        max_length=20, choices=DESIGNATION_CHOICES, blank=True, default='',
        help_text='Business designation: Broker can manage administrators and settings; Administrator has ordinary office access.',
    )
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)

    objects = UserManager()
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower('email'),
                condition=Q(email__isnull=False) & ~Q(email=''),
                name='uniq_user_email_case_insensitive',
            ),
            models.UniqueConstraint(
                models.functions.Lower('username'),
                condition=Q(username__isnull=False) & ~Q(username=''),
                name='uniq_user_username_case_insensitive',
            ),
        ]

    def __str__(self):
        return self.email or self.username or f'User {self.pk or "new"}'

    @property
    def email_verified(self):
        return bool(self.email and self.email_verified_at)

    def can_reset_password_by_email(self):
        return self.role == 'agent' and self.email_verified

    def login_identifier_label(self):
        if self.role == 'admin':
            return self.email
        return self.username or self.email or f'User {self.pk}'

    @property
    def role_label(self):
        """Human label for the sidebar and messages."""
        return 'Administrator' if self.role == 'admin' else 'Agent'

    @property
    def designation_label(self):
        """Configured designation without creating a second permission system."""
        if self.designation == 'broker' and self.role == 'admin':
            return 'Broker'
        if self.role == 'agent':
            return 'Agent'
        if self.designation == 'administrator':
            return 'Administrator'
        return self.role_label

    def get_full_name(self):
        # The agent profile stays the source of truth for agents so editing it
        # can never leave a stale name on the account. Admins have no profile,
        # so their account fields are used instead.
        if self.role == 'agent':
            profile = getattr(self, 'agent_profile', None)
            if profile:
                name = f'{profile.first_name} {profile.last_name}'.strip()
                if name:
                    return name
        name = f'{self.first_name} {self.last_name}'.strip()
        if name:
            return name
        # Never fall back to the email for an admin; the sidebar shows the role
        # underneath, so "Administrator" is a readable name until one is set.
        if self.role == 'admin':
            return 'Administrator'
        return self.username or self.email or f'Agent {self.pk or ""}'.strip()

    def get_short_name(self):
        if self.role == 'agent':
            profile = getattr(self, 'agent_profile', None)
            if profile and profile.first_name:
                return profile.first_name
        if self.first_name:
            return self.first_name
        if self.role == 'admin':
            return 'Admin'
        return self.username or (self.email.split('@')[0] if self.email else 'Agent')


class LoginAttempt(models.Model):
    """Minimal DB-backed login throttling suitable for SQLite pilot use."""

    email = models.EmailField()
    ip_address = models.CharField(max_length=64, blank=True)
    succeeded = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['email', 'created_at'])]

    @classmethod
    def prune(cls, cutoff):
        cls.objects.filter(created_at__lt=cutoff).delete()


class AgentInvite(models.Model):
    """A one-time "set your password" link for an agent account.

    The raw token is only ever sent by email. A SHA-256 digest is stored so a
    database read cannot be turned into a working link. Invites are explicitly
    revoked when an administrator resets a password, changes the login email or
    closes the account.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='agent_invites',
    )
    email = models.EmailField(help_text='Login email at the time the invite was sent.')
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    expired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['user', 'created_at'])]

    def __str__(self):
        return f'Invite for {self.email} ({self.status})'

    @property
    def status(self):
        if self.used_at:
            return 'used'
        if self.revoked_at:
            return 'revoked'
        if self.expired_at or self.expires_at <= timezone.now():
            return 'expired'
        return 'pending'

    @property
    def is_usable(self):
        return (
            self.used_at is None and self.revoked_at is None
            and self.expired_at is None and self.expires_at > timezone.now()
        )

    def matches(self, raw_token: str) -> bool:
        return bool(raw_token) and secrets.compare_digest(
            self.token_hash, hash_token(raw_token),
        )

    @classmethod
    def issue(cls, user, actor=None, ttl_hours=None):
        """Create an invite and return ``(invite, raw_token)``.

        The caller emails the raw token. Any existing pending invite is revoked
        by the shared service helper so two links are never live at once.
        """
        from django.conf import settings as django_settings

        hours = ttl_hours or django_settings.AGENT_INVITE_TIMEOUT_HOURS
        raw_token = secrets.token_urlsafe(32)
        invite = cls.objects.create(
            user=user,
            email=user.email,
            token_hash=hash_token(raw_token),
            created_by=actor,
            last_sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=hours),
        )
        return invite, raw_token

    def mark_used(self):
        self.used_at = timezone.now()
        self.save(update_fields=['used_at'])

    def mark_expired(self):
        if self.expired_at is not None:
            return False
        self.expired_at = timezone.now()
        self.save(update_fields=['expired_at'])
        return True

    def revoke(self):
        if self.revoked_at is None and self.used_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=['revoked_at'])


class EmailChangeRequest(models.Model):
    """An administrator-initiated login-email change awaiting verification.

    ``User.email`` is not touched until the link sent to the new address is
    opened and confirmed. The old address stays usable in the meantime.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='email_change_requests',
    )
    old_email = models.EmailField(blank=True)
    new_email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    expired_at = models.DateTimeField(null=True, blank=True)
    last_sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['user', 'created_at'])]

    def __str__(self):
        return f'{self.old_email} → {self.new_email} ({self.status})'

    @property
    def status(self):
        if self.verified_at:
            return 'verified'
        if self.cancelled_at:
            return 'cancelled'
        if self.expired_at or self.expires_at <= timezone.now():
            return 'expired'
        return 'pending'

    @property
    def is_usable(self):
        return (
            self.verified_at is None and self.cancelled_at is None
            and self.expired_at is None and self.expires_at > timezone.now()
        )

    def matches(self, raw_token: str) -> bool:
        return bool(raw_token) and secrets.compare_digest(
            self.token_hash, hash_token(raw_token),
        )

    @classmethod
    def issue(cls, user, new_email, actor=None, ttl_hours=None):
        from django.conf import settings as django_settings

        hours = ttl_hours or django_settings.AGENT_EMAIL_CHANGE_TIMEOUT_HOURS
        raw_token = secrets.token_urlsafe(32)
        request = cls.objects.create(
            user=user,
            old_email=user.email or '',
            new_email=new_email.strip().lower(),
            token_hash=hash_token(raw_token),
            created_by=actor,
            expires_at=timezone.now() + timedelta(hours=hours),
            last_sent_at=timezone.now(),
        )
        return request, raw_token

    def mark_verified(self):
        self.verified_at = timezone.now()
        self.save(update_fields=['verified_at'])

    def mark_expired(self):
        if self.expired_at is not None:
            return False
        self.expired_at = timezone.now()
        self.save(update_fields=['expired_at'])
        return True

    def cancel(self):
        if self.cancelled_at is None and self.verified_at is None:
            self.cancelled_at = timezone.now()
            self.save(update_fields=['cancelled_at'])


class PasswordResetRequest(models.Model):
    """Rate-limit record for unauthenticated password-reset requests."""

    email_hash = models.CharField(max_length=64)
    ip_address = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['email_hash', 'created_at'])]

    @classmethod
    def prune(cls, cutoff):
        cls.objects.filter(created_at__lt=cutoff).delete()
