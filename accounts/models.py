from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone


class UserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email, password=None, role='agent', **extra_fields):
        if not email:
            raise ValueError('An email address is required.')
        if role not in {'admin', 'agent'}:
            raise ValueError('Role must be admin or agent.')
        email = self.normalize_email(email).strip().lower()
        user = self.model(email=email, role=role, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        return self.create_user(email, password, role='admin', **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    ROLE_CHOICES = [('admin', 'Admin'), ('agent', 'Agent')]

    email = models.EmailField('email address', unique=True)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='agent')
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(default=timezone.now)

    objects = UserManager()
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower('email'), name='uniq_user_email_case_insensitive'
            ),
        ]

    def __str__(self):
        return self.email

    def get_full_name(self):
        profile = getattr(self, 'agent_profile', None)
        if profile:
            return f'{profile.first_name} {profile.last_name}'.strip()
        return self.email

    def get_short_name(self):
        profile = getattr(self, 'agent_profile', None)
        return profile.first_name if profile else self.email.split('@')[0]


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
