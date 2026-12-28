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
    # Stored value remains 'database' for backward compatibility; agent-facing
    # label is now Contact.
    ('database', 'Contact'),
    ('lead', 'Lead'),
    ('customer', 'Customer'),
    ('closed', 'Closed'),
    ('cancelled', 'Cancelled'),
]
CONTACT_SOURCE_CHOICES = [
    ('personal', 'Personal contact'),
    ('referral', 'Referral'),
    ('online_lead', 'Online lead'),
    ('open_house', 'Open house'),
    ('google_contacts', 'Google Contacts'),
    ('other', 'Other'),
]
PIPELINE_STATUS_CHOICES = [
    ('active', 'Active'),
    ('pending', 'Pending'),
    ('closed', 'Closed'),
    ('cancelled', 'Cancelled'),
]
DATABASE_LEVEL_CHOICES = [
    ('A', 'Level A'),
    ('B', 'Level B'),
    ('C', 'Level C'),
    ('D', 'Level D'),
]
# Kept as a public alias because earlier code and reports used this name.
CONTACT_LEVEL_CHOICES = DATABASE_LEVEL_CHOICES
ROLE_TAG_CHOICES = [
    ('customer', 'Customer'),
    ('lawyer', 'Lawyer'),
    ('investor', 'Investor'),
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
    bought_through_agent = models.BooleanField(null=True, blank=True)
    house_anniversary = models.DateField(
        'House anniversary', null=True, blank=True,
        help_text='Optional manual house anniversary. Never overwritten by a file date.',
    )
    marriage_anniversary = models.DateField(
        'Marriage anniversary', null=True, blank=True,
    )
    notes = models.TextField(blank=True)
    last_contacted_at = models.DateField(null=True, blank=True)
    next_follow_up_date = models.DateField(null=True, blank=True)
    classification = models.CharField(
        max_length=20, choices=CONTACT_CLASSIFICATION_CHOICES, default='lead',
        verbose_name='Relationship stage',
    )
    pipeline_status = models.CharField(
        max_length=20, choices=PIPELINE_STATUS_CHOICES, default='active',
        verbose_name='Pipeline status',
        help_text='Active/Pending/Closed/Cancelled pipeline state, synchronized with the CRM contact pipeline.',
    )
    # Point-in-time copy of the old classification value, populated by the
    # Prospect -> Lead migration so original data is never silently lost.
    legacy_classification = models.CharField(max_length=20, blank=True)
    database_level = models.CharField(
        'Priority level', max_length=1, choices=DATABASE_LEVEL_CHOICES, blank=True,
    )
    source = models.CharField(
        max_length=30, choices=CONTACT_SOURCE_CHOICES, default='personal', blank=True,
    )
    referred_by = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='referrals',
        help_text='Another contact in the same agent CRM who referred this person.',
    )
    linked_contact = models.ForeignKey(
        'contacts.Contact', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='crm_contacts',
        help_text='Shared office/file contact created from or linked to this CRM contact. Notes are never copied.',
    )
    role_tags = models.JSONField(default=list, blank=True)
    # Separate void/archive state: do not overload Closed/Cancelled. A voided
    # Contact is retained for history and may later be soft-deleted/archived.
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    void_reason = models.TextField(blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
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
            models.Index(fields=['agent', 'pipeline_status']),
        ]

    def __str__(self):
        return self.name

    @property
    def is_voided(self):
        return self.voided_at is not None

    @property
    def is_archived(self):
        return self.archived_at is not None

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
        if self.classification == 'prospect':
            # Defensive compatibility for old code paths; new choices use Lead.
            self.classification = 'lead'
        # Keep the two explicit fields consistent without deleting either
        # concept. Closed/Cancelled wins on either dimension; otherwise the
        # relationship stage stays independent of Active/Pending pipeline.
        if self.classification == 'cancelled' or self.pipeline_status == 'cancelled':
            self.classification = 'cancelled'
            self.pipeline_status = 'cancelled'
        elif self.classification == 'closed' or self.pipeline_status == 'closed':
            self.classification = 'closed'
            self.pipeline_status = 'closed'
        elif self.pipeline_status not in {'active', 'pending'}:
            self.pipeline_status = 'active'
        super().save(*args, **kwargs)

    @property
    def contact_status_label(self):
        return self.get_classification_display()

    @property
    def status_badge_class(self):
        return {
            'database': 'badge-neutral',
            'lead': 'badge-pending',
            'customer': 'badge-active',
            'closed': 'badge-sold',
            'cancelled': 'badge-void',
        }.get(self.classification, 'badge-neutral')

    @property
    def pipeline_status_badge_class(self):
        return {
            'active': 'badge-active',
            'pending': 'badge-pending',
            'closed': 'badge-sold',
            'cancelled': 'badge-void',
        }.get(self.pipeline_status, 'badge-neutral')

    @property
    def display_source(self):
        return self.get_source_display() if self.source else 'Personal contact'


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
        ('online_lead', 'Online lead'),
        ('personal', 'Personal contact'),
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
    lifecycle_mapping_flagged = models.BooleanField(
        default=False,
        help_text='Legacy Active/Pending status needs client confirmation before mapping to a contact lifecycle status.',
    )

    class Meta:
        ordering = ['-updated_at', '-pk']
        indexes = [
            models.Index(fields=['agent', 'status']),
            models.Index(fields=['agent', 'next_action_date']),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.status in {'active', 'pending'}:
            self.lifecycle_mapping_flagged = True
        super().save(*args, **kwargs)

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
        ('text', 'Text'),
        ('email', 'Email'),
        ('meeting', 'Meeting'),
        ('note', 'Note'),
        ('referral', 'Referral'),
        ('task', 'Task'),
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
    is_referral = models.BooleanField(default=False)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    completed_at = models.DateTimeField(null=True, blank=True)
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

    @property
    def read_only_contact(self):
        """Return the linked voided/deleted CRM Contact making history read-only.

        Checks both a direct Contact link and an explicitly linked legacy Lead's
        Contact so legacy-origin history follows the same read-only rule.
        """
        contacts = []
        if self.crm_contact_id:
            contacts.append(self.crm_contact)
        if self.lead_id and self.lead.crm_contact_id:
            contacts.append(self.lead.crm_contact)
        for contact in contacts:
            if contact.voided_at is not None or contact.archived_at is not None:
                return contact
        return None

    @property
    def is_read_only_history(self):
        """True when this activity belongs to a voided/deleted CRM Contact."""
        return self.read_only_contact is not None


class ContactRecurrenceRule(models.Model):
    """Recurring follow-up schedule for one private CRM contact in Lead status."""

    UNIT_CHOICES = [
        ('days', 'Days'),
        ('weeks', 'Weeks'),
        ('months', 'Months'),
    ]

    contact = models.OneToOneField(
        CrmContact, on_delete=models.CASCADE, related_name='recurrence_rule',
    )
    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT,
        related_name='contact_recurrence_rules',
    )
    interval_value = models.PositiveSmallIntegerField(default=1)
    interval_unit = models.CharField(max_length=10, choices=UNIT_CHOICES, default='weeks')
    next_due_date = models.DateField()
    active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['next_due_date', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(interval_value__gte=1),
                name='crm_recurrence_interval_positive',
            ),
        ]

    def __str__(self):
        return f'{self.contact.name} — every {self.interval_value} {self.get_interval_unit_display().lower()}'


class ContactRecurrenceAction(models.Model):
    """Append-only decision history for a recurring lead reminder occurrence.

    A unique (rule, due_date) constraint makes retries and double-clicks
    idempotent: one occurrence can be completed, passed or opted out once.
    """

    ACTION_CHOICES = [
        ('completed', 'Completed'),
        ('passed', 'Passed for later'),
        ('opt_out', 'Opted out'),
    ]

    rule = models.ForeignKey(
        ContactRecurrenceRule, on_delete=models.CASCADE, related_name='actions',
    )
    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT, related_name='recurrence_actions',
    )
    contact = models.ForeignKey(
        CrmContact, on_delete=models.CASCADE, related_name='recurrence_actions',
    )
    due_date = models.DateField()
    acted_on = models.DateField(default=timezone.localdate)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    activity = models.ForeignKey(
        CrmActivity, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='recurrence_actions',
    )
    note = models.CharField(max_length=300, blank=True)
    idempotency_key = models.CharField(max_length=160, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['rule', 'due_date'], name='unique_recurrence_decision_per_occurrence',
            ),
        ]

    def __str__(self):
        return f'{self.contact.name} · {self.due_date} · {self.get_action_display()}'


class ContactFileLink(models.Model):
    """Private links in addition to the file's original primary contact."""
    contact = models.ForeignKey(CrmContact, related_name='file_links', on_delete=models.CASCADE)
    file = models.ForeignKey('transactions.TransactionFile', related_name='crm_links', on_delete=models.CASCADE)
    role = models.CharField(max_length=6, choices=[('buyer', 'Buyer'), ('seller', 'Seller')])

    class Meta:
        constraints = [models.UniqueConstraint(fields=['contact', 'file'], name='unique_private_contact_file')]


class OpenHouseEvent(models.Model):
    agent = models.ForeignKey('agents.AgentProfile', on_delete=models.PROTECT)
    property_address = models.CharField(max_length=200)
    event_date = models.DateField()
    start_time = models.TimeField('From')
    end_time = models.TimeField('To')

    class Meta:
        ordering = ['-event_date', 'start_time', 'pk']


class OpenHouseLog(models.Model):
    """Private per-agent open-house/lead-source log entry."""

    SOURCE_CHOICES = [
        ('open_house', 'Open house'),
        ('referral', 'Referral'),
        ('online_lead', 'Online lead'),
        ('personal', 'Personal contact'),
        ('other', 'Other'),
    ]

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT, related_name='open_house_logs',
    )
    file = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='open_house_logs',
    )
    event_date = models.DateField()
    property_address = models.CharField(max_length=200, blank=True)
    event = models.ForeignKey(OpenHouseEvent, null=True, blank=True,
                              related_name='visitors', on_delete=models.PROTECT)
    represented = models.BooleanField(null=True, blank=True)
    wants_listings = models.BooleanField(null=True, blank=True)
    visitor_name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    source = models.CharField(
        max_length=30, choices=SOURCE_CHOICES, default='open_house',
    )
    crm_contact = models.ForeignKey(
        CrmContact, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='open_house_entries',
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-event_date', '-pk']
        indexes = [
            models.Index(fields=['agent', 'event_date']),
        ]

    def __str__(self):
        return f'{self.event_date} — {self.visitor_name}'


class ContactNote(models.Model):
    """A private note on a single agent-owned CRM contact."""
    contact = models.ForeignKey(CrmContact, on_delete=models.CASCADE, related_name='private_notes')
    body = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']
