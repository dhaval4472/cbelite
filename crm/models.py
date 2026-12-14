"""Private CRM models.

A lead belongs to exactly one agent. The same record is never exposed through an
administrator page: admins receive aggregate counts only. Auditing deliberately
stores no lead name, contact details, notes or activity subject.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

from core.money import format_cad_cents

CONTACT_CLASSIFICATION_CHOICES = [
    ('customer', 'Customer'),
    ('prospect', 'Prospect'),
    ('database', 'Database'),
]
DATABASE_LEVEL_CHOICES = [
    ('A', 'Level A'),
    ('B', 'Level B'),
    ('C', 'Level C'),
    ('D', 'Level D'),
]
ROLE_TAG_CHOICES = [
    ('customer', 'Customer'),
    ('lawyer', 'Lawyer'),
    ('insurance', 'Insurance'),
    ('bank_mortgage', 'Bank / mortgage professional'),
    ('other', 'Other'),
]


class CrmContact(models.Model):
    """Private per-agent CRM contact, separate from shared office/file contacts."""

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT, related_name='crm_contacts',
    )
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    address = models.CharField('Home address', max_length=300, blank=True)
    birthday = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    last_contacted_at = models.DateField(null=True, blank=True)
    next_follow_up_date = models.DateField(null=True, blank=True)
    classification = models.CharField(
        max_length=20, choices=CONTACT_CLASSIFICATION_CHOICES, default='prospect',
    )
    database_level = models.CharField(
        max_length=1, choices=DATABASE_LEVEL_CHOICES, blank=True,
    )
    role_tags = models.JSONField(default=list, blank=True)
    google_resource_name = models.CharField(max_length=255, blank=True)
    google_last_imported_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'pk']
        indexes = [
            models.Index(fields=['agent', 'name']),
            models.Index(fields=['agent', 'classification']),
        ]

    def __str__(self):
        return self.name

    @property
    def roles_display(self):
        labels = dict(ROLE_TAG_CHOICES)
        return ', '.join(labels.get(tag, tag) for tag in (self.role_tags or []))

    @property
    def birthday_display(self):
        if self.birthday is None:
            return '—'
        return f'{self.birthday:%b} {self.birthday.day}'

    def save(self, *args, **kwargs):
        if not isinstance(self.role_tags, list):
            self.role_tags = []
        super().save(*args, **kwargs)


class CrmImportBatch(models.Model):
    """A reviewed import into one agent's private CRM.

    Google Contacts uses this now; the source field is ready for CSV, Excel or
    Google Sheets once the client confirms that scope.
    """

    SOURCE_CHOICES = [
        ('google_contacts', 'Google Contacts'),
        ('csv', 'CSV file'),
        ('excel', 'Excel file'),
        ('google_sheets', 'Google Sheets'),
    ]
    STATUS_CHOICES = [
        ('review', 'Ready for review'),
        ('completed', 'Imported'),
        ('cancelled', 'Cancelled'),
    ]

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT,
        related_name='crm_import_batches',
    )
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='review')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.get_source_display()} import for {self.agent.full_name}'


class CrmImportRow(models.Model):
    ACTION_CHOICES = [
        ('pending', 'Choose an action'),
        ('import_new', 'Import as new contact'),
        ('merge_blank', 'Keep existing and fill blank fields'),
        ('skip', 'Skip this contact'),
    ]

    batch = models.ForeignKey(
        CrmImportBatch, on_delete=models.CASCADE, related_name='rows',
    )
    data = models.JSONField(default=dict, blank=True)
    duplicate_of = models.ForeignKey(
        CrmContact, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    match_reason = models.CharField(max_length=200, blank=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default='pending')
    imported_contact = models.ForeignKey(
        CrmContact, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return self.display_name

    @property
    def display_name(self):
        return (self.data or {}).get('name') or (self.data or {}).get('email') or 'Unnamed contact'

    @property
    def display_email(self):
        return (self.data or {}).get('email') or ''

    @property
    def display_phone(self):
        return (self.data or {}).get('phone') or ''

    @property
    def display_birthday(self):
        return (self.data or {}).get('birthday') or ''


class Lead(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('pending', 'Pending'),
        ('closed', 'Closed'),
        ('cancelled', 'Cancelled'),
    ]
    SOURCE_CHOICES = [
        ('referral', 'Referral'),
        ('website', 'Website'),
        ('social', 'Social media'),
        ('open_house', 'Open house'),
        ('google_contacts', 'Google Contacts'),
        ('other', 'Other'),
    ]

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT, related_name='crm_leads',
    )
    name = models.CharField('Lead name', max_length=150)
    company = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES, default='other')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    value_cents = models.BigIntegerField(
        null=True, blank=True, help_text='Optional estimated deal value.',
    )
    contact = models.ForeignKey(
        'contacts.Contact', null=True, blank=True, on_delete=models.PROTECT,
        related_name='crm_leads',
        help_text='Legacy shared address-book contact link, kept for existing records.',
    )
    crm_contact = models.ForeignKey(
        CrmContact, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='leads',
        help_text='Private CRM contact linked to this lead.',
    )
    file = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='crm_leads',
    )
    next_action = models.CharField(max_length=200, blank=True)
    next_action_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    status_changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-updated_at', '-pk']
        indexes = [
            models.Index(fields=['agent', 'status']),
            models.Index(fields=['agent', 'next_action_date']),
        ]

    def __str__(self):
        return self.name

    @property
    def value_display(self):
        return format_cad_cents(self.value_cents) if self.value_cents is not None else '—'

    @property
    def is_open(self):
        return self.status in {'active', 'pending'}

    @property
    def status_badge_class(self):
        return {
            'active': 'badge-active',
            'pending': 'badge-pending',
            'closed': 'badge-sold',
            'cancelled': 'badge-void',
        }.get(self.status, 'badge-neutral')


class CrmActivity(models.Model):
    KIND_CHOICES = [
        ('call', 'Call'),
        ('email', 'Email'),
        ('meeting', 'Meeting'),
        ('task', 'Task'),
        ('note', 'Note'),
    ]

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT, related_name='crm_activities',
    )
    lead = models.ForeignKey(
        Lead, null=True, blank=True, on_delete=models.CASCADE,
        related_name='activities',
    )
    contact = models.ForeignKey(
        'contacts.Contact', null=True, blank=True, on_delete=models.PROTECT,
        related_name='crm_activities',
        help_text='Legacy shared address-book contact link.',
    )
    crm_contact = models.ForeignKey(
        CrmContact, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='activities',
    )
    file = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='crm_activities',
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='task')
    subject = models.CharField(max_length=200)
    notes = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    completed_on = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['completed_on', 'due_date', '-created_at', '-pk']
        indexes = [
            models.Index(fields=['agent', 'due_date']),
            models.Index(fields=['lead', 'created_at']),
        ]

    def __str__(self):
        return self.subject

    @property
    def is_done(self):
        return self.completed_on is not None

    @property
    def is_overdue(self):
        return (
            not self.is_done and self.due_date is not None
            and self.due_date < timezone.localdate()
        )

    @property
    def timeline_date(self):
        return self.completed_on or self.due_date or self.created_at.date()
