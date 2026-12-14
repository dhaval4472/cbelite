"""Thin wrappers around the official Google API client libraries.

All network access lives here so the sync services can be tested with fake
service objects. Configure credentials in the environment; never commit them.
"""
from datetime import timezone as dt_timezone

from django.conf import settings
from django.utils import timezone

SCOPES = [
    'openid',
    'https://www.googleapis.com/auth/userinfo.email',
    'https://www.googleapis.com/auth/contacts.readonly',
    'https://www.googleapis.com/auth/contacts.other.readonly',
    'https://www.googleapis.com/auth/calendar.events',
]


class GoogleNotConfigured(Exception):
    """Raised when OAuth credentials are missing or unusable."""


class SyncTokenExpired(Exception):
    """Google rejected an incremental sync token; a full sync is required."""


def google_configured() -> bool:
    return bool(
        settings.GOOGLE_OAUTH_CLIENT_ID
        and settings.GOOGLE_OAUTH_CLIENT_SECRET
    )


def _client_config(redirect_uri):
    if not google_configured():
        raise GoogleNotConfigured(
            'Google OAuth is not configured. Set GOOGLE_OAUTH_CLIENT_ID and '
            'GOOGLE_OAUTH_CLIENT_SECRET in the environment.'
        )
    return {
        'web': {
            'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
            'client_secret': settings.GOOGLE_OAUTH_CLIENT_SECRET,
            'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
            'token_uri': 'https://oauth2.googleapis.com/token',
            'redirect_uris': [redirect_uri],
        },
    }


def build_flow(redirect_uri, state=None):
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as error:
        raise GoogleNotConfigured(
            'The Google client libraries are not installed. Install requirements.txt.'
        ) from error
    return Flow.from_client_config(
        _client_config(redirect_uri),
        scopes=SCOPES,
        redirect_uri=redirect_uri,
        state=state,
    )


def credentials_for(connection):
    """Build credentials and refresh the access token when needed."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError as error:
        raise GoogleNotConfigured(
            'The Google client libraries are not installed. Install requirements.txt.'
        ) from error

    refresh_token = connection.get_refresh_token()
    if not refresh_token:
        raise GoogleNotConfigured('Reconnect the Google account to continue.')
    credentials = Credentials(
        token=connection.get_access_token() or None,
        refresh_token=refresh_token,
        token_uri='https://oauth2.googleapis.com/token',
        client_id=settings.GOOGLE_OAUTH_CLIENT_ID,
        client_secret=settings.GOOGLE_OAUTH_CLIENT_SECRET,
        scopes=connection.scope_list or SCOPES,
    )
    if not credentials.valid:
        credentials.refresh(Request())
        _persist_access_token(connection, credentials)
    return credentials


def _persist_access_token(connection, credentials):
    if not credentials.token:
        return
    expiry = getattr(credentials, 'expiry', None)
    if expiry is not None and timezone.is_naive(expiry):
        expiry = expiry.replace(tzinfo=dt_timezone.utc)
    connection.set_access_token(credentials.token, expiry)
    connection.save(update_fields=[
        'encrypted_access_token', 'access_token_expires_at', 'updated_at',
    ])


def _build(service_name, version, credentials):
    try:
        from googleapiclient.discovery import build
    except ImportError as error:
        raise GoogleNotConfigured(
            'The Google API client library is not installed. Install requirements.txt.'
        ) from error
    return build(
        service_name, version, credentials=credentials, cache_discovery=False,
    )


def calendar_service(credentials):
    return _build('calendar', 'v3', credentials)


def userinfo_email(credentials):
    service = _build('oauth2', 'v2', credentials)
    info = service.userinfo().get().execute()
    return (info.get('email') or '').strip().lower()


def _google_error_status(error):
    response = getattr(error, 'resp', None)
    return getattr(response, 'status', None)


def fetch_google_contacts(credentials, sync_token=''):
    """Return ``(people, next_sync_token)`` from the People API."""
    from googleapiclient.errors import HttpError

    service = _build('people', 'v1', credentials)
    params = {
        'resourceName': 'people/me',
        'pageSize': 1000,
        'personFields': (
            'names,emailAddresses,phoneNumbers,birthdays,addresses,organizations,metadata'
        ),
        'requestSyncToken': True,
    }
    if sync_token:
        params['syncToken'] = sync_token
    people = []
    next_token = ''
    while True:
        try:
            result = service.people().connections().list(**params).execute()
        except HttpError as error:
            if _google_error_status(error) == 410:
                raise SyncTokenExpired('Google Contacts sync token expired.') from error
            raise
        people.extend(result.get('connections', []) or [])
        page_token = result.get('nextPageToken')
        if page_token:
            params['pageToken'] = page_token
            continue
        next_token = result.get('nextSyncToken', '') or ''
        break
    return people, next_token


def fetch_google_events(credentials, calendar_id='primary', sync_token=''):
    """Return ``(events, next_sync_token)`` from Google Calendar."""
    from googleapiclient.errors import HttpError

    service = _build('calendar', 'v3', credentials)
    params = {
        'calendarId': calendar_id or 'primary',
        'maxResults': 2500,
        'singleEvents': True,
        'showDeleted': True,
    }
    if sync_token:
        params['syncToken'] = sync_token
    events = []
    next_token = ''
    while True:
        try:
            result = service.events().list(**params).execute()
        except HttpError as error:
            if _google_error_status(error) == 410:
                raise SyncTokenExpired('Google Calendar sync token expired.') from error
            raise
        events.extend(result.get('items', []) or [])
        page_token = result.get('nextPageToken')
        if page_token:
            params['pageToken'] = page_token
            continue
        next_token = result.get('nextSyncToken', '') or ''
        break
    return events, next_token


def workspace_directory_users():
    """Optional Workspace directory read via a delegated service account."""
    if not (
        settings.GOOGLE_WORKSPACE_SERVICE_ACCOUNT_FILE
        and settings.GOOGLE_WORKSPACE_ADMIN_EMAIL
    ):
        raise GoogleNotConfigured(
            'Workspace directory sync is not configured. It needs a service '
            'account with domain-wide delegation and a Workspace administrator email.'
        )
    try:
        from google.oauth2 import service_account
    except ImportError as error:
        raise GoogleNotConfigured(
            'The Google auth library is not installed. Install requirements.txt.'
        ) from error
    credentials = service_account.Credentials.from_service_account_file(
        settings.GOOGLE_WORKSPACE_SERVICE_ACCOUNT_FILE,
        scopes=['https://www.googleapis.com/auth/admin.directory.user.readonly'],
        subject=settings.GOOGLE_WORKSPACE_ADMIN_EMAIL,
    )
    service = _build('admin', 'directory_v1', credentials)
    users = []
    params = {'customer': 'my_customer', 'maxResults': 500, 'projection': 'full'}
    while True:
        result = service.users().list(**params).execute()
        users.extend(result.get('users', []) or [])
        page_token = result.get('nextPageToken')
        if not page_token:
            break
        params['pageToken'] = page_token
    return users
