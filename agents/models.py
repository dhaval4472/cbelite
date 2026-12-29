import calendar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Sum
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from core.money import format_cad_cents


class AgentProfile(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('moved', 'Moved'),
        ('on_hold', 'On Hold'),
    ]
    GENDER_CHOICES = [
        ('female', 'Female'),
        ('male', 'Male'),
        ('non_binary', 'Non-binary'),
        ('prefer_not', 'Prefer not to say'),
    ]
    PLAN_CHOICES = [('fixed', 'Fixed'), ('split', 'Split')]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='agent_profile'
    )
    mls_id = models.CharField('MLS ID', max_length=40, blank=True)
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    dob = models.DateField('Date of Birth', null=True, blank=True)
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True)

    cell_phone = models.CharField(max_length=40, blank=True)
    open_house_signature = models.CharField(max_length=500, blank=True)
    emergency_number = models.CharField(max_length=40, blank=True)
    address = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='active')
    profile_visible_to_agent = models.BooleanField(default=True)
    gst_no = models.CharField('GST No.', max_length=40, blank=True)
    date_joined_cb = models.DateField('Date Joined CB Elite', null=True, blank=True)
    msc_renewal_month = models.PositiveSmallIntegerField(
        'MSC renewal month', null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
    )
    msc_renewal_day = models.PositiveSmallIntegerField(
        'MSC renewal day', null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
    )

    # Reminder preferences. Only the agent can change these; they never grant
    # access or alter brokerage data.
    google_resource_name = models.CharField(max_length=255, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    onboarding_dismissed_at = models.DateTimeField(null=True, blank=True)
    yearly_income_goal_cents = models.BigIntegerField(default=0)

    email_reminders = models.BooleanField(default=True)
    notify_birthdays = models.BooleanField(default=True)
    notify_home_anniversaries = models.BooleanField(default=True)
    notify_msc_renewals = models.BooleanField(default=True)
    notify_work_anniversaries = models.BooleanField(default=True)
    notify_home_six_month = models.BooleanField(default=False)
    notify_home_one_year = models.BooleanField(default=False)
    notify_condition_reminders = models.BooleanField(default=True)
    notify_lead_followups = models.BooleanField(default=True)
    notify_inactivity = models.BooleanField(default=False)
    inactivity_reminder_days = models.PositiveSmallIntegerField(
        choices=[(30, '1 month'), (60, '2 months'), (90, '3 months')],
        default=30,
    )

    plan = models.CharField(max_length=10, choices=PLAN_CHOICES, default='split')
    fixed_fee_cents = models.BigIntegerField(default=0)
    monthly_fee_cents = models.BigIntegerField(default=0)
    split_percentage = models.DecimalField(max_digits=6, decimal_places=3, default='13.500')
    annual_cap_cents = models.BigIntegerField(default=1_000_000)
    fee_after_cap_cents = models.BigIntegerField(default=25_000)
    cap_accumulated_cents = models.BigIntegerField(default=0)
    cap_period_start = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['last_name', 'first_name', 'pk']

    def __str__(self):
        name = f'{self.first_name} {self.last_name}'.strip()
        return name or self.user.username or self.user.email or f'Agent {self.pk}'

    @property
    def full_name(self):
        return (
            f'{self.first_name} {self.last_name}'.strip()
            or self.user.username or self.user.email or f'Agent {self.pk}'
        )

    @property
    def display_label(self):
        """Picker label: name and MLS ID only (never email addresses)."""
        if (self.mls_id or '').strip():
            return f'{self.full_name} — {self.mls_id.strip()}'
        return self.full_name

    @property
    def can_access_account(self):
        """Only an enabled Active account may use the agent portal."""
        return self.status == 'active' and self.user.is_active

    @property
    def msc_renewal_display(self):
        if self.msc_renewal_month and self.msc_renewal_day:
            return f'{self.msc_renewal_month:02d}/{self.msc_renewal_day:02d}'
        return 'Not entered'

    def clean(self):
        super().clean()
        if bool(self.msc_renewal_month) != bool(self.msc_renewal_day):
            raise ValidationError({
                'msc_renewal_month': 'Enter both the renewal month and day, or neither.',
                'msc_renewal_day': 'Enter both the renewal month and day, or neither.',
            })
        if self.msc_renewal_month and self.msc_renewal_day:
            if not 1 <= self.msc_renewal_month <= 12:
                raise ValidationError({'msc_renewal_month': 'Enter a month from 1 to 12.'})
            last_day = calendar.monthrange(2024, self.msc_renewal_month)[1]
            if not 1 <= self.msc_renewal_day <= last_day:
                raise ValidationError({
                    'msc_renewal_day': f'Enter a valid day (1–{last_day}) for month {self.msc_renewal_month}.'
                })


class ReminderDispatch(models.Model):
    """One daily reminder email per address and scope, so reruns do not spam.

    ``scope`` separates an agent's personal digest from the brokerage
    administrator digest; the address is stored because a login email can change.
    """

    SCOPE_CHOICES = [('agent', 'Agent'), ('admin', 'Administrator digest')]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='reminder_dispatches',
    )
    email = models.EmailField()
    sent_on = models.DateField()
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES)
    kinds = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_on', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['email', 'sent_on', 'scope'],
                name='unique_reminder_dispatch_per_day',
            ),
        ]

    def __str__(self):
        return f'{self.email} · {self.sent_on} · {self.scope}'


class ReminderAction(models.Model):
    """Done/postponed state for one dated reminder occurrence.

    The key includes the occurrence period, so completing this year's birthday
    reminder does not hide next year's.
    """

    STATUS_CHOICES = [('done', 'Done'), ('postponed', 'Postponed')]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='reminder_actions',
    )
    item_key = models.CharField(max_length=240)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    postponed_until = models.DateField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'item_key'], name='unique_reminder_action',
            ),
        ]

    def __str__(self):
        return f'{self.item_key} ({self.status})'


class AgentMonthlyDue(models.Model):
    """One admin-created monthly obligation for one agent.

    Monthly Dues are separate from ``monthly_fee_cents`` (Monthly Brokerage
    Fee) and are never part of the effective-dated commission plan history.
    Only one due may exist per agent per month; partial payments live on
    :class:`AgentMonthlyDuePayment` so the remaining balance is always derived.
    """

    agent = models.ForeignKey(
        AgentProfile, on_delete=models.CASCADE, related_name='monthly_dues',
    )
    period = models.DateField(help_text='First day of the month this due covers.')
    amount_cents = models.BigIntegerField()
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-period', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['agent', 'period'], name='unique_agent_monthly_due',
            ),
            models.CheckConstraint(
                condition=models.Q(amount_cents__gt=0),
                name='agent_monthly_due_amount_positive',
            ),
        ]

    def __str__(self):
        return f'{self.agent.full_name} · {self.period:%B %Y} · {format_cad_cents(self.amount_cents)}'

    @property
    def month_label(self):
        return f'{self.period:%b %Y}'


class AgentMonthlyDuePayment(models.Model):
    """Append-only payment received against one monthly due.

    A wrong payment is deleted by an administrator (audited), never edited in
    place, so the balance history stays honest.
    """

    due = models.ForeignKey(
        AgentMonthlyDue, on_delete=models.CASCADE, related_name='payments',
    )
    amount_cents = models.BigIntegerField()
    received_on = models.DateField()
    cheque_date = models.DateField('Cheque date', null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['received_on', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_cents__gt=0),
                name='agent_monthly_due_payment_amount_positive',
            ),
        ]

    def __str__(self):
        return f'{self.due} · payment {format_cad_cents(self.amount_cents)}'


class CommissionPlanHistory(models.Model):
    """Effective-dated plan terms so future edits never rewrite history."""

    agent = models.ForeignKey(AgentProfile, on_delete=models.CASCADE, related_name='plan_history')
    effective_from = models.DateField()
    plan = models.CharField(max_length=10, choices=AgentProfile.PLAN_CHOICES)
    fixed_fee_cents = models.BigIntegerField(default=0)
    monthly_fee_cents = models.BigIntegerField(default=0)
    split_percentage = models.DecimalField(max_digits=6, decimal_places=3, default='13.500')
    annual_cap_cents = models.BigIntegerField(default=1_000_000)
    fee_after_cap_cents = models.BigIntegerField(default=25_000)
    created_at = models.DateTimeField(auto_now_add=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        ordering = ['-effective_from', '-id']


class AgentCommissionRecord(models.Model):
    """Draft office breakdown saved for one agent on one file.

    Re-saving a file replaces its row, so agent-wide totals never double count.
    Plan terms are snapshotted; later plan edits do not rewrite past figures.
    """

    agent = models.ForeignKey(AgentProfile, on_delete=models.CASCADE, related_name='commission_records')
    transaction = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.CASCADE,
        related_name='commission_records',
    )
    commission_cents = models.BigIntegerField()
    office_split_cents = models.BigIntegerField()
    final_pay_cents = models.BigIntegerField()
    # Monthly due deduction withheld from final pay, snapshotted with its reason
    # so agent-wide totals stay correct without re-reading the billing tab.
    deduction_cents = models.BigIntegerField(default=0)
    deduction_comment = models.TextField(blank=True)
    plan = models.CharField(max_length=10, choices=AgentProfile.PLAN_CHOICES)
    split_percentage = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    fixed_fee_cents = models.BigIntegerField(default=0)
    annual_cap_cents = models.BigIntegerField(default=0)
    fee_after_cap_cents = models.BigIntegerField(default=0)
    represented_sides = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['transaction', 'agent'], name='unique_file_agent_commission',
            ),
        ]

    def __str__(self):
        return f'{self.agent.full_name} · {self.transaction.file_number}'


class CapContribution(models.Model):
    """Append-only record of brokerage percentage charges counted toward a cap."""

    agent = models.ForeignKey(AgentProfile, on_delete=models.PROTECT, related_name='cap_contributions')
    transaction = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.PROTECT, related_name='cap_contributions',
    )
    amount_cents = models.BigIntegerField()
    period_label = models.CharField(max_length=60, blank=True)
    idempotency_key = models.CharField(max_length=120, unique=True)
    reversal_of = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.PROTECT, related_name='reversals'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        label = self.period_label or f'contribution #{self.pk}'
        return f'{self.agent.full_name} · {label}'


class FileCapPosting(models.Model):
    """Marks that one agent's cap charge for one file has been posted.

    A Dual file with two different agents posts independently per agent, so a
    single boolean on the file is not enough. The row also records fixed-plan
    postings whose monetary contribution is zero.
    """

    file = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.CASCADE, related_name='cap_postings',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='file_cap_postings',
    )
    amount_cents = models.BigIntegerField(default=0)
    cap_before_cents = models.PositiveBigIntegerField(null=True, blank=True)
    # Preserve the original inclusive calculation for already posted files.
    excludes_gst = models.BooleanField(default=False)
    posted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-posted_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent'], name='unique_file_agent_cap_posting',
            ),
        ]

    def __str__(self):
        return f'{self.agent.full_name} · {self.file.file_number} cap posting'


class CapPlanPeriod(models.Model):
    """Effective-dated commission plan / cap period per the client cap spec.

    The existing AgentProfile/CommissionPlanHistory fields remain intact for
    the current calculator. This model supports the reviewable spec engine
    without rewriting posted charges or historical plan terms.
    """

    plan = models.CharField(max_length=10, choices=AgentProfile.PLAN_CHOICES)
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_plan_periods',
    )
    split_percentage = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True,
    )
    fixed_fee_cents = models.BigIntegerField(default=0)
    annual_cap_cents = models.BigIntegerField(default=1_000_000)
    fee_after_cap_cents = models.BigIntegerField(default=25_000)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=4, default='0.0500')
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    requested_on = models.DateField(
        null=True, blank=True,
        help_text='Date the change was requested; effective_from is the explicit scheduled date.',
    )
    change_reason = models.TextField(blank=True)
    source_key = models.CharField(
        max_length=120, blank=True, default='', db_index=True,
        help_text='Stable source identity for an audited opening import; blank for ordinary periods.',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_from', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['agent', 'effective_from'],
                name='unique_cap_plan_period_start',
            ),
            models.UniqueConstraint(
                fields=['source_key'],
                condition=~models.Q(source_key=''),
                name='unique_cap_plan_period_source_key',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous is not None and (
                CapLedgerEntry.objects.filter(plan_period=self).exists()
                or CapLedgerEntry.objects.filter(
                    agent_id=previous.agent_id,
                    cap_period_start=previous.effective_from,
                ).exists()
            ):
                term_fields = (
                    'agent_id', 'plan', 'split_percentage', 'fixed_fee_cents',
                    'annual_cap_cents', 'fee_after_cap_cents', 'gst_rate',
                    'effective_from',
                )
                changed_terms = [
                    field for field in term_fields
                    if getattr(previous, field) != getattr(self, field)
                ]
                if changed_terms:
                    raise ValidationError(
                        'Plan terms with posted cap ledger history are immutable. '
                        'Preserve original posted terms and schedule a new future period.'
                    )
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.agent.full_name} · {self.effective_from} · {self.get_plan_display()}'


class CapDealOverride(models.Model):
    """Administrator-confirmed per-agent cap inputs for one transaction file.

    ``actual_commission_cents`` of zero is deliberately distinct from blank
    (unknown). ``qualifying_date`` is the confirmed removal/finalization or
    offer-acceptance date when the source dates are incomplete or ambiguous.
    """

    SOURCE_CHOICES = [
        ('condition_removal', 'Condition removal confirmed'),
        ('firm_finalization', 'Firm finalization confirmed'),
        ('offer_acceptance', 'Offer acceptance confirmed'),
        ('admin_confirmed', 'Administrator-confirmed date'),
    ]

    file = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.CASCADE,
        related_name='cap_deal_overrides',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_deal_overrides',
    )
    expected_commission_cents = models.BigIntegerField(null=True, blank=True)
    actual_commission_cents = models.BigIntegerField(null=True, blank=True)
    qualifying_date = models.DateField(null=True, blank=True)
    qualifying_date_source = models.CharField(
        max_length=30, choices=SOURCE_CHOICES, blank=True,
    )
    note = models.TextField(blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['file_id', 'agent_id']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent'], name='unique_cap_deal_override_file_agent',
            ),
            models.CheckConstraint(
                condition=models.Q(expected_commission_cents__isnull=True)
                | models.Q(expected_commission_cents__gte=0),
                name='cap_deal_expected_commission_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(actual_commission_cents__isnull=True)
                | models.Q(actual_commission_cents__gte=0),
                name='cap_deal_actual_commission_nonnegative',
            ),
        ]

    def __str__(self):
        return f'{self.file.file_number} · {self.agent.full_name} cap details'


class CapObligation(models.Model):
    """Invoice (receivable) or credit (payable) created from a cap settlement.

    Assessed charges live in ``CapLedgerEntry``; this record tracks only the
    unpaid/credit settlement remainder. Collecting or paying it records a
    ``CapObligationSettlement`` and never posts the cap charge or GST again.
    """

    DIRECTION_CHOICES = [
        ('receivable', 'Invoice — agent owes office'),
        ('payable', 'Credit — office owes agent'),
    ]

    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_obligations',
    )
    origin_file = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.PROTECT,
        related_name='cap_obligations',
    )
    origin_payout = models.ForeignKey(
        'transactions.AgentPayout', null=True, blank=True,
        on_delete=models.PROTECT, related_name='originated_cap_obligations',
    )
    cap_period_start = models.DateField()
    cap_period_end = models.DateField()
    direction = models.CharField(max_length=12, choices=DIRECTION_CHOICES)
    principal_cents = models.BigIntegerField(help_text='Pre-GST invoice or credit.')
    gst_cents = models.BigIntegerField(default=0)
    total_cents = models.BigIntegerField()
    origin_date = models.DateField()
    due_date = models.DateField()
    reason = models.TextField(blank=True)
    reference = models.CharField(max_length=160, blank=True, db_index=True)
    idempotency_key = models.CharField(max_length=200, unique=True)
    overdue_flagged_on = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['origin_date', 'due_date', 'pk']
        indexes = [
            models.Index(fields=['agent', 'origin_date']),
            models.Index(fields=['due_date']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(principal_cents__gte=0, gst_cents__gte=0, total_cents__gte=0),
                name='cap_obligation_amounts_nonnegative',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            previous = type(self).objects.filter(pk=self.pk).first()
            if previous is not None:
                immutable = (
                    'agent_id', 'origin_file_id', 'origin_payout_id',
                    'cap_period_start', 'cap_period_end', 'direction',
                    'principal_cents', 'gst_cents', 'total_cents',
                    'origin_date', 'due_date', 'reason', 'reference',
                    'idempotency_key', 'created_by_id',
                )
                changed = [
                    field for field in immutable
                    if getattr(previous, field) != getattr(self, field)
                ]
                if changed:
                    raise ValidationError(
                        'Cap invoice/credit history is immutable. Record a new '
                        'settlement or reversing adjustment instead.'
                    )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Cap invoices/credits are financial history and cannot be deleted.'
        )

    @property
    def settled_cents(self):
        return (
            self.settlements.aggregate(total=Sum('amount_cents'))['total'] or 0
        )

    @property
    def remaining_cents(self):
        return max(0, (self.total_cents or 0) - self.settled_cents)

    @property
    def settled_principal_cents(self):
        return self.settlements.aggregate(total=Sum('principal_cents'))['total'] or 0

    @property
    def settled_gst_cents(self):
        return self.settlements.aggregate(total=Sum('gst_cents'))['total'] or 0

    @property
    def remaining_principal_cents(self):
        return max(0, (self.principal_cents or 0) - self.settled_principal_cents)

    @property
    def remaining_gst_cents(self):
        return max(0, (self.gst_cents or 0) - self.settled_gst_cents)

    @property
    def status(self):
        if self.remaining_cents <= 0:
            return 'settled'
        if self.settled_cents > 0:
            return 'partially_settled'
        return 'open'

    @property
    def status_label(self):
        return {
            'settled': 'Settled',
            'partially_settled': 'Partially settled',
            'open': 'Open',
        }[self.status]

    def __str__(self):
        return f'{self.agent.full_name} · {self.get_direction_display()} · {format_cad_cents(self.total_cents)}'


class CapObligationSettlement(models.Model):
    """Append-only settlement against one cap invoice/credit."""

    METHOD_CHOICES = [
        ('payout_offset', 'Applied on payout'),
        ('manual_payment', 'Manual payment received'),
        ('manual_credit', 'Manual credit paid'),
        ('adjustment', 'Reversing adjustment'),
    ]

    obligation = models.ForeignKey(
        CapObligation, on_delete=models.PROTECT, related_name='settlements',
    )
    amount_cents = models.BigIntegerField()
    principal_cents = models.BigIntegerField(default=0)
    gst_cents = models.BigIntegerField(default=0)
    settled_on = models.DateField()
    method = models.CharField(max_length=20, choices=METHOD_CHOICES)
    payout = models.ForeignKey(
        'transactions.AgentPayout', null=True, blank=True,
        on_delete=models.PROTECT, related_name='cap_obligation_settlements',
    )
    reference = models.CharField(max_length=160, blank=True)
    note = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=220, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['settled_on', 'pk']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    amount_cents__gt=0, principal_cents__gte=0, gst_cents__gte=0,
                ),
                name='cap_obligation_settlement_amounts_positive',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError('Cap settlements are append-only and cannot be edited.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Cap settlements cannot be deleted.')

    def __str__(self):
        return f'{self.obligation_id} · {format_cad_cents(self.amount_cents)} · {self.settled_on}'


class CapPayoutReceipt(models.Model):
    """Durable per-file/per-agent receipt for the original payout Push.

    One receipt exists for each original payout even when no cap amount was
    due. It snapshots the preview/calculation and decision so an identical
    retry returns the original result rather than recalculating it.
    """

    file = models.ForeignKey(
        'transactions.TransactionFile', on_delete=models.PROTECT,
        related_name='cap_payout_receipts',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_payout_receipts',
    )
    payout = models.OneToOneField(
        'transactions.AgentPayout', on_delete=models.PROTECT,
        related_name='cap_receipt',
    )
    cap_period_start = models.DateField()
    cap_period_end = models.DateField()
    gross_commission_cents = models.BigIntegerField(default=0)
    gst_cents = models.BigIntegerField(default=0)
    total_commission_cents = models.BigIntegerField(default=0)
    deduction_before_gst_cents = models.BigIntegerField(default=0)
    deduction_gst_cents = models.BigIntegerField(default=0)
    deduction_with_gst_cents = models.BigIntegerField(default=0)
    invoice_before_gst_cents = models.BigIntegerField(default=0)
    invoice_gst_cents = models.BigIntegerField(default=0)
    invoice_total_cents = models.BigIntegerField(default=0)
    credit_before_gst_cents = models.BigIntegerField(default=0)
    credit_gst_cents = models.BigIntegerField(default=0)
    credit_total_cents = models.BigIntegerField(default=0)
    other_deductions_cents = models.BigIntegerField(default=0)
    net_payout_cents = models.BigIntegerField(default=0)
    preview_token = models.CharField(max_length=64, blank=True)
    receipt_data = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=220, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent'], name='unique_cap_payout_receipt_file_agent',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError('Cap payout receipts are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Cap payout receipts cannot be deleted.')

    def __str__(self):
        return f'{self.file.file_number} · {self.agent.full_name} · cap payout receipt'


class LegacyCapReconciliation(models.Model):
    """Audited reconciliation mapping for legacy CapContribution/FileCapPosting.

    One immutable mapping can recognize a paired CapContribution and
    FileCapPosting row as the same economic event (preventing double counting),
    or record a reviewed non-financial disposition (forecast, uncollected
    legacy charge, duplicate reference, zero-value posting or cancelled
    transaction target-zero reconciliation). Financial opening-balance mappings
    link to exactly one imported CapLedgerEntry; non-financial mappings create
    no ledger, obligation, payout or Trust entries.
    """

    DISPOSITION_CHOICES = [
        ('opening_balance', 'Collected opening cap balance (financial ledger import)'),
        ('forecast', 'Forecast only — not a collected charge'),
        ('uncollected_charge', 'Uncollected legacy charge — not collected commission'),
        ('duplicate_reference', 'Duplicate legacy reference — no additional commission'),
        ('zero_value', 'Zero-value legacy posting — no financial effect'),
        ('cancelled_transaction', 'Cancelled transaction — target reconciled to zero'),
    ]

    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT,
        related_name='legacy_cap_reconciliations',
    )
    transaction_file = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.PROTECT, related_name='legacy_cap_reconciliations',
    )
    plan_period = models.ForeignKey(
        CapPlanPeriod, null=True, blank=True, on_delete=models.PROTECT,
        related_name='legacy_cap_reconciliations',
    )
    legacy_contribution = models.OneToOneField(
        'CapContribution', null=True, blank=True, on_delete=models.PROTECT,
        related_name='legacy_reconciliation_mapping',
    )
    legacy_file_cap_posting = models.OneToOneField(
        'FileCapPosting', null=True, blank=True, on_delete=models.PROTECT,
        related_name='legacy_reconciliation_mapping',
    )
    legacy_payout = models.OneToOneField(
        'transactions.AgentPayout', null=True, blank=True, on_delete=models.PROTECT,
        related_name='legacy_reconciliation_mapping',
    )
    ledger_entry = models.OneToOneField(
        'CapLedgerEntry', null=True, blank=True, on_delete=models.PROTECT,
        related_name='legacy_reconciliation',
    )
    source_key = models.CharField(max_length=160, unique=True)
    disposition = models.CharField(max_length=30, choices=DISPOSITION_CHOICES)
    pre_gst_cents = models.BigIntegerField(default=0)
    gst_cents = models.BigIntegerField(default=0)
    source_date = models.DateField(null=True, blank=True)
    reason = models.TextField()
    operator = models.CharField(max_length=200)
    evidence_reference = models.CharField(max_length=200, blank=True)
    source_reference = models.CharField(max_length=200, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(disposition='opening_balance')
                    | models.Q(pre_gst_cents=0, gst_cents=0)
                ),
                name='legacy_cap_nonfinancial_amounts_zero',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError(
                'Legacy cap reconciliation mappings are immutable; create a new '
                'audited mapping instead.'
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Legacy cap reconciliation mappings are immutable and cannot be deleted.'
        )

    def __str__(self):
        return f'{self.agent.full_name} · {self.get_disposition_display()} · {self.source_key}'


class CapLedgerEntryQuerySet(models.QuerySet):
    def update(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries are immutable and cannot be updated.')

    def delete(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries are immutable and cannot be deleted.')

    def bulk_update(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries are immutable and cannot be bulk-updated.')

    def bulk_create(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries must be posted through the settlement service.')


class CapLedgerEntryManager(models.Manager.from_queryset(CapLedgerEntryQuerySet)):
    def update(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries are immutable and cannot be updated.')

    def delete(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries are immutable and cannot be deleted.')

    def bulk_create(self, *args, **kwargs):
        raise ValidationError('Cap ledger entries must be posted through the settlement service.')


class CapLedgerEntry(models.Model):
    """Append-only cap charge/adjustment ledger for the live cap-spec mode.

    Existing CapContribution/FileCapPosting history is never rewritten. This
    ledger is written only by the canonical commission-cap settlement service
    when ``BusinessConfig.cap_trigger_mode == 'condition_or_offer'``.
    """

    ENTRY_TYPE_CHOICES = [
        ('charge', 'Charge'),
        ('adjustment', 'Adjustment'),
    ]
    SETTLEMENT_TYPE_CHOICES = [
        ('payout', 'Payout settlement'),
        ('standalone', 'Standalone adjustment'),
        ('correction', 'Approved correction'),
        ('import', 'Opening import'),
    ]

    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_ledger_entries',
    )
    deal = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.PROTECT, related_name='cap_ledger_entries',
    )
    deal_key = models.CharField(max_length=120, blank=True, db_index=True)
    plan_period = models.ForeignKey(
        CapPlanPeriod, null=True, blank=True, on_delete=models.PROTECT,
        related_name='ledger_entries',
    )
    cap_period_start = models.DateField()
    cap_period_end = models.DateField()
    source_date = models.DateField(null=True, blank=True)
    entry_type = models.CharField(max_length=12, choices=ENTRY_TYPE_CHOICES)
    amount_cents = models.BigIntegerField(help_text='Pre-GST charge or adjustment; may be negative.')
    gst_cents = models.BigIntegerField(default=0)
    reason = models.TextField(blank=True)
    plan_snapshot = models.JSONField(default=dict, blank=True)
    calculation_detail = models.JSONField(default=dict, blank=True)
    settlement_type = models.CharField(
        max_length=20, choices=SETTLEMENT_TYPE_CHOICES, default='payout',
    )
    settling_payout = models.ForeignKey(
        'transactions.AgentPayout', null=True, blank=True,
        on_delete=models.PROTECT, related_name='cap_ledger_entries',
    )
    obligation = models.ForeignKey(
        CapObligation, null=True, blank=True,
        on_delete=models.PROTECT, related_name='ledger_entries',
    )
    reversal_of = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversals',
    )
    payout_key = models.CharField(max_length=160, blank=True, db_index=True)
    idempotency_key = models.CharField(max_length=200, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    posted_at = models.DateTimeField(auto_now_add=True)

    objects = CapLedgerEntryManager()

    class Meta:
        ordering = ['-posted_at', '-pk']

    def save(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError(
                'Posted cap ledger entries are immutable. Post a new adjustment instead.'
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Posted cap ledger entries cannot be deleted. Post a new adjustment instead.'
        )

    def __str__(self):
        return f'{self.agent.full_name} · {self.cap_period_start.year} · {self.amount_cents} cents'


@receiver(pre_delete, sender=CapLedgerEntry)
def _protect_cap_ledger_entry_entries_from_cascade(sender, instance, **kwargs):
    raise ValidationError('Posted cap ledger entries cannot be deleted or cascade-deleted.')


@receiver(pre_delete, sender=CapObligation)
def _protect_cap_obligations_from_cascade(sender, instance, **kwargs):
    raise ValidationError('Cap invoices/credits cannot be deleted or cascade-deleted.')


@receiver(pre_delete, sender=CapObligationSettlement)
def _protect_cap_obligation_settlements_from_cascade(sender, instance, **kwargs):
    raise ValidationError('Cap obligation settlements cannot be deleted or cascade-deleted.')


@receiver(pre_delete, sender=CapPayoutReceipt)
def _protect_cap_payout_receipts_from_cascade(sender, instance, **kwargs):
    raise ValidationError('Cap payout receipts cannot be deleted or cascade-deleted.')


@receiver(pre_delete, sender=LegacyCapReconciliation)
def _protect_legacy_cap_reconciliations_from_cascade(sender, instance, **kwargs):
    raise ValidationError(
        'Legacy cap reconciliation mappings cannot be deleted or cascade-deleted.'
    )
