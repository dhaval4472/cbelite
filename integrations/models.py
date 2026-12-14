"""Google connection, calendar event mapping and conflict review models."""
import json

from django.conf import settings
from django.db import models
from django.utils import timezone

from integrations.crypto import decrypt, encrypt


class CalendarConnection(models.Model):
    """One agent's Google OAuth connection and sync cursors.

    The refresh and access tokens are encrypted at rest. They are never rendered
    or copied into audit entries. A connection is usable only while its status
    is ``connected`` and a refresh token can be decrypted.
    """

    STATUS_CHOICES = [
        ('connected', 'Connected'),
        ('disconnected', 'Not connected'),
        ('error', 'Needs attention'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='calendar_connection',
    )
    google_account_email = models.EmailField(blank=True)
    encrypted_refresh_token = models.TextField(blank=True)
    encrypted_access_token = models.TextField(blank=True)
    access_token_expires_at = models.DateTimeField(null=True, blank=True)
    scopes = models.TextField(blank=True)
    calendar_id = models.CharField(max_length=255, default='primary')
    calendar_sync_token = models.TextField(blank=True)
    contacts_sync_token = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='disconnected')
    last_contacts_sync_at = models.DateTimeField(null=True, blank=True)
    last_calendar_sync_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    connected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['user__last_name', 'user__first_name', 'pk']

    def __str__(self):
        return f'Google connection — {self.user.get_full_name() or self.user.email}'

    @property
    def scope_list(self):
        return [scope for scope in (self.scopes or '').split() if scope]

    @property
    def is_connected(self):
        # An ``error`` connection still has usable credentials; the next sync
        # retries and clears the error when it succeeds.
        return self.status in {'connected', 'error'} and bool(self.get_refresh_token())

    def set_refresh_token(self, value):
        self.encrypted_refresh_token = encrypt(value)

    def get_refresh_token(self):
        return decrypt(self.encrypted_refresh_token)

    def set_access_token(self, value, expires_at=None):
        self.encrypted_access_token = encrypt(value)
        self.access_token_expires_at = expires_at

    def get_access_token(self):
        return decrypt(self.encrypted_access_token)

    def clear_tokens(self):
        self.encrypted_refresh_token = ''
        self.encrypted_access_token = ''
        self.access_token_expires_at = None
        self.calendar_sync_token = ''
        self.contacts_sync_token = ''

    def mark_error(self, message):
        self.status = 'error'
        self.last_error = str(message)[:2000]
        self.save(update_fields=['status', 'last_error', 'updated_at'])

    def mark_connected(self):
        self.status = 'connected'
        self.last_error = ''
        self.save(update_fields=['status', 'last_error', 'updated_at'])


class CalendarEventLink(models.Model):
    """A local event and its Google Calendar counterpart.

    ``local_kind='google_event'`` is an event that originated in Google and can
    be edited in the portal. Other kinds are generated from portal records and
    are read-only locally. ``local_version`` and ``google_version`` are JSON
    snapshots used to detect edits on both sides.
    """

    LOCAL_KIND_CHOICES = [
        ('birthday', 'Birthday'),
        ('work_anniversary', 'Work anniversary'),
        ('home_anniversary', 'Home purchase anniversary'),
        ('msc_renewal', 'MSC renewal'),
        ('crm_activity', 'CRM activity'),
        ('file_milestone', 'File milestone'),
        ('google_event', 'Google Calendar event'),
    ]
    ORIGIN_CHOICES = [('portal', 'Portal'), ('google', 'Google Calendar')]
    STATUS_CHOICES = [('confirmed', 'Confirmed'), ('cancelled', 'Cancelled')]

    connection = models.ForeignKey(
        CalendarConnection, on_delete=models.CASCADE, related_name='events',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='calendar_event_links',
    )
    local_kind = models.CharField(max_length=30, choices=LOCAL_KIND_CHOICES)
    local_id = models.CharField(max_length=1024, blank=True)
    origin = models.CharField(max_length=10, choices=ORIGIN_CHOICES, default='portal')
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    location = models.CharField(max_length=255, blank=True)
    start = models.DateTimeField()
    end = models.DateTimeField(null=True, blank=True)
    all_day = models.BooleanField(default=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='confirmed')
    google_event_id = models.CharField(max_length=1024, blank=True)
    etag = models.CharField(max_length=500, blank=True)
    local_version = models.TextField(blank=True)
    google_version = models.TextField(blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_local_edit_at = models.DateTimeField(null=True, blank=True)
    last_google_edit_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    google_deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['start', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'local_kind', 'local_id'],
                condition=~models.Q(local_id=''),
                name='unique_calendar_local_event',
            ),
            models.UniqueConstraint(
                fields=['connection', 'google_event_id'],
                condition=~models.Q(google_event_id=''),
                name='unique_calendar_google_event',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'start']),
            models.Index(fields=['connection', 'status']),
        ]

    def __str__(self):
        return f'{self.title} — {self.get_local_kind_display()}'

    @property
    def is_portal_generated(self):
        return self.local_kind != 'google_event'

    @property
    def is_editable_in_portal(self):
        return self.origin == 'google' and self.status == 'confirmed'


class CalendarConflict(models.Model):
    """A review-queue record for an event changed on both sides.

    The sync automatically keeps the portal version (portal wins) and stores the
    conflicting Google version for the agent to review. Administrators cannot
    see this queue.
    """

    connection = models.ForeignKey(
        CalendarConnection, on_delete=models.CASCADE, related_name='conflicts',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='calendar_conflicts',
    )
    event = models.ForeignKey(
        CalendarEventLink, on_delete=models.CASCADE, related_name='conflicts',
    )
    detected_at = models.DateTimeField(default=timezone.now)
    local_snapshot = models.TextField(blank=True)
    google_snapshot = models.TextField(blank=True)
    resolution = models.CharField(max_length=40, default='portal_wins')
    resolved_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )

    class Meta:
        ordering = ['-detected_at', '-pk']

    def __str__(self):
        return f'Conflict — {self.event.title}'

    @property
    def is_reviewed(self):
        return self.reviewed_at is not None

    def _snapshot(self, value):
        try:
            data = json.loads(value or '{}')
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def local_summary(self):
        data = self._snapshot(self.local_snapshot)
        return {
            'title': data.get('title', ''),
            'start': (data.get('start') or '')[:16].replace('T', ' '),
            'status': data.get('status', ''),
        }

    @property
    def google_summary(self):
        data = self._snapshot(self.google_snapshot)
        return {
            'title': data.get('title', ''),
            'start': (data.get('start') or '')[:16].replace('T', ' '),
            'status': data.get('status', ''),
        }
