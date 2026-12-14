"""Private CRM models.

A lead belongs to exactly one agent. The same record is never exposed through an
administrator page: admins receive aggregate counts only. Auditing deliberately
stores no lead name, contact details, notes or activity subject.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

from core.money import format_cad_cents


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
        help_text='A contact already attached to one of this agent\'s files.',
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
