"""One-time tokens and absolute links for account emails."""
from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator, default_token_generator
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode


class EmailVerificationTokenGenerator(PasswordResetTokenGenerator):
    """Expiring single-use token bound to the email address and password."""

    key_salt = 'accounts.email_verification.v1'

    @property
    def reset_timeout(self):
        return settings.EMAIL_VERIFICATION_TIMEOUT_HOURS * 3600

    def _make_hash_value(self, user, timestamp):
        return (
            f'{user.pk}{user.password}{timestamp}'
            f'{user.email or ""}{user.email_verified_at or ""}'
        )


email_verification_token_generator = EmailVerificationTokenGenerator()


def encode_uid(user) -> str:
    return urlsafe_base64_encode(force_bytes(user.pk))


def decode_uid(value):
    try:
        return force_str(urlsafe_base64_decode(value))
    except (TypeError, ValueError, OverflowError):
        return ''


def password_reset_token(user) -> str:
    return default_token_generator.make_token(user)


def password_reset_token_valid(user, token: str) -> bool:
    return bool(token) and default_token_generator.check_token(user, token)


def email_verification_token(user) -> str:
    return email_verification_token_generator.make_token(user)


def email_verification_token_valid(user, token: str) -> bool:
    return bool(token) and email_verification_token_generator.check_token(user, token)


def absolute_url(request, path: str) -> str:
    """Build an absolute link for an email.

    A request gives the real host; management commands fall back to
    ``PORTAL_BASE_URL`` so links still work outside a web request.
    """
    if request is not None:
        return request.build_absolute_uri(path)
    return f'{settings.PORTAL_BASE_URL}{path}'


def agent_invite_path(user, raw_token: str) -> str:
    return reverse('agent_invite_accept', kwargs={
        'uidb64': encode_uid(user), 'token': raw_token,
    })


def password_reset_path(user, token: str) -> str:
    return reverse('agent_password_reset_confirm', kwargs={
        'uidb64': encode_uid(user), 'token': token,
    })


def email_change_path(change_request, raw_token: str) -> str:
    return reverse('agent_email_change_confirm', kwargs={
        'uidb64': encode_uid(change_request.user), 'token': raw_token,
    })


def email_verification_path(user, token: str) -> str:
    return reverse('agent_email_verify', kwargs={
        'uidb64': encode_uid(user), 'token': token,
    })
