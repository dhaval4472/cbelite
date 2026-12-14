"""Per-agent Google OAuth, calendar and conflict review views."""
import secrets
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.models import AuditLog
from integrations import google_api, services
from integrations.forms import CalendarEventForm
from integrations.models import CalendarConflict, CalendarEventLink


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
    conflicts = CalendarConflict.objects.filter(
        user=request.user, reviewed_at__isnull=True,
    ).select_related('event')[:20] if connection else []
    events = CalendarEventLink.objects.filter(
        user=request.user, start__gte=timezone.now() - timezone.timedelta(days=1),
    ).order_by('start', 'pk')[:12]
    return render(request, 'integrations/google_status.html', {
        'connection': connection,
        'configured': google_api.google_configured(),
        'conflicts': conflicts,
        'events': events,
        'scopes': google_api.SCOPES,
    })


def google_connect(request):
    response = _agent_required(request)
    if response:
        return response
    if not google_api.google_configured():
        messages.error(
            request,
            'Google sync is not configured yet. Add GOOGLE_OAUTH_CLIENT_ID and '
            'GOOGLE_OAUTH_CLIENT_SECRET to the environment.',
        )
        return redirect('google_status')
    redirect_uri = settings.GOOGLE_OAUTH_REDIRECT_URI or request.build_absolute_uri(
        reverse('google_callback'),
    )
    try:
        flow = google_api.build_flow(redirect_uri)
        auth_url, state = flow.authorization_url(
            access_type='offline',
            include_granted_scopes='true',
            prompt='consent',
        )
    except Exception as error:
        messages.error(request, f'Google could not start the connection: {error}')
        return redirect('google_status')
    request.session['google_oauth_state'] = state
    request.session['google_oauth_redirect_uri'] = redirect_uri
    return redirect(auth_url)


def google_callback(request):
    response = _agent_required(request)
    if response:
        return response
    if request.GET.get('error'):
        messages.error(
            request, 'Google sign-in was cancelled or denied. Nothing was changed.',
        )
        return redirect('google_status')

    state = request.GET.get('state') or ''
    expected = request.session.pop('google_oauth_state', '')
    redirect_uri = request.session.pop('google_oauth_redirect_uri', '')
    if not state or not expected or not secrets.compare_digest(state, expected) or not redirect_uri:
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
        flow = google_api.build_flow(redirect_uri, state=state)
        flow.fetch_token(code=code)
        credentials = flow.credentials
        google_email = ''
        try:
            google_email = google_api.userinfo_email(credentials)
        except Exception:
            pass
    except Exception as error:
        messages.error(request, f'Google could not be connected: {error}')
        return redirect('google_status')

    connection, _ = _calendar_connection_for(request.user)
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
        'Google OAuth connected; tokens are encrypted and were not recorded. '
        'Login email was not changed.',
    )
    messages.success(
        request,
        'Google Calendar and Contacts are connected. Run a sync to import contacts '
        'and reconcile your calendar.',
    )
    return redirect('google_status')


def _calendar_connection_for(user):
    from integrations.models import CalendarConnection

    return CalendarConnection.objects.get_or_create(user=user)


@require_POST
def google_disconnect(request):
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    if connection is None:
        messages.info(request, 'There is no Google connection to remove.')
        return redirect('google_status')
    conflicts = CalendarConflict.objects.filter(connection=connection).count()
    events = CalendarEventLink.objects.filter(connection=connection).count()
    CalendarConflict.objects.filter(connection=connection).delete()
    CalendarEventLink.objects.filter(connection=connection).delete()
    connection.clear_tokens()
    connection.status = 'disconnected'
    connection.google_account_email = ''
    connection.last_error = ''
    connection.save()
    AuditLog.record(
        request.user, 'Google account disconnected', 'CalendarConnection', connection.pk,
        f'Disconnected and removed {events} local calendar link(s) and '
        f'{conflicts} conflict record(s); no tokens were recorded.',
    )
    messages.success(
        request,
        'Google is disconnected. Local copies of connected events and conflicts '
        'were removed. Your portal files were not changed.',
    )
    return redirect('google_status')


@require_POST
def google_sync_now(request):
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    if connection is None or not connection.is_connected:
        messages.error(request, 'Connect Google before running a sync.')
        return redirect('google_status')
    last_sync = max(
        (value for value in (
            connection.last_contacts_sync_at, connection.last_calendar_sync_at,
        ) if value is not None),
        default=None,
    )
    if last_sync is not None:
        elapsed = (timezone.now() - last_sync).total_seconds()
        if elapsed < settings.GOOGLE_SYNC_MIN_INTERVAL_SECONDS:
            messages.info(
                request,
                'A Google sync ran moments ago. Please wait a few seconds before '
                'running another one.',
            )
            return redirect('google_status')
    results = services.sync_connection(connection)
    if results['errors']:
        for error in results['errors']:
            messages.error(request, error)
        AuditLog.record(
            request.user, 'Google sync failed', 'CalendarConnection', connection.pk,
            'Sync reported an error; tokens and private event content were not recorded.',
        )
    else:
        summary = []
        if results['contacts']:
            summary.append(
                f"contacts {results['contacts']['created']} new / "
                f"{results['contacts']['updated']} updated"
            )
        if results['calendar']:
            calendar = results['calendar']
            summary.append(
                f"calendar {calendar['imported']} imported / "
                f"{calendar['created']} created / {calendar['updated']} updated / "
                f"{calendar['conflicts']} conflict(s)"
            )
        messages.success(
            request,
            'Google sync finished' + (': ' + '; '.join(summary) if summary else '.'),
        )
        AuditLog.record(
            request.user, 'Google sync completed', 'CalendarConnection', connection.pk,
            'Calendar and contact sync completed; tokens and private content were not recorded.',
        )
    return redirect('google_status')


def calendar_events(request):
    response = _agent_required(request)
    if response:
        return response
    connection = _connection(request)
    events = CalendarEventLink.objects.filter(user=request.user).order_by(
        'start', 'pk',
    )[:200]
    return render(request, 'integrations/calendar.html', {
        'events': events,
        'connection': connection,
        'today': timezone.localdate(),
    })


def _owned_event(request, pk):
    return get_object_or_404(
        CalendarEventLink,
        pk=pk,
        user=request.user,
        local_kind='google_event',
        status='confirmed',
    )


def calendar_event_edit(request, pk):
    response = _agent_required(request)
    if response:
        return response
    event = _owned_event(request, pk)
    form = CalendarEventForm(request.POST or None, instance=event)
    if request.method == 'POST' and form.is_valid():
        saved = form.save(commit=False)
        saved.last_local_edit_at = timezone.now()
        saved.save()
        AuditLog.record(
            request.user, 'Calendar event updated in portal', 'CalendarEventLink', saved.pk,
            'Private calendar event edited; title and notes were not recorded.',
        )
        messages.success(
            request,
            'Event saved. The next Google sync will push this portal version.',
        )
        return redirect('calendar_events')
    return render(request, 'integrations/event_form.html', {
        'form': form,
        'event': event,
    })


@require_POST
def calendar_event_cancel(request, pk):
    response = _agent_required(request)
    if response:
        return response
    event = _owned_event(request, pk)
    try:
        services.cancel_google_event(event)
    except Exception as error:
        messages.error(
            request,
            'The event was marked cancelled locally, but Google could not be '
            f'updated yet: {error}',
        )
    else:
        messages.success(request, 'Event cancelled. Google will not recreate it silently.')
    AuditLog.record(
        request.user, 'Calendar event cancelled in portal', 'CalendarEventLink', event.pk,
        'Private calendar event cancelled; title and notes were not recorded.',
    )
    return redirect('calendar_events')


@require_POST
def conflict_review(request, pk):
    response = _agent_required(request)
    if response:
        return response
    conflict = get_object_or_404(
        CalendarConflict, pk=pk, user=request.user, reviewed_at__isnull=True,
    )
    conflict.reviewed_at = timezone.now()
    conflict.reviewed_by = request.user
    conflict.save(update_fields=['reviewed_at', 'reviewed_by'])
    AuditLog.record(
        request.user, 'Calendar conflict reviewed', 'CalendarConflict', conflict.pk,
        'Portal-wins conflict marked reviewed; private event content was not recorded.',
    )
    messages.success(request, 'Conflict marked reviewed. The portal version remains in place.')
    return redirect('google_status')
