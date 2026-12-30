from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from agents.models import AgentProfile
from core.storage import private_document_storage


LEGACY_DEAL_TYPE_LABELS = {
    'resale': 'Resale',
    'new_home': 'New Construction',
    'shay_homes': 'Shay Homes',
}


class DealType(models.Model):
    """Administrator/Broker managed Deal Type option with a stable internal key.

    Existing transaction records keep their stable string key; editing the
    visible name never changes historical financial/trust workflow behaviour.
    """

    key = models.CharField(max_length=15, unique=True, editable=False)
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)
    office_only = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return self.name


class PostedFinancialRecordMixin:
    """Protect posted financial history from edits or deletion.

    Only permitted non-financial metadata may be added after posting (for
    example a bank clearance date, a receipt-copy date or an attachment).
    Corrections must be posted as new audited reversal/credit entries.
    """

    immutable_financial_fields = ()
    allow_scan_update = True

    def _stored_record(self):
        if not self.pk:
            return None
        return type(self)._base_manager.filter(pk=self.pk).first()

    def save(self, *args, **kwargs):
        if self._state.adding and hasattr(self, 'offer_number'):
            self.offer_number = self.file.offer_number
            if isinstance(self, TrustPayout):
                source = (self.refund_of_deposit or self.refund_of_balance_payment
                          or self.reverses_deposit or self.reverses_balance_payment)
                if source:
                    self.offer_number = source.offer_number
                elif self.payment_type in ('trust_return', 'deposit_refund') and not self.file.offer_date:
                    self.offer_number = max(1, self.offer_number - 1)
            elif self.reverses_payout_id:
                self.offer_number = self.reverses_payout.offer_number
        previous = self._stored_record()
        if previous is not None and getattr(previous, 'is_posted', False):
            changed = []
            for field_name in self.immutable_financial_fields:
                old = getattr(previous, field_name)
                new = getattr(self, field_name)
                if hasattr(old, 'name'):
                    old = old.name if old else ''
                if hasattr(new, 'name'):
                    new = new.name if new else ''
                if old != new:
                    changed.append(field_name)
            if changed:
                raise ValidationError(
                    'Posted financial entries are immutable and cannot be edited. '
                    'Post an audited reversal or credit entry instead.'
                )
            # Clearance/receipt-delivery evidence may be added once, never rewritten.
            for date_field in (
                'date_cleared', 'receipt_sent_offeror_on', 'receipt_sent_offeree_on',
            ):
                if hasattr(previous, date_field):
                    old = getattr(previous, date_field)
                    new = getattr(self, date_field)
                    if old is not None and new != old:
                        raise ValidationError(
                            'Posted financial dates cannot be rewritten. '
                            'Post a correction or reversal instead.'
                        )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        previous = self._stored_record()
        if previous is not None and getattr(previous, 'is_posted', True):
            raise ValidationError(
                'Posted financial history cannot be deleted. '
                'Post a documented reversal/correction instead.'
            )
        return super().delete(*args, **kwargs)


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

    # Official office file number assigned by an administrator. NULL means an
    # agent-created file that has not yet been numbered by the office; SQLite
    # allows multiple NULLs while still enforcing uniqueness for real numbers.
    file_number = models.CharField(
        max_length=20, unique=True, editable=False, null=True, blank=True,
    )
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
    deal_type = models.CharField(
        max_length=15, default='resale',
        verbose_name='Deal Type',
        help_text='Stable Deal Type key managed through Settings.',
    )
    deal_type_review_flagged = models.BooleanField(
        default=False,
        help_text='Existing file defaulted to Resale during migration; administrator should confirm.',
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
    MULTIPLE_OFFERS_CHOICES = [
        ('', 'Not entered'),
        ('yes', 'Yes'),
        ('no', 'No'),
    ]
    multiple_offers = models.CharField(
        'Multiple Offers?', max_length=3, choices=MULTIPLE_OFFERS_CHOICES,
        blank=True, default='',
        help_text='Leave unanswered until confirmed; drafts allow it to be blank.',
    )
    CONDITIONS_STATUS_CHOICES = [
        ('', 'Not answered'),
        ('yes', 'Yes — conditions apply'),
        ('no', 'No conditions'),
    ]
    conditions_status = models.CharField(
        'Conditions?', max_length=3, choices=CONDITIONS_STATUS_CHOICES,
        blank=True, default='',
        help_text='Explicit Yes or No on the deal sheet; blank stays unanswered.',
    )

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
    other_condition_text = models.CharField(
        'Other condition name / custom text', max_length=200, blank=True,
    )
    possession_date = models.DateField(null=True, blank=True)
    # Seller / Dual dates and cheque record (kept separate from commission earnings)
    list_date = models.DateField(null=True, blank=True)
    listing_expiry = models.DateField(null=True, blank=True)
    listing_withdrawn = models.BooleanField(default=False)
    offer_number = models.PositiveIntegerField(default=1)
    trade_reference = models.CharField(max_length=30, blank=True)

    @property
    def listing_status(self):
        if self.representation not in ('seller', 'dual') or self.status != 'pending':
            return ''
        if self.listing_withdrawn:
            return 'Withdrawn'
        if self.offer_date:
            return 'Offer accepted' if getattr(getattr(self, 'trust_profile', None), 'acceptance_date', None) else 'Offer written'
        if self.listing_expiry and self.listing_expiry <= timezone.localdate():
            return 'Expired'
        return 'Active'

    @property
    def is_new_listing(self):
        return self.review_status == 'draft' and not self.offer_date and self.listing_status == 'Active'

    @property
    def office_notice_key(self):
        """Match a visible queue row to this particular submission or offer."""
        if self.review_status == 'under_review':
            return f'review-{self.pk}-{self.submitted_at}'
        if self.review_status == 'draft' and self.status == 'pending':
            if self.listing_status == 'Offer accepted':
                return f'offer-{self.pk}-{self.offer_number}'
            if self.offer_number == 1:
                return f'draft-{self.pk}'
        return ''

    @property
    def possession_complete(self):
        return bool(self.is_finalized and self.possession_date and self.possession_date <= timezone.localdate())

    def trade_label(self, number):
        base = self.file_number or f'Draft {self.pk}'
        if self.offer_number == 1:
            return self.trade_reference or base
        suffix = ''
        while number:
            number, letter = divmod(number - 1, 26)
            suffix = chr(65 + letter) + suffix
        return base + suffix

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
    commission_note = models.TextField(
        'Commission note (office only)', blank=True,
        help_text='Office-controlled note for human reference. Never affects calculations or agent-visible data.',
    )
    list_price_cents = models.BigIntegerField(null=True, blank=True)
    sale_price_cents = models.BigIntegerField(null=True, blank=True)
    trust_balance_cents = models.BigIntegerField('Trust Deposit', null=True, blank=True)
    balance_cents = models.BigIntegerField('Balance', null=True, blank=True)
    balance_received_date = models.DateField('Balance received date', null=True, blank=True)
    balance_deposited_date = models.DateField('Balance deposited date', null=True, blank=True)
    expected_agent_payout_cents = models.BigIntegerField(null=True, blank=True)
    review_estimate_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    payout_date = models.DateField(null=True, blank=True)
    cap_posting_done = models.BooleanField('Cap posting done', default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='completed_transaction_files',
        verbose_name='Completed by',
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.display_file_number} — {self.address}'

    def get_deal_type_display(self):
        key = self.deal_type or ''
        if not key:
            return ''
        label = DealType.objects.filter(key=key).values_list('name', flat=True).first()
        return label or LEGACY_DEAL_TYPE_LABELS.get(key, key)

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse('file_detail', kwargs={'pk': self.pk})

    @property
    def status_label(self):
        return self.get_status_display()

    @property
    def display_file_number(self):
        """Official number for display; never invent a number for unnumbered drafts."""
        return self.file_number or '—'

    @property
    def file_label(self):
        """Readable label for messages and audit summaries."""
        return self.file_number or 'Unnumbered'

    @property
    def price_comparison(self):
        from transactions.services import price_comparison
        return price_comparison(self.list_price_cents, self.sale_price_cents)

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
    def is_completed(self):
        return self.completed_at is not None

    @property
    def is_payout_locked(self):
        return self.agent_payouts.filter(kind='payout').exists()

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

    def delete(self, *args, **kwargs):
        """Never cascade-delete posted trust or financial history."""
        if self.trust_deposits.exists() or self.trust_balance_payments.exists() \
                or self.trust_payouts.exists() or self.non_trust_receipts.exists() \
                or self.agent_payouts.exists():
            raise ValidationError(
                'This file has posted financial or trust history and cannot be deleted.'
            )
        return super().delete(*args, **kwargs)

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


class CancelledOffer(models.Model):
    """Offer details preserved when a listing goes back on the market."""
    file = models.ForeignKey(TransactionFile, on_delete=models.PROTECT, related_name='cancelled_offers')
    number = models.PositiveIntegerField()
    trade_reference = models.CharField(max_length=30, blank=True)
    cancelled_at = models.DateTimeField(auto_now_add=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=250)
    details = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['file', 'number'], name='unique_cancelled_offer')]

    @property
    def label(self):
        return self.trade_reference or self.file.trade_label(self.number)


class FileNoticeRead(models.Model):
    """Reading a file alert is separate from approving or changing the file."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    notice = models.CharField(max_length=100)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'notice'], name='unique_read_file_notice')]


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
        ('voided', 'Draft voided by agent'),
        ('expired', 'Listing automatically voided on expiry'),
        ('renewed', 'Expired listing reopened'),
        ('void_blocked', 'Void blocked'),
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
        file_number = (file.file_number or '') if file is not None else ''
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


class VisibleMessages(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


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
    # Reading a message is personal. It must never resolve a review or payout issue.
    unread_by = models.ManyToManyField(
        settings.AUTH_USER_MODEL, related_name='unread_file_messages', blank=True,
    )
    is_correction_request = models.BooleanField(default=False)
    is_resolved = models.BooleanField(default=False)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    # Keep office history, while removing withdrawn messages from the conversation and printouts.
    deleted_at = models.DateTimeField(null=True, blank=True)
    objects = VisibleMessages()
    all_messages = models.Manager()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return f'{self.file.file_number} review comment'

    @property
    def reviewer_name(self):
        if self.author is None:
            return 'Brokerage office'
        return self.author.get_full_name() or self.author.username or self.author.email or 'Brokerage office'

    @property
    def author_role_label(self):
        if self.author is None:
            return 'Brokerage office'
        if getattr(self.author, 'role', '') == 'admin':
            return 'Administrator'
        if getattr(self.author, 'role', '') == 'agent':
            return 'Agent'
        return 'Brokerage office'


class FileInternalComment(models.Model):
    """File-specific internal office conversation message.

    Author attribution is snapshotted on save so history stays readable if an
    account is later disabled or removed. Existing legacy ``TransactionFile.comments``
    text is preserved separately as a historical note and never duplicated here.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='internal_comments',
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    author_name = models.CharField(max_length=150, blank=True)
    PRIORITIES = [('general', 'General'), ('attention', 'Needs attention'), ('urgent', 'Urgent')]
    priority = models.CharField(max_length=10, choices=PRIORITIES, default='general')
    body = models.TextField()
    # Keep office history, while removing withdrawn messages from the conversation and printouts.
    deleted_at = models.DateTimeField(null=True, blank=True)
    objects = VisibleMessages()
    all_messages = models.Manager()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def save(self, *args, **kwargs):
        if not (self.author_name or '').strip() and self.author is not None:
            self.author_name = (
                self.author.get_full_name()
                or self.author.username
                or self.author.email
                or 'Office user'
            )[:150]
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.file.display_file_number} internal comment #{self.pk}'

    @property
    def author_label(self):
        if (self.author_name or '').strip():
            return self.author_name.strip()
        if self.author is not None:
            return (
                self.author.get_full_name()
                or self.author.username
                or self.author.email
                or 'Office user'
            )
        return 'Office user'


class TrustDeposit(PostedFinancialRecordMixin, models.Model):
    """One trust entry for a file: a cheque received, or an adjustment.

    An entry may be recorded before it is deposited. It counts towards the
    trust balance once it has a deposit date and a non-zero amount, so an
    undeposited cheque never changes the balance. The amount may be negative:
    a negative entry is an adjustment and shows as a debit.
    """

    offer_number = models.PositiveIntegerField(default=1, editable=False)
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
        ('bank_draft', 'Bank Draft'),
        ('e_transfer', 'E-transfer'),
        ('wire_transfer', 'Wire transfer'),
        ('money_order', 'Money order'),
        ('eft', 'Electronic funds transfer'),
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
    late_proof = models.FileField(
        storage=private_document_storage, upload_to='trust/proofs/', blank=True,
        help_text='Separate supporting proof for a late receipt/deposit, e.g. an email trail.',
    )
    # Historical deadline preservation: the originally calculated deadline and
    # the holiday-calendar context used at the time the event was recorded.
    deadline_date = models.DateField(null=True, blank=True)
    deadline_source_date = models.DateField(null=True, blank=True)
    deadline_holiday_revision = models.CharField(max_length=64, blank=True)
    deadline_calculated_at = models.DateTimeField(null=True, blank=True)
    deadline_corrected_date = models.DateField(null=True, blank=True)
    deadline_correction_reason = models.TextField(blank=True)
    deadline_corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    deadline_corrected_at = models.DateTimeField(null=True, blank=True)
    migrated = models.BooleanField(default=False)
    reverses_payout = models.OneToOneField(
        'TrustPayout', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversed_by_deposit',
    )
    is_void = models.BooleanField(default=False)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    void_reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    immutable_financial_fields = (
        'offer_number',
        'file_id', 'amount_cents', 'date_received', 'date_deposited', 'cheque_date',
        'deposited', 'reference', 'is_opening', 'legacy_imported', 'payer', 'method',
        'migrated', 'reverses_payout_id', 'created_by_id', 'receipt_no', 'notes',
        'deadline_date', 'deadline_source_date', 'deadline_holiday_revision',
    )

    class Meta:
        ordering = ['date_received', 'pk']

    def save(self, *args, **kwargs):
        if self._state.adding and self.date_received and not self.deadline_date:
            from transactions.trust_workflow import deadline_context
            context = deadline_context(self.date_received)
            self.deadline_date = context['deadline']
            self.deadline_source_date = context['source_date']
            self.deadline_holiday_revision = context['holiday_revision']
            self.deadline_calculated_at = context['calculated_at']
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.file.file_number} · trust deposit #{self.pk}'

    @property
    def deadline_is_inferred(self):
        return self.deadline_date is None and self.deadline_corrected_date is None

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
    def can_correct_deposit(self):
        return (self.is_posted and not self.is_void and not self.is_adjustment
                and not self.reverses_payout_id and not self.has_reversal)

    @property
    def status_label(self):
        if self.is_void:
            return 'Voided'
        if not self.is_posted:
            return 'Received' if self.date_received else 'Entered'
        reversal = TrustPayout.objects.filter(reverses_deposit=self).first()
        if reversal:
            return 'Corrected' if reversal.reversal_kind == 'correction' else 'Returned / NSF'
        return 'Cleared' if self.is_cleared else 'Deposited'

    @property
    def needs_broker_review(self):
        return bool(self.cheque_date and self.date_received and self.cheque_date > self.date_received)


class TrustBalancePayment(PostedFinancialRecordMixin, models.Model):
    """An additional amount received (for example from a lawyer) for a file.

    Separate from the initial trust deposit and never calculated automatically:
    an administrator records the actual amount. It counts towards the trust
    balance once it has a deposit date and a non-zero amount. A negative
    amount is an adjustment and shows as a debit.
    """

    offer_number = models.PositiveIntegerField(default=1, editable=False)
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='trust_balance_payments',
    )
    amount_cents = models.BigIntegerField(null=True, blank=True)
    planned_received = models.DateField(null=True, blank=True)
    planned_deposit = models.DateField(null=True, blank=True)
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
    receipt_sent_offeror_on = models.DateField(null=True, blank=True)
    receipt_sent_offeree_on = models.DateField(null=True, blank=True)
    scan = models.FileField(
        storage=private_document_storage, upload_to='trust/scans/', blank=True,
    )
    late_proof = models.FileField(
        storage=private_document_storage, upload_to='trust/proofs/', blank=True,
        help_text='Separate supporting proof for a late receipt/deposit, e.g. an email trail.',
    )
    SOURCE_TYPE_CHOICES = [
        ('', 'Not specified'),
        ('builder', 'Builder'),
        ('lawyer', 'Lawyer'),
        ('other', 'Other'),
    ]
    source_type = models.CharField(
        max_length=15, choices=SOURCE_TYPE_CHOICES, blank=True, default='',
        help_text='Source type (e.g. builder or lawyer); separate from the actual issuer.',
    )
    deadline_date = models.DateField(null=True, blank=True)
    deadline_source_date = models.DateField(null=True, blank=True)
    deadline_holiday_revision = models.CharField(max_length=64, blank=True)
    deadline_calculated_at = models.DateTimeField(null=True, blank=True)
    deadline_corrected_date = models.DateField(null=True, blank=True)
    deadline_correction_reason = models.TextField(blank=True)
    deadline_corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    deadline_corrected_at = models.DateTimeField(null=True, blank=True)
    migrated = models.BooleanField(default=False)
    reverses_payout = models.OneToOneField(
        'TrustPayout', null=True, blank=True, on_delete=models.PROTECT,
        related_name='reversed_by_balance',
    )
    is_void = models.BooleanField(default=False)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    void_reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    immutable_financial_fields = (
        'offer_number',
        'file_id', 'amount_cents', 'received_from', 'date_received', 'date_deposited',
        'cheque_date', 'deposited', 'reference', 'payer', 'method', 'migrated',
        'reverses_payout_id', 'created_by_id', 'receipt_no', 'notes',
        'deadline_date', 'deadline_source_date', 'deadline_holiday_revision',
    )

    class Meta:
        ordering = ['date_received', 'pk']

    def save(self, *args, **kwargs):
        if self._state.adding and self.date_received and not self.deadline_date:
            from transactions.trust_workflow import deadline_context
            context = deadline_context(self.date_received)
            self.deadline_date = context['deadline']
            self.deadline_source_date = context['source_date']
            self.deadline_holiday_revision = context['holiday_revision']
            self.deadline_calculated_at = context['calculated_at']
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.file.file_number} · balance payment #{self.pk}'

    @property
    def deadline_is_inferred(self):
        return self.deadline_date is None and self.deadline_corrected_date is None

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
    def has_reversal(self):
        return TrustPayout.objects.filter(reverses_balance_payment=self).exists()

    @property
    def status_label(self):
        if self.is_void:
            return 'Voided'
        if not self.is_posted:
            return 'Received' if self.date_received else 'Entered'
        if self.has_reversal:
            return 'Returned / NSF'
        return 'Cleared' if self.is_cleared else 'Deposited'


class TrustPayout(PostedFinancialRecordMixin, models.Model):
    """A payment made out of the file's trust money.

    The amount is the actual amount paid and is always entered by an
    administrator; it is never derived from the commission or payout figures on
    the file. A non-zero payment with a paid date reserves the funds immediately.
    The bank ledger uses ledger_date, so issued cheques await clearance.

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
        ('correction_reversal', 'Documented correction reversal'),
    ]
    REVERSAL_KIND_CHOICES = [
        ('nsf', 'NSF / returned cheque'),
        ('correction', 'Documented correction'),
    ]
    METHOD_CHOICES = [
        ('cheque', 'Cheque'),
        ('e_transfer', 'E-transfer'),
        ('direct_transfer', 'Direct transfer'),
        ('wire_transfer', 'Wire transfer'),
        ('money_order', 'Money order'),
        ('eft', 'Electronic funds transfer'),
        ('other', 'Other approved method'),
    ]
    SIDE_CHOICES = [('buyer', 'Buyer side'), ('seller', 'Seller side')]

    offer_number = models.PositiveIntegerField(default=1, editable=False)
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
    refund_of_deposit = models.ForeignKey(
        TrustDeposit, null=True, blank=True, on_delete=models.PROTECT,
        related_name='refund_payouts',
        help_text='Original deposit associated with an authorized refund.',
    )
    refund_of_balance_payment = models.ForeignKey(
        TrustBalancePayment, null=True, blank=True, on_delete=models.PROTECT,
        related_name='refund_payouts',
        help_text='Original balance payment associated with an authorized refund.',
    )
    reversal_kind = models.CharField(
        max_length=20, choices=REVERSAL_KIND_CHOICES, blank=True,
    )
    refund_recipient_type = models.CharField(
        max_length=30, blank=True,
        choices=[
            ('original_depositor', 'Original depositor'),
            ('purchaser', 'Verified purchaser'),
            ('seller_lawyer', "Seller's lawyer"),
        ],
    )
    instruction_date = models.DateField(null=True, blank=True)
    is_void = models.BooleanField(default=False)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    void_reason = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name='Recorded by',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    immutable_financial_fields = (
        'offer_number',
        'file_id', 'payment_type', 'side', 'amount_cents', 'paid_to', 'date_paid',
        'cheque_date', 'reference', 'notes', 'method', 'migrated', 'reverses_deposit_id',
        'reverses_balance_payment_id', 'refund_of_deposit_id',
        'refund_of_balance_payment_id', 'created_by_id',
    )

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
    def is_credit_reversal(self):
        return bool(
            self.reverses_deposit_id
            or self.reverses_balance_payment_id
            or self.payment_type in {'nsf_reversal', 'correction_reversal'}
        )

    @property
    def ledger_date(self):
        """Reserve issued cheques immediately. Reconcile on the bank date."""
        if self.method != 'cheque' or not self.cheque_date or self.migrated or self.is_credit_reversal:
            return self.date_paid
        if self.date_cleared:
            return self.date_cleared
        # An uncleared cheque cancelled by a credit is a zero-net pair on that date.
        from transactions.trust_workflow import payout_reversal_date
        return payout_reversal_date(self)

    @classmethod
    def pending_cheques(cls):
        return cls.objects.filter(
            method='cheque', date_paid__isnull=False, date_cleared__isnull=True,
            amount_cents__gt=0, is_void=False, migrated=False, cheque_date__isnull=False,
            reversed_by_deposit__isnull=True, reversed_by_balance__isnull=True,
            reverses_deposit__isnull=True, reverses_balance_payment__isnull=True,
        ).exclude(payment_type__in=['nsf_reversal', 'correction_reversal'])

    @property
    def status_label(self):
        if self.is_void:
            return 'Voided'
        if not self.is_posted:
            return 'Entered'
        if self.is_credit_reversal:
            return 'Correction reversal' if self.payment_type == 'correction_reversal' else 'Returned / NSF'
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
            'correction_reversal': 'Correction reversal',
        }.get(self.payment_type, 'Payout')


class TrustRefundAllocation(models.Model):
    """Auditable allocation of one refund payout across eligible source credits."""

    payout = models.ForeignKey(
        TrustPayout, on_delete=models.PROTECT, related_name='refund_allocations',
    )
    deposit = models.ForeignKey(
        TrustDeposit, null=True, blank=True, on_delete=models.PROTECT,
        related_name='refund_allocations',
    )
    balance_payment = models.ForeignKey(
        TrustBalancePayment, null=True, blank=True, on_delete=models.PROTECT,
        related_name='refund_allocations',
    )
    amount_cents = models.BigIntegerField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['payout_id', 'pk']

    def __str__(self):
        source = f'deposit #{self.deposit_id}' if self.deposit_id else f'balance #{self.balance_payment_id}'
        return f'Refund payout #{self.payout_id} → {source} ({self.amount_cents} cents)'


class CurrentReceiptManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(removed_at__isnull=True)


class NonTrustReceipt(PostedFinancialRecordMixin, models.Model):
    """Money received outside trust (for example buyer-side commission to chequing).

    This record is deliberately not part of the trust ledger and never changes
    any trust balance or trial balance.
    """

    # Edits post a replacement. The original financial facts and proof stay
    # immutable, but never contribute twice to collections or payout checks.
    objects = CurrentReceiptManager()
    history = models.Manager()
    removed_at = models.DateTimeField(null=True, blank=True)
    received_time = models.TimeField(null=True, blank=True)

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
    cheque_date = models.DateField(null=True, blank=True)
    deposited_on = models.DateField(null=True, blank=True)
    payer = models.CharField(max_length=150, blank=True)
    payment_method = models.CharField(max_length=30, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    scan = models.FileField(
        storage=private_document_storage, upload_to='trust/non-trust-receipts/', blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    immutable_financial_fields = (
        'file_id', 'source', 'amount_cents', 'received_on', 'cheque_date', 'deposited_on',
        'payer', 'payment_method', 'received_time', 'removed_at',
        'reference', 'notes', 'scan', 'created_by_id',
    )
    is_posted = True

    @property
    def collected_on(self):
        return self.deposited_on or max(self.received_on, self.cheque_date or self.received_on)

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


class OutsideBrokerageAgreement(models.Model):
    """Administrator-only record of an agreed reduced outside-brokerage share.

    This records the settlement agreement separately from the original Billing
    entitlement and never rewrites commission calculations or posted payments.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.PROTECT,
        related_name='outside_brokerage_agreements',
    )
    commission_snapshot = models.ForeignKey(
        'CommissionCalculationSnapshot', null=True, blank=True,
        on_delete=models.PROTECT, related_name='+',
    )
    original_entitlement_cents = models.BigIntegerField()
    agreed_amount_cents = models.BigIntegerField()
    agreement_date = models.DateField()
    supporting_document = models.FileField(
        storage=private_document_storage,
        upload_to='trust/outside-agreements/', blank=True,
    )
    reason = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-agreement_date', '-pk']

    def __str__(self):
        return f'{self.file.file_number} · outside brokerage agreement ({self.agreed_amount_cents})'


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
    deal_type = models.CharField(max_length=15, default='resale')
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
    builder_deposit_reference = models.CharField(
        'Builder-held deposit reference / details', max_length=200, blank=True,
    )
    hold_reason = models.CharField(max_length=300, blank=True)
    # Collapsed / conditions-not-satisfied evidence required for refund review.
    collapse_date = models.DateField(null=True, blank=True)
    collapse_reason = models.TextField(blank=True)
    collapse_confirmed = models.BooleanField(default=False)
    collapse_document = models.FileField(
        storage=private_document_storage, upload_to='trust/collapse/', blank=True,
    )
    listing_transfer_deadline = models.DateField(null=True, blank=True)
    listing_transfer_deadline_source_date = models.DateField(null=True, blank=True)
    listing_transfer_deadline_holiday_revision = models.CharField(max_length=64, blank=True)
    listing_transfer_deadline_calculated_at = models.DateTimeField(null=True, blank=True)
    listing_transfer_deadline_corrected_date = models.DateField(null=True, blank=True)
    listing_transfer_deadline_correction_reason = models.TextField(blank=True)
    listing_transfer_deadline_corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    listing_transfer_deadline_corrected_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        previous = None
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values(
                'acceptance_date',
            ).first()
        acceptance_changed = (
            self._state.adding
            or previous is None
            or previous['acceptance_date'] != self.acceptance_date
        )
        deadline_fields = [
            'listing_transfer_deadline',
            'listing_transfer_deadline_source_date',
            'listing_transfer_deadline_holiday_revision',
            'listing_transfer_deadline_calculated_at',
        ]
        if self.acceptance_date and acceptance_changed \
                and not self.listing_transfer_deadline_corrected_date:
            from transactions.trust_workflow import deadline_context
            context = deadline_context(self.acceptance_date)
            self.listing_transfer_deadline = context['deadline']
            self.listing_transfer_deadline_source_date = context['source_date']
            self.listing_transfer_deadline_holiday_revision = context['holiday_revision']
            self.listing_transfer_deadline_calculated_at = context['calculated_at']
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = list(set(update_fields) | set(deadline_fields))
        elif not self.acceptance_date and not self.listing_transfer_deadline_corrected_date:
            self.listing_transfer_deadline = None
            self.listing_transfer_deadline_source_date = None
            self.listing_transfer_deadline_holiday_revision = ''
            self.listing_transfer_deadline_calculated_at = None
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = list(set(update_fields) | set(deadline_fields))
        return super().save(*args, **kwargs)

    def get_deal_type_display(self):
        key = self.deal_type or ''
        if not key:
            return ''
        label = DealType.objects.filter(key=key).values_list('name', flat=True).first()
        return label or LEGACY_DEAL_TYPE_LABELS.get(key, key)

    def __str__(self):
        return f'{self.file.file_number} trust profile'

    @property
    def listing_transfer_deadline_is_inferred(self):
        return (
            self.listing_transfer_deadline is None
            and self.listing_transfer_deadline_corrected_date is None
        )


class BusinessHoliday(models.Model):
    """Maintained Manitoba business-day holiday calendar for deadline flags.

    ``date`` is the actual holiday date. ``observed_date`` is an optional
    separately maintained business closure date where the brokerage confirms
    an observed date differs. Only confirmed dates affect trust deadlines.
    """

    date = models.DateField(unique=True)
    name = models.CharField(max_length=120, blank=True)
    observed_date = models.DateField(null=True, blank=True)
    confirmed = models.BooleanField(default=True)
    source = models.CharField(max_length=180, blank=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f'{self.date} {self.name}'.strip()


class BusinessHolidayCalendarReview(models.Model):
    """Administrator acknowledgement that a calendar year was reviewed."""

    year = models.PositiveIntegerField(unique=True)
    reviewed_at = models.DateTimeField(default=timezone.now)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-year']

    def __str__(self):
        return f'Holiday calendar {self.year} reviewed'


class TrustReceiptCounter(models.Model):
    """Singleton counter for concurrency-safe unique trust receipt numbers."""

    last_number = models.BigIntegerField(default=0)

    def __str__(self):
        return f'Trust receipt counter {self.last_number}'


class TrustMigrationReview(models.Model):
    """Administrator review of historical cut-over trust balances.

    The portal balance is always calculated from the authoritative trust trial
    balance as of the cut-over date; the QuickBooks balance is entered by the
    administrator and may be blank on an unapproved/incomplete review.
    """

    cutover_date = models.DateField()
    portal_trust_balance_cents = models.BigIntegerField(default=0)
    quickbooks_trust_balance_cents = models.BigIntegerField(null=True, blank=True)
    unresolved_issues = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    ledger_fingerprint = models.CharField(max_length=64, blank=True)
    ledger_fingerprint_version = models.PositiveSmallIntegerField(default=1)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-cutover_date', '-pk']

    @property
    def difference_cents(self):
        if self.quickbooks_trust_balance_cents is None:
            return None
        return self.portal_trust_balance_cents - self.quickbooks_trust_balance_cents

    def current_portal_balance_cents(self):
        from transactions.trust_workflow import actual_portal_trust_balance_cents
        return actual_portal_trust_balance_cents(self.cutover_date)

    def current_ledger_fingerprint(self):
        from transactions.trust_workflow import ledger_fingerprint
        return ledger_fingerprint(self.cutover_date)

    def current_fingerprint_version(self):
        from transactions.trust_workflow import LEDGER_FINGERPRINT_VERSION
        return LEDGER_FINGERPRINT_VERSION

    def current_difference_cents(self):
        if self.quickbooks_trust_balance_cents is None:
            return None
        return (
            self.current_portal_balance_cents()
            - self.quickbooks_trust_balance_cents
        )

    def approval_is_current(self):
        if not self.approved:
            return False
        if not self.ledger_fingerprint:
            return False
        if self.ledger_fingerprint_version != self.current_fingerprint_version():
            return False
        return (
            self.current_ledger_fingerprint() == self.ledger_fingerprint
            and self.current_portal_balance_cents() == self.portal_trust_balance_cents
        )

    @property
    def approved_status(self):
        if self.approved:
            if not self.ledger_fingerprint:
                return 'Review Required — ledger snapshot missing'
            if self.ledger_fingerprint_version != self.current_fingerprint_version():
                return 'Review Required — ledger snapshot version outdated'
            if self.approval_is_current():
                return 'Approved'
            return 'Review Required — financial ledger changed since approval'
        if self.quickbooks_trust_balance_cents is None:
            return 'Not approved — QuickBooks balance required'
        if self.unresolved_issues.strip():
            return 'Not approved — unresolved issues'
        if self.difference_cents != 0:
            return 'Not approved — balances differ'
        return 'Pending approval'


class TrustPeriodLock(models.Model):
    """Month-end trust period lock; unlocking requires an authorized reason.

    Rows are kept as lock/unlock history: relocking a previously unlocked month
    creates a new row while preserving the earlier unlock reason and dates.
    """

    month_end = models.DateField()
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
    """Monthly QuickBooks trust reconciliation with automatic portal snapshot.

    ``trial_balance_cents`` stores the authoritative portal trial balance
    calculated as of ``month_end`` when the record was last reviewed. The
    current portal balance is recalculated whenever displayed or validated, so
    a later financial change marks the reconciliation as requiring review
    without rewriting the stored historical snapshot.
    """

    month_end = models.DateField(unique=True)
    trust_account_balance_cents = models.BigIntegerField(null=True, blank=True)
    trial_balance_cents = models.BigIntegerField(null=True, blank=True)
    uploaded_file = models.FileField(
        storage=private_document_storage, upload_to='trust/reconciliations/', blank=True,
    )
    notes = models.TextField(blank=True)
    ledger_fingerprint = models.CharField(max_length=64, blank=True)
    ledger_fingerprint_version = models.PositiveSmallIntegerField(default=1)
    requires_review = models.BooleanField(default=False)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-month_end']

    def save(self, *args, **kwargs):
        from calendar import monthrange
        check_dates = set()
        if self.month_end:
            check_dates.add(date(
                self.month_end.year, self.month_end.month,
                monthrange(self.month_end.year, self.month_end.month)[1],
            ))
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).only('month_end').first()
            if previous is not None:
                check_dates.add(date(
                    previous.month_end.year, previous.month_end.month,
                    monthrange(previous.month_end.year, previous.month_end.month)[1],
                ))
        for month_end in check_dates:
            if TrustPeriodLock.objects.filter(
                month_end=month_end, unlocked_at__isnull=True,
            ).exists():
                raise ValidationError(
                    'This accounting month is locked. Unlock it with a reason '
                    'before changing its reconciliation.'
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            'Reconciliation records and history are preserved. Save a renewed '
            'reconciliation after unlocking the month instead of deleting.'
        )

    @property
    def difference_cents(self):
        if self.trust_account_balance_cents is None or self.trial_balance_cents is None:
            return None
        return self.trial_balance_cents - self.trust_account_balance_cents

    def difference_for_portal(self, actual_portal_cents):
        if self.trust_account_balance_cents is None:
            return None
        return actual_portal_cents - self.trust_account_balance_cents

    def current_ledger_fingerprint(self):
        from transactions.trust_workflow import ledger_fingerprint
        return ledger_fingerprint(self.month_end)

    def status_for(self, actual_portal_cents, current_fingerprint=None):
        if self.trust_account_balance_cents is None:
            return 'Incomplete'
        if self.requires_review:
            return 'Review Required'
        # Legacy records without authorized reviewer/revision metadata were
        # never verified under the ledger-revision workflow and require review.
        if not self.ledger_fingerprint or not self.reviewed_by_id or not self.reviewed_at:
            return 'Review Required'
        from transactions.trust_workflow import LEDGER_FINGERPRINT_VERSION
        if self.ledger_fingerprint_version != LEDGER_FINGERPRINT_VERSION:
            return 'Review Required'
        if getattr(self.reviewed_by, 'role', None) != 'admin':
            return 'Review Required'
        if current_fingerprint is None:
            current_fingerprint = self.current_ledger_fingerprint()
        if self.ledger_fingerprint != current_fingerprint:
            return 'Review Required'
        if self.trial_balance_cents != actual_portal_cents:
            return 'Review Required'
        if actual_portal_cents != self.trust_account_balance_cents:
            return 'Discrepancy'
        if not self.uploaded_file:
            return 'Supporting Document Required'
        return 'Reconciled'

    def status_label_for(self, actual_portal_cents, current_fingerprint=None):
        status = self.status_for(actual_portal_cents, current_fingerprint)
        return {
            'Reconciled': 'Reconciled',
            'Discrepancy': 'Discrepancy — not reconciled',
            'Incomplete': 'Incomplete',
            'Supporting Document Required': 'Supporting Document Required',
            'Review Required': 'Review Required',
        }.get(status, status)


class QuickBooksReconciliationHistory(models.Model):
    """Preserved previous reconciliation record/document when replaced."""

    month_end = models.DateField()
    trust_account_balance_cents = models.BigIntegerField(null=True, blank=True)
    trial_balance_cents = models.BigIntegerField(null=True, blank=True)
    uploaded_file = models.FileField(
        storage=private_document_storage, upload_to='trust/reconciliations/history/',
        blank=True,
    )
    notes = models.TextField(blank=True)
    ledger_fingerprint = models.CharField(max_length=64, blank=True)
    ledger_fingerprint_version = models.PositiveSmallIntegerField(default=1)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    replaced_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    original_record_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    @property
    def difference_cents(self):
        if self.trust_account_balance_cents is None or self.trial_balance_cents is None:
            return None
        return self.trial_balance_cents - self.trust_account_balance_cents


class FileAgentAssignment(models.Model):
    """Many-to-many side assignment for agents on one transaction file.

    Existing ``agent``/``buyer_agent``/``seller_agent`` columns remain for
    compatibility and primary-agent calculations; these rows are the source of
    truth for access, co-assignment, team labels and allocation.
    """

    SIDE_CHOICES = [('buyer', 'Buyer side'), ('seller', 'Seller side')]
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='agent_assignments',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='file_assignments',
    )
    side = models.CharField(max_length=10, choices=SIDE_CHOICES)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['side', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent', 'side'], name='unique_file_agent_assignment_side',
            ),
        ]

    def __str__(self):
        return f'{self.file.file_number} · {self.agent.full_name} · {self.side}'


class FileCondition(models.Model):
    """Optional editable condition rows, supporting multiple/same-type items."""

    TYPE_CHOICES = [
        ('lawyer', "Lawyer's approval"),
        ('mortgage', 'Mortgage approval'),
        ('inspection', 'Home inspection'),
        ('other', 'Other'),
    ]
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='conditions',
    )
    condition_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    custom_label = models.CharField(
        max_length=200, blank=True, help_text='Required when condition type is Other.',
    )
    deadline = models.DateField()
    extended_to = models.DateField(null=True, blank=True)

    @property
    def effective_deadline(self):
        return self.extended_to or self.deadline

    @property
    def overdue(self):
        return not self.actual_removal_date and self.effective_deadline < timezone.localdate()

    @property
    def removed_late(self):
        return self.actual_removal_date and self.actual_removal_date > self.effective_deadline

    notes = models.CharField(max_length=300, blank=True)
    actual_removal_date = models.DateField(
        null=True, blank=True,
        help_text='Actual date the condition was satisfied/removed. A deadline alone is not removal.',
    )
    actual_removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    actual_removed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['deadline', 'pk']

    def __str__(self):
        return f'{self.display_name} — {self.file.file_number}'

    @property
    def is_removed_actual(self):
        return bool(self.actual_removal_date)

    @property
    def display_name(self):
        if self.condition_type == 'other' and (self.custom_label or '').strip():
            return self.custom_label.strip()
        return self.get_condition_type_display()


class FileAgentAllocation(models.Model):
    """Explicit proposed commission allocation for co-assigned agents.

    Saved allocation data is reviewable and does not by itself duplicate or
    rewrite live commission/payout history. The broker must confirm whether
    percentage or fixed allocations control final posting; until then this is
    shown as a proposed allocation/preview with total validation.
    """

    TYPE_CHOICES = [('percentage', 'Percentage of side commission'), ('fixed', 'Fixed amount')]
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='agent_allocations',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='file_allocations',
    )
    side = models.CharField(max_length=10, choices=FileAgentAssignment.SIDE_CHOICES)
    allocation_type = models.CharField(max_length=15, choices=TYPE_CHOICES, default='percentage')
    percentage = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    fixed_amount_cents = models.BigIntegerField(null=True, blank=True)
    notes = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['side', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent', 'side'], name='unique_file_agent_allocation_side',
            ),
        ]

    def __str__(self):
        return f'{self.file.file_number} · {self.agent.full_name} · {self.side} allocation'


class SplitWaiver(models.Model):
    """Office-only reason-required waiver reducing a represented side charge to zero.

    Does not alter the agent's plan or other files. If a cap/commission charge
    has already posted, the waiver is refused and a reviewed adjustment is
    required instead of rewriting history.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='split_waivers',
    )
    side = models.CharField(max_length=10, choices=FileAgentAssignment.SIDE_CHOICES)
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='split_waivers',
    )
    reason = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'side', 'agent'], name='unique_split_waiver_file_side_agent',
            ),
        ]

    def __str__(self):
        return f'{self.file.file_number} · {self.side} · {self.agent.full_name} waiver'


class CommissionCalculationSnapshot(models.Model):
    """Append-only version of an approved billing calculation pushed into trust.

    Recalculations add a new version; previous versions are never rewritten.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.PROTECT,
        related_name='commission_snapshots',
    )
    version = models.PositiveIntegerField(default=1)
    file_number = models.CharField(max_length=20)
    gross_commission_cents = models.BigIntegerField(default=0)
    gst_cents = models.BigIntegerField(default=0)
    total_commission_cents = models.BigIntegerField(default=0)
    outside_brokerage_cents = models.BigIntegerField(default=0)
    brokerage_entitlement_cents = models.BigIntegerField(default=0)
    agent_allocations = models.JSONField(default=list, blank=True)
    calculated_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['file_id', 'version', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'version'],
                name='unique_commission_snapshot_version_per_file',
            ),
        ]

    def __str__(self):
        return f'{self.file_number} commission snapshot v{self.version}'


class PayoutBrokerApproval(models.Model):
    """Broker review sign-off tied to the exact current payout figures.

    A changed commission, deduction, allocation or other payout figure changes
    the fingerprint and makes this approval stale; a fresh Broker approval is
    required before the payment action is available.
    """

    file = models.OneToOneField(
        TransactionFile, on_delete=models.CASCADE, related_name='payout_approval',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)
    approved_rows = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.file.file_number} · Broker payout review'


class PayloadItem(models.Model):
    """One queued file. Completion comes from its actual AgentPayout records."""

    file = models.OneToOneField(TransactionFile, on_delete=models.PROTECT, related_name='payload_item')
    fingerprint = models.CharField(max_length=64)
    rows = models.JSONField()
    queued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    queued_at = models.DateTimeField(default=timezone.now)


class AgentPayout(PostedFinancialRecordMixin, models.Model):
    """Immutable office-confirmed agent payout / adjustment record.

    This records money sent to an agent from the brokerage's operating account,
    never a trust disbursement or automatic bank transfer. Repeated push
    requests are idempotent via ``idempotency_key``; corrections are separate
    adjustment rows rather than edits/deletes.
    """

    KIND_CHOICES = [('payout', 'Payout'), ('adjustment', 'Correction / adjustment')]
    METHOD_CHOICES = [
        ('cheque', 'Cheque'),
        ('e_transfer', 'E-transfer'),
        ('direct_deposit', 'Direct deposit'),
        ('payload', 'Payload'),
        ('other', 'Other'),
    ]
    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='agent_payouts',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='payout_records',
    )
    kind = models.CharField(max_length=15, choices=KIND_CHOICES, default='payout')
    side = models.CharField(max_length=10, choices=FileAgentAssignment.SIDE_CHOICES, blank=True)
    gross_commission_cents = models.BigIntegerField(default=0)
    gst_cents = models.BigIntegerField(default=0)
    total_commission_cents = models.BigIntegerField(default=0)
    office_split_cents = models.BigIntegerField(default=0)
    other_deductions_cents = models.BigIntegerField(default=0)
    net_payout_cents = models.BigIntegerField(default=0)
    payout_date = models.DateField()
    payment_method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='e_transfer')
    reference = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True)
    adjusts = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.PROTECT,
        related_name='adjustments',
    )
    idempotency_key = models.CharField(max_length=180, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    immutable_financial_fields = (
        'file_id', 'agent_id', 'kind', 'side', 'gross_commission_cents', 'gst_cents',
        'total_commission_cents', 'office_split_cents', 'other_deductions_cents',
        'net_payout_cents', 'payout_date', 'payment_method', 'reference', 'notes',
        'adjusts_id', 'idempotency_key', 'created_by_id',
    )
    is_posted = True

    class Meta:
        ordering = ['-payout_date', '-pk']

    def __str__(self):
        return f'{self.file.file_number} · {self.agent.full_name} · {self.get_kind_display()}'


class AgentPayoutNotification(models.Model):
    """Persistent per-agent payment notification with read/dismiss state.

    Also stores the earlier commission-received notification so both stages
    share the same drawer, read/dismiss persistence and file link handling.
    """

    NOTIFICATION_TYPE_CHOICES = [
        ('payout_recorded', 'Commission payment recorded'),
        ('commission_received', 'Commission received'),
    ]

    agent = models.ForeignKey(
        'agents.AgentProfile', on_delete=models.PROTECT,
        related_name='payout_notifications',
    )
    payout = models.OneToOneField(
        AgentPayout, null=True, blank=True, on_delete=models.CASCADE,
        related_name='agent_notification',
    )
    file = models.ForeignKey(
        TransactionFile, null=True, blank=True, on_delete=models.CASCADE,
        related_name='commission_notifications',
    )
    notification_type = models.CharField(
        max_length=30, choices=NOTIFICATION_TYPE_CHOICES,
        default='payout_recorded',
    )
    payout_reference = models.CharField(max_length=120, unique=True)
    amount_cents = models.BigIntegerField(default=0)
    address = models.CharField(max_length=255, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    @property
    def file_id_for_link(self):
        if self.file_id:
            return self.file_id
        return self.payout.file_id if self.payout_id else None

    def __str__(self):
        return f'{self.agent.full_name} · {self.get_notification_type_display()} #{self.pk}'


@receiver(pre_delete, sender=TrustDeposit)
@receiver(pre_delete, sender=TrustBalancePayment)
@receiver(pre_delete, sender=TrustPayout)
def _protect_posted_trust_rows_from_cascade(sender, instance, **kwargs):
    if instance.is_posted:
        raise ValidationError(
            'Posted trust records cannot be deleted or cascade-deleted.'
        )


@receiver(pre_delete, sender=NonTrustReceipt)
@receiver(pre_delete, sender=AgentPayout)
def _protect_posted_financial_rows_from_cascade(sender, instance, **kwargs):
    raise ValidationError(
        'Posted financial records cannot be deleted or cascade-deleted.'
    )
