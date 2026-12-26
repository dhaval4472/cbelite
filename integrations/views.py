"""Per-agent Google OAuth, read-only calendar display and connection settings."""
import logging
import secrets
from datetime import timezone as dt_timezone, timedelta

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.models import AuditLog
from integrations import google_api, services
from integrations.models import CalendarConnection

logger = logging.getLogger(__name__)

_GOOGLE_OAUTH_SESSION_KEYS = (
    'google_oauth_state',
    'google_oauth_redirect_uri',
    'google_oauth_code_verifier',
)


def _clear_google_oauth_session(request):
    for key in _GOOGLE_OAUTH_SESSION_KEYS:
        request.session.pop(key, None)


def _oauth_failure_summary(exc):
    """Return a diagnostic string without codes, tokens, verifier or secrets."""
    parts = [type(exc).__name__]
    error = str(getattr(exc, 'error', '') or '').strip()
    if error:
        parts.append(f'error={error[:80]}')
    status = (
        getattr(exc, 'status_code', None)
        or getattr(getattr(exc, 'response', None), 'status_code', None)
    )
    if status:
        parts.append(f'status={status}')
    description = str(getattr(exc, 'description', '') or '').strip()
    if description:
        parts.append(f'description={description[:200]}')
    return '; '.join(parts)


def _agent_required(request):
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    return None


def _connection(request):
    return getattr(request.user, 'calendar_connection', None)


def google_status(request):
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    return render(request, 'integrations/google_status.html', {
        'connection': connection,
        'configured': google_api.google_configured(),
        'scopes': google_api.SCOPES,
    })


def google_connect(request):
    response = _agent_required(request)
    if response:
        return response
    if not google_api.google_configured():
        messages.error(
            request,
            'Google is not configured yet. Add GOOGLE_OAUTH_CLIENT_ID and '
            'GOOGLE_OAUTH_CLIENT_SECRET to the environment.',
        )
        return redirect('google_status')
    redirect_uri = settings.GOOGLE_OAUTH_REDIRECT_URI or request.build_absolute_uri(
        reverse('google_callback'),
    )
    _clear_google_oauth_session(request)
    try:
        flow = google_api.build_flow(redirect_uri)
        auth_url, state = flow.authorization_url(
            access_type='offline',
            include_granted_scopes='true',
            prompt='consent',
        )
    except Exception as exc:
        logger.warning(
            'Google OAuth start failed: %s', _oauth_failure_summary(exc),
        )
        messages.error(
            request,
            'Google could not start the connection. Check the Google configuration and try again.',
        )
        return redirect('google_status')
    request.session['google_oauth_state'] = state
    request.session['google_oauth_redirect_uri'] = redirect_uri
    # google-auth-oauthlib sends a PKCE code_challenge; the verifier must be
    # restored on the callback Flow so Google can complete the token exchange.
    request.session['google_oauth_code_verifier'] = (
        getattr(flow, 'code_verifier', '') or ''
    )
    return redirect(auth_url)


def google_callback(request):
    response = _agent_required(request)
    if response:
        return response
    if request.GET.get('error'):
        _clear_google_oauth_session(request)
        messages.error(
            request, 'Google sign-in was cancelled or denied. Nothing was changed.',
        )
        return redirect('google_status')

    state = request.GET.get('state') or ''
    expected = request.session.pop('google_oauth_state', '')
    redirect_uri = request.session.pop('google_oauth_redirect_uri', '')
    code_verifier = request.session.pop('google_oauth_code_verifier', '')
    if not state or not expected or not secrets.compare_digest(state, expected) or not redirect_uri:
        _clear_google_oauth_session(request)
        messages.error(
            request,
            'The Google connection request could not be verified. Please try again.',
        )
        return redirect('google_status')

    code = request.GET.get('code') or ''
    if not code:
        messages.error(request, 'Google did not return an authorization code.')
        return redirect('google_status')

    try:
        flow = google_api.build_flow(
            redirect_uri, state=state, code_verifier=code_verifier or None,
        )
        flow.fetch_token(code=code)
        credentials = flow.credentials
        google_email = ''
        try:
            google_email = google_api.userinfo_email(credentials)
        except Exception:
            pass
    except Exception as exc:
        logger.warning(
            'Google OAuth callback failed: %s', _oauth_failure_summary(exc),
        )
        messages.error(
            request,
            'Google could not be connected. Please try again or contact your administrator.',
        )
        return redirect('google_status')

    connection, _ = CalendarConnection.objects.get_or_create(user=request.user)
    existing_refresh = connection.get_refresh_token()
    refresh_token = credentials.refresh_token or existing_refresh
    if not refresh_token:
        connection.mark_error(
            'Google did not return a refresh token. Reconnect and grant offline access.'
        )
        messages.error(
            request,
            'Google did not return a long-lived token. Reconnect and allow offline access.',
        )
        return redirect('google_status')

    expiry = getattr(credentials, 'expiry', None)
    if expiry is not None and timezone.is_naive(expiry):
        expiry = expiry.replace(tzinfo=dt_timezone.utc)
    connection.set_refresh_token(refresh_token)
    connection.set_access_token(credentials.token, expiry)
    connection.scopes = ' '.join(credentials.scopes or google_api.SCOPES)
    connection.google_account_email = google_email
    connection.calendar_id = connection.calendar_id or settings.GOOGLE_CALENDAR_ID
    connection.status = 'connected'
    connection.last_error = ''
    connection.connected_at = timezone.now()
    connection.save()
    AuditLog.record(
        request.user, 'Google account connected', 'CalendarConnection', connection.pk,
        'Google OAuth connected; tokens were encrypted and not recorded. Optional Calendar event writes are used only after explicit agent confirmation.',
    )
    messages.success(
        request,
        'Google is connected. You can view your own calendar, review Google Contacts imports, '
        'and opt in to explicit calendar actions when event write access is granted.',
    )
    return redirect('google_status')


@require_POST
def google_disconnect(request):
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    if connection is None:
        messages.info(request, 'There is no Google connection to remove.')
        return redirect('google_status')
    services.disconnect_google_for_user(request.user)
    AuditLog.record(
        request.user, 'Google account disconnected', 'CalendarConnection', connection.pk,
        'Google OAuth tokens cleared; no tokens were recorded. Portal files were not changed.',
    )
    messages.success(
        request,
        'Google is disconnected. Your portal files, contacts and reminders are unchanged.',
    )
    return redirect('google_status')


def calendar_events(request):
    """Read-only display of the connected agent's own Google Calendar.

    Events are fetched from Google when this page is opened and rendered
    directly; no Google event data is stored locally and no edits are pushed.
    """
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    events = []
    calendar_error = ''
    if connection and connection.is_connected and connection.has_calendar_scope:
        start = timezone.now() - timedelta(days=7)
        end = timezone.now() + timedelta(days=60)
        try:
            events = services.fetch_calendar_events_for_display(
                connection, start=start, end=end,
            )
        except Exception:
            # Never expose credentials; keep a readable message for the page.
            connection.mark_error('Google Calendar could not be loaded. Reconnect or try again.')
            calendar_error = 'Google Calendar could not be loaded right now. Reconnect or try again later.'
            AuditLog.record(
                request.user, 'Google calendar view failed', 'CalendarConnection',
                connection.pk,
                'Read-only Google Calendar fetch failed; no tokens were recorded.',
            )
    elif connection and connection.is_connected and not connection.has_calendar_scope:
        calendar_error = 'Reconnect Google to grant read-only Calendar access.'
    from agents.reminders import EVENT_CONDITION, file_date_events

    profile = getattr(request.user, 'agent_profile', None)
    today = timezone.localdate()
    file_dates = [
        event for event in file_date_events(profile)
        if event['date'] >= today or event['kind'] == EVENT_CONDITION
    ] if profile else []
    return render(request, 'integrations/calendar.html', {
        'file_dates': file_dates,
        'connection': connection,
        'configured': google_api.google_configured(),
        'events': events,
        'calendar_error': calendar_error,
        'today': timezone.localdate(),
    })
