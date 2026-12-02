from django.core.exceptions import ValidationError
from django.db import models

from agents.models import AgentProfile


class TransactionFile(models.Model):
    STATUS_CHOICES = [
        ('active', 'Finalized'),
        ('pending', 'Pending'),
        ('sold', 'Sold'),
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
    type = models.CharField(max_length=15, choices=TYPE_CHOICES, default='residential')
    mls_no = models.CharField('MLS No.', max_length=60, blank=True)
    address = models.CharField(max_length=200)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    representation = models.CharField(max_length=10, choices=REPRESENTATION_CHOICES, default='buyer')

    # Buyer-side dates
    offer_date = models.DateField(null=True, blank=True)
    condition_removal_date = models.DateField(null=True, blank=True)
    possession_date = models.DateField(null=True, blank=True)
    # Seller / Dual dates and cheque record (kept separate from commission earnings)
    list_date = models.DateField(null=True, blank=True)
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
            'sold': 'badge-sold', 'void': 'badge-void',
        }.get(self.status, 'badge-neutral')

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
