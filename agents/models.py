import calendar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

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
        return (
            f'{self.full_name} — '
            f'{self.user.email or self.user.username or "no email"}'
        )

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
        ]

    def __str__(self):
        return f'{self.agent.full_name} · {self.effective_from} · {self.get_plan_display()}'


class CapLedgerEntry(models.Model):
    """Append-only cap charge/adjustment ledger for the reviewable spec engine.

    Existing CapContribution/FileCapPosting history is never rewritten. This
    ledger is only written by the explicit spec-engine service and is not
    enabled for automatic real-money postings until accounting confirms rules.
    """

    ENTRY_TYPE_CHOICES = [
        ('charge', 'Charge'),
        ('adjustment', 'Adjustment'),
    ]

    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='cap_ledger_entries',
    )
    deal = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.PROTECT, related_name='cap_ledger_entries',
    )
    plan_period = models.ForeignKey(
        CapPlanPeriod, null=True, blank=True, on_delete=models.PROTECT,
        related_name='ledger_entries',
    )
    cap_period_start = models.DateField()
    cap_period_end = models.DateField()
    entry_type = models.CharField(max_length=12, choices=ENTRY_TYPE_CHOICES)
    amount_cents = models.BigIntegerField(help_text='Pre-GST charge or adjustment; may be negative.')
    gst_cents = models.BigIntegerField(default=0)
    reason = models.TextField(blank=True)
    payout_key = models.CharField(max_length=160, blank=True, db_index=True)
    idempotency_key = models.CharField(max_length=200, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    posted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-posted_at', '-pk']

    def __str__(self):
        return f'{self.agent.full_name} · {self.cap_period_start.year} · {self.amount_cents} cents'
