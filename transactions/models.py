from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from agents.models import AgentProfile
from core.storage import private_document_storage


class TransactionFile(models.Model):
    STATUS_CHOICES = [
        ('active', 'Finalized'),
        ('pending', 'Pending'),
        ('sold', 'Sold'),
        ('cancelled', 'Cancelled'),
        ('void', 'Void'),
    ]
    TYPE_CHOICES = [
        ('residential', 'Residential'),
        ('condo', 'Condominium'),
        ('commercial', 'Commercial'),
    ]
    REPRESENTATION_CHOICES = [
        ('buyer', 'Buyer'),
        ('seller', 'Seller'),
        ('dual', 'Dual'),
    ]
    DUAL_MODE_CHOICES = [
        ('same', 'Same agent for both sides'),
        ('different', 'Different buyer and seller agents'),
    ]
    REVIEW_STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('under_review', 'Need Review'),
        ('corrections_requested', 'Corrections Requested'),
        ('approved', 'Approved'),
    ]
    PRIMARY_CRM_ROLE_CHOICES = [('buyer', 'Buyer'), ('seller', 'Seller')]

    file_number = models.CharField(max_length=20, unique=True, editable=False)
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='files',
        verbose_name='Assigned Agent',
    )
    dual_agent_mode = models.CharField(
        max_length=10, choices=DUAL_MODE_CHOICES, default='same',
        verbose_name='Dual agent setup',
    )
    buyer_agent = models.ForeignKey(
        AgentProfile, null=True, blank=True, on_delete=models.PROTECT,
        related_name='buyer_files', verbose_name='Buyer-side Agent',
    )
    seller_agent = models.ForeignKey(
        AgentProfile, null=True, blank=True, on_delete=models.PROTECT,
        related_name='seller_files', verbose_name='Seller-side Agent',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    status_reason = models.TextField(blank=True)
    status_changed_at = models.DateTimeField(null=True, blank=True)
    status_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
        verbose_name='Status changed by',
    )
    # Agent review workflow is deliberately separate from the transaction
    # status above. Approval never changes Pending / Finalized / Sold / Void.
    review_status = models.CharField(
        max_length=30, choices=REVIEW_STATUS_CHOICES, default='approved',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='created_transaction_files',
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='reviewed_transaction_files',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    corrections_requested_at = models.DateTimeField(null=True, blank=True)
    primary_crm_contact = models.ForeignKey(
        'crm.CrmContact', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='primary_files',
        help_text='One private CRM contact marked as the primary person on this deal.',
    )
    primary_crm_contact_role = models.CharField(
        max_length=10, choices=PRIMARY_CRM_ROLE_CHOICES, blank=True,
        verbose_name='Primary CRM contact is the',
    )
    type = models.CharField(max_length=15, choices=TYPE_CHOICES, default='residential')
    office = models.ForeignKey(
        'company.Office', null=True, blank=True, on_delete=models.PROTECT,
        related_name='files', help_text='Brokerage office responsible for this file.',
    )
    workspace_users = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name='workspace_files',
        help_text='Explicit workspace access for people who are not assigned agents.',
    )
    mls_no = models.CharField('MLS No.', max_length=60, blank=True)
    address = models.CharField(max_length=200)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    representation = models.CharField(max_length=10, choices=REPRESENTATION_CHOICES, default='buyer')

    # Buyer-side dates
    offer_date = models.DateField(null=True, blank=True)
    # Preserved original single condition-removal date. New category dates are
    # stored separately; no migration guesses which category an old value was.
    condition_removal_date = models.DateField(null=True, blank=True)
    mortgage_condition_date = models.DateField(
        'Mortgage approval condition deadline', null=True, blank=True,
    )
    inspection_condition_date = models.DateField(
        'Home inspection condition deadline', null=True, blank=True,
    )
    lawyer_condition_date = models.DateField(
        "Lawyer's approval condition deadline", null=True, blank=True,
    )
    other_condition_date = models.DateField(
        'Other condition deadline', null=True, blank=True,
    )
    possession_date = models.DateField(null=True, blank=True)
    # Seller / Dual dates and cheque record (kept separate from commission earnings)
    list_date = models.DateField(null=True, blank=True)
    billing_pushed_on = models.DateField(
        'Pushed to billing date', null=True, blank=True,
        help_text='Date the file was pushed to billing. Shown separately from cap and possession dates.',
    )
    # Deal milestones for the agent volume report. Admin-entered and optional;
    # never derived from possession or payout dates.
    pending_date = models.DateField(null=True, blank=True)
    close_date = models.DateField(null=True, blank=True)
    date_cheque_received = models.DateField(null=True, blank=True)
    cheque_amount_cents = models.BigIntegerField(null=True, blank=True)
    date_cheque_deposited = models.DateField(null=True, blank=True)

    # Details tab (admin-managed)
    comments = models.TextField('Internal Comments', blank=True)
    list_price_cents = models.BigIntegerField(null=True, blank=True)
    sale_price_cents = models.BigIntegerField(null=True, blank=True)
    trust_balance_cents = models.BigIntegerField('Trust Deposit', null=True, blank=True)
    balance_cents = models.BigIntegerField('Balance', null=True, blank=True)
    balance_received_date = models.DateField('Balance received date', null=True, blank=True)
    balance_deposited_date = models.DateField('Balance deposited date', null=True, blank=True)
    expected_agent_payout_cents = models.BigIntegerField(null=True, blank=True)
    payout_date = models.DateField(null=True, blank=True)
    cap_posting_done = models.BooleanField('Cap posting done', default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.file_number} — {self.address}'

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse('file_detail', kwargs={'pk': self.pk})

    @property
    def status_label(self):
        return self.get_status_display()

    @property
    def badge_class(self):
        return {
            'active': 'badge-active', 'pending': 'badge-pending',
            'sold': 'badge-sold', 'cancelled': 'badge-cancelled',
            'void': 'badge-void',
        }.get(self.status, 'badge-neutral')

    @property
    def is_void(self):
        return self.status == 'void'

    @property
    def is_cancelled(self):
        return self.status == 'cancelled'

    @property
    def review_badge_class(self):
        return {
            'draft': 'badge-neutral',
            'under_review': 'badge-pending',
            'approved': 'badge-active',
        }.get(self.review_status, 'badge-neutral')

    @property
    def is_agent_created(self):
        return bool(
            self.created_by_id
            and getattr(self.created_by, 'role', None) == 'agent'
        )

    @property
    def is_agent_draft(self):
        return self.review_status == 'draft'

    @property
    def is_finalized(self):
        """True once an administrator has finalized the file for billing."""
        return self.status in {'active', 'sold'}

    @property
    def show_buyer_fields(self):
        return self.representation in {'buyer', 'dual'}

    @property
    def show_seller_fields(self):
        return self.representation in {'seller', 'dual'}

    @property
    def assigned_agent_list(self):
        """Every CB Elite agent represented on this file, buyer side first."""
        from transactions.services import assigned_agents
        return assigned_agents(self)

    @property
    def assigned_agents_label(self):
        names = [agent.full_name for agent in self.assigned_agent_list]
        return ' / '.join(names) if names else self.agent.full_name

    def _normalize_side_agents(self):
        """Keep ``agent``, ``buyer_agent`` and ``seller_agent`` consistent.

        ``agent`` remains the primary/listing agent for older code paths.
        Buyer/Seller files keep one side populated; Dual files with the same
        agent mirror both sides; Dual files with different agents use the buyer
        agent as the primary convenience value.
        """
        if self.representation == 'buyer':
            agent = self.agent or self.buyer_agent
            if agent is not None:
                self.agent = agent
                self.buyer_agent = agent
            self.seller_agent = None
            self.dual_agent_mode = 'same'
        elif self.representation == 'seller':
            agent = self.agent or self.seller_agent
            if agent is not None:
                self.agent = agent
                self.seller_agent = agent
            self.buyer_agent = None
            self.dual_agent_mode = 'same'
        elif self.representation == 'dual':
            if self.dual_agent_mode == 'different' and self.buyer_agent and self.seller_agent:
                self.agent = self.buyer_agent
            else:
                agent = self.agent or self.buyer_agent or self.seller_agent
                if agent is not None:
                    self.agent = agent
                    self.buyer_agent = agent
                    self.seller_agent = agent
                self.dual_agent_mode = 'same'

    def save(self, *args, **kwargs):
        self._normalize_side_agents()
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.representation == 'buyer' and self.pk is None:
            seller_fields = {
                'list_date': self.list_date,
                'date_cheque_received': self.date_cheque_received,
                'cheque_amount_cents': self.cheque_amount_cents,
                'trust_balance_cents': self.trust_balance_cents,
                'date_cheque_deposited': self.date_cheque_deposited,
            }
            if any(v not in (None, '', 0) for v in seller_fields.values()):
                raise ValidationError(
                    'Seller cheque and listing fields do not apply to a Buyer file. '
                    'Change representation to Seller or Dual to record them.'
                )
        if (
            self.representation == 'dual'
            and self.dual_agent_mode == 'different'
            and self.buyer_agent_id
            and self.seller_agent_id
            and self.buyer_agent_id == self.seller_agent_id
        ):
            raise ValidationError(
                'Choose two different agents for a Dual file, or use the same agent '
                'for both sides.'
            )


class AgentFileAction(models.Model):
    """Append-only history for the agent draft and review workflow.

    The file FK is nullable so a deleted draft keeps its action history. The
    file number and agent name are snapshots, so those records remain readable
    after the file or account is removed.
    """

    ACTION_CHOICES = [
        ('created', 'Draft created'),
        ('edited', 'Draft edited'),
        ('deleted', 'Draft deleted'),
        ('submitted', 'Submitted for review'),
        ('delete_blocked', 'Deletion blocked after submission'),
        ('corrections_requested', 'Corrections requested'),
        ('resubmitted', 'Resubmitted after corrections'),
        ('comment_added', 'Office comment added'),
        ('approved', 'Approved by admin'),
    ]

    file = models.ForeignKey(
        TransactionFile, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='agent_actions',
    )
    file_number = models.CharField(max_length=20, blank=True)
    agent = models.ForeignKey(
        AgentProfile, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='file_actions',
    )
    agent_name = models.CharField(max_length=150, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='agent_file_actions',
    )
    action = models.CharField(max_length=30, choices=ACTION_CHOICES)
    detail = models.TextField(blank=True)
    # Point-in-time values for submitted/resubmitted actions. This keeps prior
    # submissions readable without turning the live file into a version history.
    snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.get_action_display()} · {self.file_number or "deleted file"}'

    @classmethod
    def record(cls, file, action, actor=None, agent=None, detail='', snapshot=None):
        file_number = file.file_number if file is not None else ''
        if agent is None and file is not None:
            agent = file.agent
        return cls.objects.create(
            file=file,
            file_number=file_number,
            agent=agent,
            agent_name=agent.full_name if agent is not None else '',
            actor=actor,
            action=action,
            detail=detail,
            snapshot=snapshot or {},
        )


class FileReviewComment(models.Model):
    """Append-only office review comments and correction requests for a file."""

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='review_comments',
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    body = models.TextField()
    is_correction_request = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return f'{self.file.file_number} review comment'

    @property
    def reviewer_name(self):
        if self.author is None:
            return 'Brokerage office'
        return self.author.get_full_name() or self.author.email or 'Brokerage office'


class TrustDeposit(models.Model):
    """One trust entry for a file: a cheque received, or an adjustment.

    An entry may be recorded before it is deposited. It counts towards the
    trust balance once it has a deposit date and a non-zero amount, so an
    undeposited cheque never changes the balance. The amount may be negative:
    a negative entry is an adjustment and shows as a debit.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='trust_deposits',
    )
    amount_cents = models.BigIntegerField(null=True, blank=True)
    date_received = models.DateField(null=True, blank=True)
    date_deposited = models.DateField(null=True, blank=True)
    cheque_date = models.DateField('Cheque date', null=True, blank=True)
    # Kept for the record only. The deposit date now decides whether an entry
    # is counted, so this column is not read when the balance is worked out.
    deposited = models.BooleanField(default=False)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    # The opening deposit: the trust cheque entered when the file was created.
    # Any further trust received is a separate row, so Current Trust is the
    # opening deposited value plus the additional deposits.
    is_opening = models.BooleanField(default=False)
    # Set only by the data migration that imported the original single record.
    legacy_imported = models.BooleanField(default=False)
    # Expanded trust-module fields (reviewable extension of the existing ledger;
    # existing rows keep their values and remain counted as before).
    METHOD_CHOICES = [
        ('cheque', 'Cheque'),
        ('e_transfer', 'E-transfer'),
        ('other', 'Other approved method'),
    ]
    payer = models.CharField(max_length=150, blank=True)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='cheque', blank=True)
    date_cleared = models.DateField(null=True, blank=True)
    receipt_no = models.BigIntegerField(null=True, blank=True, unique=True)
    receipt_sent_offeror_on = models.DateField(null=True, blank=True)
    receipt_sent_offeree_on = models.DateField(null=True, blank=True)
    scan = models.FileField(
        storage=private_document_storage, upload_to='trust/scans/', blank=True,
    )
    migrated = models.BooleanField(default=False)
    reverses_payout = models.OneToOneField(
        'TrustPayout', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversed_by_deposit',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date_received', 'pk']

    def __str__(self):
        return f'{self.file.file_number} · trust deposit #{self.pk}'

    @property
    def is_posted(self):
        """True once this entry is part of the confirmed trust history.

        A deposit date and a non-zero amount are both required. The amount may
        be negative: a negative entry is an adjustment and reduces the
        balance rather than adding to it.
        """
        return bool(self.date_deposited and self.amount_cents)

    @property
    def is_adjustment(self):
        return bool(self.amount_cents and self.amount_cents < 0)

    @property
    def entry_type(self):
        return 'Adjustment' if self.is_adjustment else 'Deposit'

    @property
    def is_cleared(self):
        return bool(self.date_cleared)

    @property
    def has_reversal(self):
        return TrustPayout.objects.filter(reverses_deposit=self).exists()

    @property
    def status_label(self):
        if not self.is_posted:
            return 'Received' if self.date_received else 'Entered'
        if self.has_reversal:
            return 'NSF / reversed'
        return 'Cleared' if self.is_cleared else 'Deposited'

    @property
    def needs_broker_review(self):
        return bool(self.cheque_date and self.date_received and self.cheque_date > self.date_received)


class TrustBalancePayment(models.Model):
    """An additional amount received (for example from a lawyer) for a file.

    Separate from the initial trust deposit and never calculated automatically:
    an administrator records the actual amount. It counts towards the trust
    balance once it has a deposit date and a non-zero amount. A negative
    amount is an adjustment and shows as a debit.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='trust_balance_payments',
    )
    amount_cents = models.BigIntegerField(null=True, blank=True)
    received_from = models.CharField('Received from', max_length=150, blank=True)
    date_received = models.DateField(null=True, blank=True)
    date_deposited = models.DateField(null=True, blank=True)
    cheque_date = models.DateField('Cheque date', null=True, blank=True)
    # Kept for the record only; the deposit date decides what is counted.
    deposited = models.BooleanField(default=False)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    payer = models.CharField(max_length=150, blank=True)
    method = models.CharField(max_length=20, choices=TrustDeposit.METHOD_CHOICES, default='cheque', blank=True)
    date_cleared = models.DateField(null=True, blank=True)
    receipt_no = models.BigIntegerField(null=True, blank=True, unique=True)
    scan = models.FileField(
        storage=private_document_storage, upload_to='trust/scans/', blank=True,
    )
    migrated = models.BooleanField(default=False)
    reverses_payout = models.OneToOneField(
        'TrustPayout', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversed_by_balance',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date_received', 'pk']

    def __str__(self):
        return f'{self.file.file_number} · balance payment #{self.pk}'

    @property
    def is_posted(self):
        """True once this entry is part of the confirmed trust history."""
        return bool(self.date_deposited and self.amount_cents)

    @property
    def is_adjustment(self):
        return bool(self.amount_cents and self.amount_cents < 0)

    @property
    def entry_type(self):
        return 'Adjustment' if self.is_adjustment else 'Balance'

    @property
    def is_cleared(self):
        return bool(self.date_cleared)

    @property
    def status_label(self):
        if not self.is_posted:
            return 'Received' if self.date_received else 'Entered'
        return 'Cleared' if self.is_cleared else 'Deposited'


class TrustPayout(models.Model):
    """A payment made out of the file's trust money.

    The amount is the actual amount paid and is always entered by an
    administrator; it is never derived from the commission or payout figures on
    the file. A payout counts towards the trust balance once it has a paid date
    and a non-zero amount, and it always reduces the balance (a debit).

    ``payment_type`` separates the stages of the commission payout workflow:
    an outside brokerage payment, a seller's-lawyer payment of an excess, the
    transfer to the brokerage's own account, and any other recorded payment.
    """

    PAYMENT_TYPE_CHOICES = [
        ('other', 'Other payment'),
        ('outside_brokerage', 'Outside brokerage payment'),
        ('seller_lawyer', "Seller's lawyer payment"),
        ('brokerage_account', 'Transfer to brokerage account'),
        ('agent_payout', 'Agent payout'),
        ('trust_return', 'Return of trust funds'),
        ('deposit_refund', 'Deposit refund'),
        ('listing_brokerage', 'Deposit to listing brokerage'),
        ('nsf_reversal', 'NSF / returned deposit reversal'),
    ]
    METHOD_CHOICES = [
        ('cheque', 'Cheque'),
        ('e_transfer', 'E-transfer'),
        ('direct_transfer', 'Direct transfer'),
        ('other', 'Other approved method'),
    ]
    SIDE_CHOICES = [('buyer', 'Buyer side'), ('seller', 'Seller side')]

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='trust_payouts',
    )
    payment_type = models.CharField(
        max_length=30, choices=PAYMENT_TYPE_CHOICES, default='other',
    )
    side = models.CharField(max_length=10, choices=SIDE_CHOICES, blank=True)
    amount_cents = models.BigIntegerField(null=True, blank=True)
    paid_to = models.CharField('Paid to', max_length=150, blank=True)
    date_paid = models.DateField('Date paid', null=True, blank=True)
    cheque_date = models.DateField('Cheque date', null=True, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='cheque', blank=True)
    date_cleared = models.DateField(null=True, blank=True)
    scan = models.FileField(
        storage=private_document_storage, upload_to='trust/scans/', blank=True,
    )
    migrated = models.BooleanField(default=False)
    reverses_deposit = models.OneToOneField(
        'TrustDeposit', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversal_payout',
    )
    reverses_balance_payment = models.OneToOneField(
        'TrustBalancePayment', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversal_payout',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date_paid', 'pk']

    def __str__(self):
        return f'{self.file.file_number} · trust payout #{self.pk}'

    @property
    def is_posted(self):
        """True once this payout is part of the confirmed trust history."""
        return bool(self.date_paid and self.amount_cents)

    @property
    def is_cleared(self):
        return bool(self.date_cleared)

    @property
    def has_reversal(self):
        return (
            TrustDeposit.objects.filter(reverses_payout=self).exists()
            or TrustBalancePayment.objects.filter(reverses_payout=self).exists()
        )

    @property
    def status_label(self):
        if not self.is_posted:
            return 'Entered'
        if self.payment_type == 'nsf_reversal':
            return 'NSF reversal'
        if self.has_reversal:
            return 'Reversed'
        return 'Cleared' if self.is_cleared else 'Issued'

    @property
    def entry_type(self):
        return {
            'outside_brokerage': 'Outside brokerage',
            'seller_lawyer': 'Seller lawyer',
            'brokerage_account': 'Brokerage transfer',
            'agent_payout': 'Agent payout',
            'trust_return': 'Trust return',
            'deposit_refund': 'Deposit refund',
            'listing_brokerage': 'Listing brokerage',
            'nsf_reversal': 'NSF reversal',
        }.get(self.payment_type, 'Payout')


class NonTrustReceipt(models.Model):
    """Money received outside trust (for example buyer-side commission to chequing).

    This record is deliberately not part of the trust ledger and never changes
    any trust balance or trial balance.
    """

    SOURCE_CHOICES = [
        ('buyer_commission', 'Buyer-side commission received to chequing'),
        ('other', 'Other non-trust receipt'),
    ]
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='non_trust_receipts',
    )
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES, default='buyer_commission')
    amount_cents = models.BigIntegerField()
    received_on = models.DateField()
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_on', '-pk']

    def __str__(self):
        return f'{self.file.file_number} · non-trust receipt {self.amount_cents}'


class CommissionPayoutState(models.Model):
    """The commission payout workflow state for one Seller or Dual file.

    The equality check between Current Trust and the expected commission is a
    condition for *starting* the payout, not for continuing it. This snapshot
    records the expected total and outside brokerage amount at the moment the
    administrator started the payout, so later payouts do not re-open the
    comparison. If Billing or the trust entries change after ``checked_at``,
    the workflow is flagged for review instead of silently continuing.
    """

    file = models.OneToOneField(
        TransactionFile, on_delete=models.CASCADE, related_name='payout_state',
    )
    expected_total_cents = models.BigIntegerField()
    outside_required_cents = models.BigIntegerField(default=0)
    trust_at_start_cents = models.BigIntegerField(default=0)
    started_at = models.DateTimeField(default=timezone.now)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    # Baseline for detecting later trust-entry edits; moved forward on recalculate.
    checked_at = models.DateTimeField(default=timezone.now)
    recalculated_at = models.DateTimeField(null=True, blank=True)
    recalculated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    notes = models.TextField(blank=True)

    def __str__(self):
        return f'{self.file.file_number} · commission payout state'


class OutsideBrokeragePayment(models.Model):
    """Record of money payable to or from an outside brokerage on one file.

    This is a record only. It never posts a trust debit: the confirmed
    payment workflow still has to be defined by the brokerage and accountant.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Cheque sent'),
        ('cleared', 'Cleared'),
    ]

    file = models.OneToOneField(
        TransactionFile, on_delete=models.CASCADE, related_name='outside_brokerage',
    )
    brokerage_contact = models.ForeignKey(
        'contacts.Contact', null=True, blank=True, on_delete=models.PROTECT,
        related_name='+', verbose_name='Outside brokerage contact',
    )
    brokerage_name = models.CharField(
        'Outside brokerage name', max_length=150, blank=True,
        help_text='Used when no saved contact is selected.',
    )
    amount_cents = models.BigIntegerField(null=True, blank=True)
    cheque_date = models.DateField('Cheque date', null=True, blank=True)
    cheque_date_sent = models.DateField(null=True, blank=True)
    cheque_date_deposited = models.DateField(null=True, blank=True)
    reference = models.CharField('Cheque / payment reference', max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.file.file_number} · outside brokerage'

    @property
    def amount_state(self):
        """Distinguish an untouched amount from an explicit zero."""
        if self.amount_cents is None:
            return 'not_entered'
        if self.amount_cents == 0:
            return 'not_required'
        return 'amount'

    @property
    def display_name(self):
        if self.brokerage_contact is not None:
            return self.brokerage_contact.display_name
        return self.brokerage_name or 'Not entered'

    @property
    def display_status(self):
        if self.amount_state == 'not_entered':
            return 'Not entered'
        if self.amount_state == 'not_required':
            return 'No payment required'
        return self.get_status_display()


# -- transaction workspace -------------------------------------------------
def workspace_document_path(instance, filename):
    return f'workspace/documents/{instance.file_id}/{filename}'


class TaskTemplate(models.Model):
    """Administrator-managed task list template, optionally scoped by office."""

    AVAILABILITY_CHOICES = [
        ('all', 'All offices'),
        ('regions', 'Selected regions'),
        ('offices', 'Selected offices'),
    ]

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    availability = models.CharField(
        max_length=10, choices=AVAILABILITY_CHOICES, default='all',
    )
    regions = models.ManyToManyField(
        'company.Region', blank=True, related_name='task_templates',
    )
    offices = models.ManyToManyField(
        'company.Office', blank=True, related_name='task_templates',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def is_available_for(self, transaction_file) -> bool:
        if self.availability == 'all':
            return True
        office = transaction_file.office
        if office is None:
            return False
        if self.availability == 'regions':
            return bool(office.region_id) and self.regions.filter(pk=office.region_id).exists()
        return self.offices.filter(pk=office.pk).exists()


class TaskTemplateItem(models.Model):
    """One task definition inside a template. Copied on apply, never followed."""

    template = models.ForeignKey(
        TaskTemplate, on_delete=models.CASCADE, related_name='items',
    )
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    is_required = models.BooleanField(default=True)
    requires_review = models.BooleanField(default=False)
    due_offset_days = models.PositiveIntegerField(
        null=True, blank=True, help_text='Days after applying the template.',
    )
    assigned_role = models.ForeignKey(
        'company.Role', null=True, blank=True, on_delete=models.PROTECT, related_name='+',
    )
    document_type = models.CharField(max_length=80, blank=True)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['position', 'pk']

    def __str__(self):
        return f'{self.template.name}: {self.name}'


class WorkspaceDocument(models.Model):
    STATUS_CHOICES = [('uploaded', 'Uploaded'), ('reviewed', 'Reviewed')]

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='workspace_documents',
    )
    name = models.CharField(max_length=200)
    document_type = models.CharField(max_length=80, blank=True)
    uploaded_file = models.FileField(
        storage=private_document_storage, upload_to=workspace_document_path,
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='uploaded')

    class Meta:
        ordering = ['-uploaded_at', '-pk']

    def __str__(self):
        return self.name


class WorkspaceTask(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('in_review', 'In review'),
        ('completed', 'Completed'),
    ]

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='workspace_tasks',
    )
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    is_required = models.BooleanField(default=True)
    requires_review = models.BooleanField(default=False)
    due_date = models.DateField(null=True, blank=True)
    assigned_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    assigned_role = models.ForeignKey(
        'company.Role', null=True, blank=True, on_delete=models.PROTECT, related_name='+',
    )
    document_type = models.CharField(max_length=80, blank=True)
    document = models.ForeignKey(
        WorkspaceDocument, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='tasks',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    source_template_name = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['due_date', 'pk']

    def __str__(self):
        return f'{self.file.file_number}: {self.name}'

    @property
    def is_done(self):
        return self.status == 'completed'

    @property
    def assigned_label(self):
        if self.assigned_user_id:
            return self.assigned_user.get_full_name() or self.assigned_user.email
        if self.assigned_role_id:
            return f'Role: {self.assigned_role.name}'
        return 'Unassigned'


class WorkspaceParticipant(models.Model):
    """An existing agent, an address-book contact or an external participant."""

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='workspace_participants',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    contact = models.ForeignKey(
        'contacts.Contact', null=True, blank=True, on_delete=models.PROTECT,
        related_name='+',
    )
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    role = models.CharField(max_length=80)
    is_external = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['role', 'name', 'pk']

    def __str__(self):
        return f'{self.role}: {self.name}'


class WorkspaceEvent(models.Model):
    """Activity history for one transaction workspace."""

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='workspace_events',
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    kind = models.CharField(max_length=40)
    detail = models.CharField(max_length=255, blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-occurred_at', '-pk']

    def __str__(self):
        return f'{self.kind}: {self.detail}'


class TrustFileProfile(models.Model):
    """Reviewed trust-module header details for a file.

    Kept separate from the existing transaction status; enabling these fields
    does not change the established trust workflow or move money.
    """

    SIDE_CHOICES = [
        ('seller', 'Seller'),
        ('buyer', 'Buyer'),
        ('dual', 'Dual'),
    ]
    DEAL_TYPE_CHOICES = [
        ('resale', 'Resale'),
        ('new_home', 'New home'),
        ('shay_homes', 'Shay Homes'),
    ]
    STATUS_CHOICES = [
        ('open', 'Open'),
        ('on_hold', 'On hold'),
        ('closed', 'Closed'),
    ]
    CONDITION_CHOICES = [
        ('subject', 'Subject to conditions'),
        ('satisfied', 'Conditions satisfied / firm'),
        ('collapsed', 'Collapsed / not satisfied'),
    ]

    file = models.OneToOneField(
        TransactionFile, on_delete=models.CASCADE, related_name='trust_profile',
    )
    side = models.CharField(max_length=10, choices=SIDE_CHOICES, blank=True)
    deal_type = models.CharField(max_length=15, choices=DEAL_TYPE_CHOICES, default='resale')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='open')
    condition_status = models.CharField(
        max_length=12, choices=CONDITION_CHOICES, default='subject',
    )
    acceptance_date = models.DateField(null=True, blank=True)
    buyer_lawyer = models.CharField(max_length=150, blank=True)
    seller_lawyer = models.CharField(max_length=150, blank=True)
    other_brokerage = models.CharField(max_length=150, blank=True)
    initial_deposit_held_by_builder = models.BooleanField(
        default=False,
        help_text='Shay Homes seller/dual initial deposit held by builder; not money in our trust ledger.',
    )
    hold_reason = models.CharField(max_length=300, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.file.file_number} trust profile'


class BusinessHoliday(models.Model):
    """Maintained Manitoba business-day holiday calendar for deadline flags."""

    date = models.DateField(unique=True)
    name = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f'{self.date} {self.name}'.strip()


class TrustPeriodLock(models.Model):
    """Month-end trust period lock; unlocking requires an authorized reason."""

    month_end = models.DateField(unique=True)
    locked_at = models.DateTimeField(default=timezone.now)
    locked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    unlocked_at = models.DateTimeField(null=True, blank=True)
    unlocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    unlock_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-month_end']

    @property
    def is_locked(self):
        return self.unlocked_at is None


class QuickBooksReconciliation(models.Model):
    """Monthly uploaded QuickBooks trust-account reconciliation (record only)."""

    month_end = models.DateField(unique=True)
    trust_account_balance_cents = models.BigIntegerField(null=True, blank=True)
    trial_balance_cents = models.BigIntegerField(null=True, blank=True)
    uploaded_file = models.FileField(
        storage=private_document_storage, upload_to='trust/reconciliations/', blank=True,
    )
    notes = models.TextField(blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-month_end']

    @property
    def difference_cents(self):
        if self.trust_account_balance_cents is None or self.trial_balance_cents is None:
            return None
        return self.trial_balance_cents - self.trust_account_balance_cents
