"""Per-agent Google OAuth connection.

The portal displays the agent's own Google Calendar and supports explicit,
user-confirmed event actions when the agent grants the least-privilege write
scope. Google Contacts are imported into the private CRM only after review.
No background two-way calendar sync runs.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

from integrations.crypto import decrypt, encrypt


class PlacesUsage(models.Model):
    """Shared Google Places request counts by Pacific date. No addresses or keys."""

    day = models.DateField(primary_key=True)
    autocomplete = models.PositiveIntegerField(default=0)
    details = models.PositiveIntegerField(default=0)
    paused_until = models.DateTimeField(null=True, blank=True)


class CalendarConnection(models.Model):
    """One agent's Google OAuth connection.

    Refresh/access tokens are encrypted at rest and never rendered, logged or
    audited. The connection is separate from portal username/password login.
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
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='disconnected')
    last_contacts_import_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    connected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['user__last_name', 'user__first_name', 'pk']

    def __str__(self):
        return f'Google connection — {self.user.get_full_name() or self.user.email or self.user.username}'

    @property
    def scope_list(self):
        return [scope for scope in (self.scopes or '').split() if scope]

    @property
    def has_contacts_scope(self):
        return any('contacts' in scope for scope in self.scope_list)

    @property
    def has_calendar_scope(self):
        return any('calendar' in scope for scope in self.scope_list)

    @property
    def has_calendar_write_scope(self):
        """True only when the agent granted a Calendar event-write scope.

        Existing read-only connections do not qualify; the agent must reconnect
        and consent explicitly before an event can be created in Google.
        """
        scopes = set(self.scope_list)
        return bool(
            'https://www.googleapis.com/auth/calendar.events' in scopes
            or 'https://www.googleapis.com/auth/calendar' in scopes
        )

    @property
    def is_connected(self):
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

    def mark_error(self, message):
        self.status = 'error'
        self.last_error = str(message)[:2000]
        self.save(update_fields=['status', 'last_error', 'updated_at'])

    def mark_connected(self):
        self.status = 'connected'
        self.last_error = ''
        self.save(update_fields=['status', 'last_error', 'updated_at'])


class CalendarAction(models.Model):
    """Explicit, user-confirmed calendar action prepared by an agent.

    Stores only event details the agent explicitly chose to prepare/add. It is
    not a two-way sync: later changes or deletion of the portal source never
    edits or removes a Google event automatically.
    """

    STATUS_CHOICES = [
        ('prepared', 'Prepared for calendar download'),
        ('added', 'Added to Google Calendar'),
        ('failed', 'Could not be added'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='calendar_actions',
    )
    source_type = models.CharField(max_length=40)
    source_key = models.CharField(max_length=200)
    title = models.CharField(max_length=255)
    event_date = models.DateField()
    start_time = models.TimeField(null=True, blank=True)
    description = models.TextField(blank=True)
    location = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='prepared')
    google_event_id = models.CharField(max_length=255, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['event_date', 'start_time', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'source_key'],
                name='unique_calendar_action_source_key',
            ),
        ]

    def __str__(self):
        return f'{self.event_date} — {self.title}'
