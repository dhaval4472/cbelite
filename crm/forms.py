from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from contacts.models import Contact
from core.money import from_cents, to_cents
from crm.models import CrmActivity, Lead
from transactions.services import files_for_user

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class LeadForm(forms.ModelForm):
    value = forms.DecimalField(
        label='Estimated value', max_digits=14, decimal_places=2,
        required=False, min_value=Decimal('0'),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'inputmode': 'decimal', 'autocomplete': 'off',
            'placeholder': '0.00',
        }),
    )

    class Meta:
        model = Lead
        fields = [
            'name', 'company', 'email', 'phone', 'source', 'status',
            'contact', 'file', 'next_action', 'next_action_date', 'notes',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'company': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'phone': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'source': forms.Select(attrs={'class': SELECT}),
            'status': forms.Select(attrs={'class': SELECT}),
            'contact': forms.Select(attrs={'class': SELECT}),
            'file': forms.Select(attrs={'class': SELECT}),
            'next_action': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'next_action_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if agent is None:
            self.fields['contact'].queryset = Contact.objects.none()
            self.fields['file'].queryset = Lead._meta.get_field('file').related_model.objects.none()
            return
        files = files_for_user(agent.user).filter(review_status='approved')
        self.fields['file'].queryset = files
        contact_filter = (
            Q(file_links__file__in=files) | Q(imported_by=agent.user)
        )
        if self.instance.pk and self.instance.contact_id:
            contact_filter |= Q(pk=self.instance.contact_id)
        self.fields['contact'].queryset = Contact.objects.filter(
            contact_filter,
        ).distinct()
        if self.instance.pk and self.instance.value_cents is not None:
            self.initial.setdefault('value', from_cents(self.instance.value_cents))

    def clean_contact(self):
        contact = self.cleaned_data.get('contact')
        if contact is None:
            return contact
        if self.agent is None or not self.fields['contact'].queryset.filter(pk=contact.pk).exists():
            raise ValidationError('That contact is not available on your files.')
        return contact

    def clean_file(self):
        transaction_file = self.cleaned_data.get('file')
        if transaction_file is None:
            return transaction_file
        if self.agent is None or not files_for_user(self.agent.user).filter(
            pk=transaction_file.pk,
        ).exists():
            raise ValidationError('That file is not assigned to you.')
        return transaction_file

    def save(self, commit=True):
        lead = super().save(commit=False)
        value = self.cleaned_data.get('value')
        lead.value_cents = to_cents(value) if value is not None else None
        if self.instance.pk is None:
            lead.agent = self.agent
            lead.created_by = getattr(self, 'actor', None)
            lead.status_changed_at = timezone.now()
        elif 'status' in self.changed_data:
            lead.status_changed_at = timezone.now()
        if commit:
            lead.save()
            self.save_m2m()
        return lead


class CrmActivityForm(forms.ModelForm):
    class Meta:
        model = CrmActivity
        fields = [
            'lead', 'kind', 'subject', 'due_date', 'completed_on',
            'contact', 'file', 'notes',
        ]
        widgets = {
            'lead': forms.Select(attrs={'class': SELECT}),
            'kind': forms.Select(attrs={'class': SELECT}),
            'subject': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'due_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'completed_on': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'contact': forms.Select(attrs={'class': SELECT}),
            'file': forms.Select(attrs={'class': SELECT}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if agent is None:
            self.fields['lead'].queryset = Lead.objects.none()
            self.fields['contact'].queryset = Contact.objects.none()
            self.fields['file'].queryset = CrmActivity._meta.get_field('file').related_model.objects.none()
            return
        leads = Lead.objects.filter(agent=agent)
        files = files_for_user(agent.user).filter(review_status='approved')
        self.fields['lead'].queryset = leads
        self.fields['file'].queryset = files
        contact_filter = (
            Q(file_links__file__in=files) | Q(imported_by=agent.user)
        )
        contact_ids = set(leads.exclude(contact_id=None).values_list('contact_id', flat=True))
        if contact_ids:
            contact_filter |= Q(pk__in=contact_ids)
        if self.instance.pk and self.instance.contact_id:
            contact_filter |= Q(pk=self.instance.contact_id)
        self.fields['contact'].queryset = Contact.objects.filter(
            contact_filter,
        ).distinct()
        if self.instance.pk:
            self.initial.setdefault('lead', self.instance.lead_id)
            self.initial.setdefault('contact', self.instance.contact_id)
            self.initial.setdefault('file', self.instance.file_id)

    def clean_lead(self):
        lead = self.cleaned_data.get('lead')
        if lead is not None and (self.agent is None or lead.agent_id != self.agent.pk):
            raise ValidationError('That lead is not available.')
        return lead

    def clean_contact(self):
        contact = self.cleaned_data.get('contact')
        if contact is not None and self.agent is not None:
            if not self.fields['contact'].queryset.filter(pk=contact.pk).exists():
                raise ValidationError('That contact is not available.')
        return contact

    def clean_file(self):
        transaction_file = self.cleaned_data.get('file')
        if transaction_file is not None and self.agent is not None:
            if not files_for_user(self.agent.user).filter(pk=transaction_file.pk).exists():
                raise ValidationError('That file is not assigned to you.')
        return transaction_file

    def save(self, commit=True):
        activity = super().save(commit=False)
        if self.instance.pk is None:
            activity.agent = self.agent
            activity.created_by = getattr(self, 'actor', None)
        if commit:
            activity.save()
            self.save_m2m()
        return activity
