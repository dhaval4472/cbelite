from datetime import date

from django.conf import settings
from django.db import models


class AuditLog(models.Model):
    """Append-only record of meaningful business changes. Never store secrets."""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='audit_entries',
    )
    action = models.CharField(max_length=100)
    object_type = models.CharField(max_length=80)
    object_id = models.CharField(max_length=64, blank=True)
    summary = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.action} · {self.object_type} #{self.object_id}'[:120]

    @classmethod
    def record(cls, actor, action, object_type, object_id='', summary=''):
        return cls.objects.create(
            actor=actor,
            action=str(action)[:100],
            object_type=str(object_type)[:80],
            object_id=str(object_id)[:64],
            summary=str(summary)[:2000],
        )


class ConfirmedPostalCode(models.Model):
    """Office-confirmed code for an exact public Winnipeg address, including its unit."""

    address = models.CharField(max_length=300, unique=True)
    postal_code = models.CharField(max_length=7)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    confirmed_at = models.DateTimeField(auto_now=True)


class FileNumberSequence(models.Model):
    """An insert-only sequence table.

    Allocating a file number inserts a row and uses its database-generated
    primary key. This is concurrency-safe on SQLite and avoids the race
    inherent in max()+1 schemes.
    """

    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def allocate(cls) -> str:
        row = cls.objects.create()
        return f'CBE-{row.pk:06d}'


class BusinessConfig(models.Model):
    """Explicit switches for unresolved business rules.

    A single row (pk=1). These are broker-confirmed defaults; there is no
    separate policy page. Posting still checks that all policy values are set.
    """

    PERCENTAGE_BASE_CHOICES = [
        ('sale_price', 'Sale Price'),
        ('manual', 'Manually entered base'),
    ]
    SPLIT_MEANING_CHOICES = [
        ('retained', 'Agent retained earnings'),
        ('deduction', 'Brokerage deduction'),
    ]
    GST_CHOICES = [
        ('included', 'Included in Total Payable'),
        ('excluded', 'Excluded from Total Payable'),
    ]
    SIDE_CHOICES = [
        ('buyer', 'Buyer side only'),
        ('seller', 'Seller side only'),
        ('both', 'Both sides'),
    ]
    RESET_CHOICES = [
        ('calendar_year', 'Calendar year'),
        ('joining_anniversary', 'Joining anniversary'),
    ]
    CROSSING_CHOICES = [
        ('prorated', 'Prorate the crossing transaction'),
        ('flat_fee', 'Apply the flat $250 fee to the crossing transaction'),
    ]
    DUAL_CHOICES = [
        ('one', 'One transaction'),
        ('two', 'Two sides / transactions'),
    ]

    percentage_base_mode = models.CharField(
        max_length=20, choices=PERCENTAGE_BASE_CHOICES,
        default='sale_price', blank=True,
    )
    agent_split_meaning = models.CharField(
        max_length=20, choices=SPLIT_MEANING_CHOICES,
        default='deduction', blank=True,
    )
    gst_in_payable = models.CharField(
        max_length=20, choices=GST_CHOICES,
        default='included', blank=True,
    )
    side_applicability = models.CharField(
        max_length=20, choices=SIDE_CHOICES,
        default='both', blank=True,
    )
    cap_reset_policy = models.CharField(
        max_length=30, choices=RESET_CHOICES,
        default='calendar_year', blank=True,
    )
    cap_crossing_policy = models.CharField(
        max_length=30, choices=CROSSING_CHOICES,
        default='prorated', blank=True,
    )
    dual_transaction_count = models.CharField(
        max_length=10, choices=DUAL_CHOICES,
        default='one', blank=True,
    )
    posting_enabled = models.BooleanField(default=True)
    gst_rate = models.DecimalField(
        'GST rate', max_digits=5, decimal_places=4, default='0.0500',
        help_text='Default GST rate used by new configurable calculation services.',
    )
    trust_reviewed_workflow_enabled = models.BooleanField(
        default=False,
        help_text=(
            'Professional-review acknowledgement flag for the expanded trust module. '
            'Core trust safety controls (cleared funds, holds, locks, future dates, '
            'posted-history protection) are always enforced regardless of this flag.'
        ),
    )
    buyer_trust_deposit_start_date = models.DateField(
        null=True, blank=True,
        help_text=(
            'Approved activation date for buyer trust deposits (for example 2027-01-01). '
            'Leave blank when buyer trust deposits are not yet activated.'
        ),
    )
    trust_stale_days = models.PositiveIntegerField(
        default=90,
        help_text='Default inactivity days for the stale trust balances report.',
    )
    trust_reconciliation_evidence_required = models.BooleanField(
        default=True,
        help_text=(
            'Approved brokerage workflow: a reconciliation supporting document '
            'is required for a reconciliation to be complete and before a month '
            'can be locked. Disabling this setting raises a visible compliance '
            'warning; supporting evidence remains mandatory for locking.'
        ),
    )
    cap_trigger_mode = models.CharField(
        max_length=30,
        default='unconfirmed',
        choices=[
            ('unconfirmed', 'Unconfirmed — show dates separately'),
            ('condition_or_offer', 'Condition removal/finalized date, or offer accepted'),
            ('billing_push', 'Date pushed to billing'),
        ],
        help_text=(
            'Controlled activation: condition_or_offer enables the live commission '
            'cap specification settlement, statements and reports. unconfirmed and '
            'billing_push retain legacy compatibility and never drive new settlements.'
        ),
    )
    cap_collection_policy_enabled = models.BooleanField(
        default=False,
        help_text=(
            'Optional suggested collection policy: apply open cap invoices/credits on '
            'the next payout and flag unpaid balances at the due day. Off by default.'
        ),
    )
    cap_collection_due_days = models.PositiveSmallIntegerField(
        default=30,
        help_text='Calendar days from obligation creation before an unpaid cap balance is flagged.',
    )
    rounding_policy = models.CharField(max_length=40, default='ROUND_HALF_UP to 2 decimals')
    updated_at = models.DateTimeField(auto_now=True)

    POLICY_FIELDS = (
        'percentage_base_mode', 'agent_split_meaning', 'gst_in_payable',
        'side_applicability', 'cap_reset_policy', 'cap_crossing_policy',
        'dual_transaction_count',
    )

    @property
    def policies_configured(self) -> bool:
        return all(getattr(self, field) for field in self.POLICY_FIELDS)

    @property
    def finalisation_available(self) -> bool:
        return self.policies_configured and self.posting_enabled

    @classmethod
    def get_singleton(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return 'Business calculation policy'
