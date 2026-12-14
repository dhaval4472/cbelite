"""Per-agent Google OAuth connection.

The portal displays the agent's own Google Calendar read-only and imports
Google Contacts into the private CRM only after the agent reviews duplicates.
No Google event data is stored locally and no two-way calendar sync runs.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

from integrations.crypto import decrypt, encrypt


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
