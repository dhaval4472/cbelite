from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.money import from_cents, to_cents
from crm.models import CrmActivity, CrmContact, Lead, ROLE_TAG_CHOICES
from transactions.services import files_for_user

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class CrmContactForm(forms.ModelForm):
    role_tags = forms.MultipleChoiceField(
        choices=ROLE_TAG_CHOICES, required=False,
        widget=forms.CheckboxSelectMultiple,
        label='Role tags',
    )

    class Meta:
        model = CrmContact
        fields = [
            'name', 'email', 'phone', 'address', 'birthday', 'classification',
            'database_level', 'last_contacted_at', 'next_follow_up_date', 'notes',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'phone': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'address': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'birthday': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'classification': forms.Select(attrs={'class': SELECT}),
            'database_level': forms.Select(attrs={'class': SELECT}),
            'last_contacted_at': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'next_follow_up_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 5}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial.setdefault('role_tags', self.instance.role_tags or [])

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('classification') == 'database' and not cleaned.get('database_level'):
            self.add_error('database_level', 'Choose a level for a Database contact.')
        if cleaned.get('classification') != 'database':
            cleaned['database_level'] = ''
        return cleaned

    def save(self, commit=True):
        contact = super().save(commit=False)
        contact.role_tags = list(self.cleaned_data.get('role_tags') or [])
        if self.instance.pk is None:
            contact.agent = self.agent
            contact.created_by = getattr(self, 'actor', None)
        if commit:
            contact.save()
            self.save_m2m()
        return contact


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
            'crm_contact', 'file', 'next_action', 'next_action_date', 'notes',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'company': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'phone': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'source': forms.Select(attrs={'class': SELECT}),
            'status': forms.Select(attrs={'class': SELECT}),
            'crm_contact': forms.Select(attrs={'class': SELECT}),
            'file': forms.Select(attrs={'class': SELECT}),
            'next_action': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'next_action_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if agent is None:
            self.fields['crm_contact'].queryset = CrmContact.objects.none()
            self.fields['file'].queryset = Lead._meta.get_field('file').related_model.objects.none()
            return
        files = files_for_user(agent.user).filter(review_status='approved')
        self.fields['file'].queryset = files
        self.fields['crm_contact'].queryset = CrmContact.objects.filter(
            agent=agent,
        ).order_by('name', 'pk')
        if self.instance.pk and self.instance.value_cents is not None:
            self.initial.setdefault('value', from_cents(self.instance.value_cents))

    def clean_crm_contact(self):
        contact = self.cleaned_data.get('crm_contact')
        if contact is None:
            return contact
        if self.agent is None or contact.agent_id != self.agent.pk:
            raise ValidationError('That CRM contact is not available.')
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
            'crm_contact', 'file', 'notes',
        ]
        widgets = {
            'lead': forms.Select(attrs={'class': SELECT}),
            'kind': forms.Select(attrs={'class': SELECT}),
            'subject': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'due_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'completed_on': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'crm_contact': forms.Select(attrs={'class': SELECT}),
            'file': forms.Select(attrs={'class': SELECT}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if agent is None:
            self.fields['lead'].queryset = Lead.objects.none()
            self.fields['crm_contact'].queryset = CrmContact.objects.none()
            self.fields['file'].queryset = CrmActivity._meta.get_field('file').related_model.objects.none()
            return
        leads = Lead.objects.filter(agent=agent)
        files = files_for_user(agent.user).filter(review_status='approved')
        self.fields['lead'].queryset = leads
        self.fields['file'].queryset = files
        self.fields['crm_contact'].queryset = CrmContact.objects.filter(
            agent=agent,
        ).order_by('name', 'pk')
        if self.instance.pk:
            self.initial.setdefault('lead', self.instance.lead_id)
            self.initial.setdefault('crm_contact', self.instance.crm_contact_id)
            self.initial.setdefault('file', self.instance.file_id)

    def clean_lead(self):
        lead = self.cleaned_data.get('lead')
        if lead is not None and (self.agent is None or lead.agent_id != self.agent.pk):
            raise ValidationError('That lead is not available.')
        return lead

    def clean_crm_contact(self):
        contact = self.cleaned_data.get('crm_contact')
        if contact is not None and self.agent is not None:
            if contact.agent_id != self.agent.pk:
                raise ValidationError('That CRM contact is not available.')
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
