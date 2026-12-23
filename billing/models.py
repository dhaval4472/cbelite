from django.conf import settings
from django.db import models

from agents.models import AgentProfile
from contacts.models import Contact
from transactions.models import TransactionFile


class BillingSide(models.Model):
    """Draft commission entry for one side of one file."""

    SIDE_CHOICES = [('buyer', 'Buyer Side'), ('seller', 'Seller Side')]
    MODE_CHOICES = [('%', 'Percentage (%)'), ('$', 'Fixed amount ($)')]

    file = models.ForeignKey(TransactionFile, on_delete=models.CASCADE, related_name='billing_sides')
    side = models.CharField(max_length=10, choices=SIDE_CHOICES)
    agent = models.ForeignKey(
        AgentProfile, null=True, blank=True, on_delete=models.PROTECT,
        related_name='billing_representations',
        verbose_name='Represented Agent',
    )
    brokerage_contact = models.ForeignKey(
        Contact, null=True, blank=True, on_delete=models.PROTECT,
        related_name='billing_references',
        verbose_name='Opposite Brokerage (from file contacts)',
    )
    brokerage_contact_manual = models.BooleanField(default=False)
    office_split_rate = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    commission_mode = models.CharField(max_length=1, choices=MODE_CHOICES, default='$')
    entered_value = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    percentage_base_cents = models.BigIntegerField(null=True, blank=True)

    # Server-calculated, stored in exact cents. Null means not calculable yet.
    commission_amount_cents = models.BigIntegerField(null=True, blank=True)
    gst_cents = models.BigIntegerField(null=True, blank=True)
    total_cents = models.BigIntegerField(null=True, blank=True)
    calculation_state = models.CharField(
        max_length=20,
        choices=[('empty', 'Empty'), ('incomplete', 'Incomplete'), ('draft', 'Draft calculated')],
        default='empty',
    )
    incomplete_reason = models.CharField(max_length=200, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['file', 'side'], name='unique_billing_side_per_file'),
        ]
        ordering = ['side']

    def __str__(self):
        return f'{self.file.file_number} — {self.get_side_display()}'


class FileMonthlyDueDeduction(models.Model):
    """Admin-entered monthly due deduction against one agent's final pay.

    One row per file and agent, so an administrator edits a single deduction
    instead of stacking them. The comment is shown to the agent on the file's
    Billing tab, explaining why the amount was withheld.
    """

    file = models.ForeignKey(
        TransactionFile, on_delete=models.CASCADE, related_name='monthly_due_deductions',
    )
    agent = models.ForeignKey(
        AgentProfile, on_delete=models.PROTECT, related_name='monthly_due_deductions',
    )
    amount_cents = models.BigIntegerField()
    comment = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']
        constraints = [
            models.UniqueConstraint(
                fields=['file', 'agent'], name='unique_file_agent_monthly_due_deduction',
            ),
            models.CheckConstraint(
                condition=models.Q(amount_cents__gt=0),
                name='file_monthly_due_deduction_amount_positive',
            ),
        ]

    def __str__(self):
        return f'{self.agent.full_name} · {self.file.file_number} · deduction'
