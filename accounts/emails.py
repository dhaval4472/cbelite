"""Outbound account emails.

Every sender returns the number of messages sent and never lets a mail failure
roll back database work. Callers show a warning and keep the invite so an
administrator can resend it.
"""
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from accounts.tokens import (
    absolute_url, agent_invite_path, email_change_path, password_reset_path,
)


def _display_name(user):
    profile = getattr(user, 'agent_profile', None)
    if profile is not None and profile.full_name:
        return profile.full_name
    return user.get_full_name() or user.email


def send_message(subject, template_base, context, to):
    """Render a text body and optional HTML alternative."""
    body = render_to_string(f'emails/{template_base}.txt', context)
    message = EmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[to],
    )
    try:
        html = render_to_string(f'emails/{template_base}.html', context)
    except Exception:
        html = ''
    if html:
        message.attach_alternative(html, 'text/html')
    message.send(fail_silently=False)
    return 1


def send_agent_invite(invite, raw_token, request=None):
    user = invite.user
    url = absolute_url(request, agent_invite_path(user, raw_token))
    return send_message(
        subject='Set your CB Elite portal password',
        template_base='agent_invite',
        to=invite.email,
        context={
            'agent_name': _display_name(user),
            'email': invite.email,
            'url': url,
            'expires_at': invite.expires_at,
            'brokerage_name': 'CB Elite Brokerage',
        },
    )


def send_password_reset(user, token, request=None):
    url = absolute_url(request, password_reset_path(user, token))
    return send_message(
        subject='Reset your CB Elite portal password',
        template_base='password_reset',
        to=user.email,
        context={
            'agent_name': _display_name(user),
            'email': user.email,
            'url': url,
            'timeout_hours': max(1, settings.PASSWORD_RESET_TIMEOUT // 3600),
            'brokerage_name': 'CB Elite Brokerage',
        },
    )


def send_email_change_verification(change_request, raw_token, request=None):
    url = absolute_url(request, email_change_path(change_request, raw_token))
    return send_message(
        subject='Verify your new CB Elite login email',
        template_base='email_change_verification',
        to=change_request.new_email,
        context={
            'agent_name': _display_name(change_request.user),
            'old_email': change_request.old_email,
            'new_email': change_request.new_email,
            'url': url,
            'expires_at': change_request.expires_at,
            'brokerage_name': 'CB Elite Brokerage',
        },
    )


def send_email_change_notice(change_request, request=None):
    """Tell the old address that a change was requested and verified.

    This is a security notice only; it contains no link that can approve the
    change.
    """
    return send_message(
        subject='Your CB Elite login email was changed',
        template_base='email_change_notice',
        to=change_request.old_email,
        context={
            'agent_name': _display_name(change_request.user),
            'old_email': change_request.old_email,
            'new_email': change_request.new_email,
            'brokerage_name': 'CB Elite Brokerage',
        },
    )
