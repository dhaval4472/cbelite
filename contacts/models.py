from django.core.exceptions import ValidationError
from django.db import models

OFFICE_ROLE_CODES = {'office_buyer', 'office_seller'}


class Contact(models.Model):
    """Reusable address-book contact. No personal last name is forced for companies."""

    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    company = models.CharField(max_length=150, blank=True)
    address = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=80, blank=True)
    province = models.CharField(max_length=80, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    mobile = models.CharField(max_length=40, blank=True)
    email = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['company', 'last_name', 'first_name', 'pk']

    def __str__(self):
        return self.display_name

    @property
    def display_name(self):
        name = f'{self.first_name} {self.last_name}'.strip()
        if name and self.company:
            return f'{name} ({self.company})'
        return name or self.company or f'Contact #{self.pk}'

    @property
    def search_line(self):
        return f'{self.display_name} — {self.email or self.company or "no email"}'

    def clean(self):
        super().clean()
        if not (self.first_name or self.last_name or self.company):
            raise ValidationError('Enter at least a name or a company for this contact.')


class FileContact(models.Model):
    """A contact attached to a file, with role and a point-in-time snapshot.

    The role belongs to this relationship: one reusable contact may be a Buyer
    on one file and a Lawyer on another. Snapshots protect historical records
    when the reusable address-book contact is later edited.
    """

    ROLE_CHOICES = [
        ('seller', 'Seller'),
        ('buyer', 'Buyer'),
        ('office_buyer', 'Office Buyer Side'),
        ('office_seller', 'Office Seller Side'),
        ('dual', 'Dual'),
        ('lawyer_buyer', 'Lawyer — Buyer Side'),
        ('lawyer_seller', 'Lawyer — Seller Side'),
        ('lawyer_dual', 'Lawyer — Dual'),
        ('opposite_brokerage', 'Opposite Brokerage'),
        ('builder', 'Builder'),
    ]
    MANUAL_ROLE_CHOICES = [
        choice for choice in ROLE_CHOICES
        if choice[0] not in OFFICE_ROLE_CODES
    ]
    SOURCE_CHOICES = [
        ('manual', 'Added manually'),
        ('assigned_agent', 'Assigned agent'),
    ]

    file = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.CASCADE, related_name='file_contacts'
    )
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name='file_links')
    role = models.CharField(max_length=25, choices=ROLE_CHOICES)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='manual')
    auto_agent = models.ForeignKey(
        'agents.AgentProfile', null=True, blank=True, on_delete=models.PROTECT,
        related_name='auto_file_contacts',
        help_text='The agent this auto-managed link belongs to, when source is assigned_agent.',
    )

    snapshot_first_name = models.CharField(max_length=100, blank=True)
    snapshot_last_name = models.CharField(max_length=100, blank=True)
    snapshot_company = models.CharField(max_length=150, blank=True)
    snapshot_address = models.CharField(max_length=200, blank=True)
    snapshot_city = models.CharField(max_length=100, blank=True)
    snapshot_country = models.CharField(max_length=80, blank=True)
    snapshot_province = models.CharField(max_length=80, blank=True)
    snapshot_postal_code = models.CharField(max_length=20, blank=True)
    snapshot_phone = models.CharField(max_length=40, blank=True)
    snapshot_mobile = models.CharField(max_length=40, blank=True)
    snapshot_email = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    SNAPSHOT_FIELDS = (
        'first_name', 'last_name', 'company', 'address', 'city',
        'country', 'province', 'postal_code', 'phone', 'mobile', 'email',
    )

    class Meta:
        ordering = ['role', 'pk']

    def __str__(self):
        return f'{self.get_role_display()} — {self.snapshot_display_name}'

    @property
    def snapshot_display_name(self):
        name = f'{self.snapshot_first_name} {self.snapshot_last_name}'.strip()
        return name or self.snapshot_company or f'Contact #{self.contact_id}'

    def apply_snapshot(self, contact=None):
        source = contact or self.contact
        for field in self.SNAPSHOT_FIELDS:
            setattr(self, f'snapshot_{field}', getattr(source, field))
