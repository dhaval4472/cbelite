"""Login throttling without external services (SQLite-friendly)."""
import hashlib

from django.conf import settings
from django.utils import timezone
from datetime import timedelta

from accounts.models import LoginAttempt


def _hashed_email(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode('utf-8')).hexdigest()


def _window_start():
    return timezone.now() - timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)


def is_locked(email: str) -> bool:
    failures = LoginAttempt.objects.filter(
        email=_hashed_email(email), succeeded=False, created_at__gte=_window_start()
    ).count()
    return failures >= settings.LOGIN_FAILURE_LIMIT


def record_failure(request, email: str):
    LoginAttempt.objects.create(
        email=_hashed_email(email),
        ip_address=request.META.get('REMOTE_ADDR', '')[:64],
        succeeded=False,
    )
    LoginAttempt.prune(_window_start() - timedelta(hours=1))


def clear_failures(email: str):
    LoginAttempt.objects.filter(email=_hashed_email(email), succeeded=False).delete()
