from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from core.money import from_cents, to_cents
from crm.models import (
    CONTACT_CLASSIFICATION_CHOICES, CrmActivity,
    CrmContact, Lead, OpenHouseEvent, ROLE_TAG_CHOICES,
)
from transactions.services import files_for_user

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class ContactNoteForm(forms.Form):
    body = forms.CharField(max_length=4000, label='Private note', widget=forms.Textarea(
        attrs={'rows': 2, 'class': 'internal-composer w-full', 'placeholder': 'Add a private note…'},
    ))


class CrmContactForm(forms.ModelForm):
    bought_through_agent = forms.TypedChoiceField(
        label='Did they buy this home through you?', required=False,
        choices=[('True', 'Yes'), ('False', 'No')], coerce=lambda v: v == 'True',
        empty_value=None, widget=forms.RadioSelect,
    )
    role_tags = forms.MultipleChoiceField(
        choices=ROLE_TAG_CHOICES, required=False,
        widget=forms.CheckboxSelectMultiple,
        label='Role tags',
    )

    class Meta:
        model = CrmContact
        fields = [
            'name', 'email', 'phone', 'address', 'birthday',
            'bought_through_agent', 'house_anniversary', 'marriage_anniversary', 'classification',
            'database_level', 'source', 'referred_by', 'last_contacted_at',
            'next_follow_up_date', 'notes',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'phone': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'birthday': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'house_anniversary': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'marriage_anniversary': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'classification': forms.Select(attrs={'class': SELECT}),
            'database_level': forms.Select(attrs={'class': SELECT}),
            'source': forms.Select(attrs={'class': SELECT}),
            'referred_by': forms.Select(attrs={'class': SELECT}),
            'last_contacted_at': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'next_follow_up_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 5}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            # Ordinary Add Contact starts as Contact with no A-D label.
            self.initial['classification'] = 'database'
            self.initial['database_level'] = ''
            self.fields['classification'].initial = 'database'
            self.fields['database_level'].initial = ''
        if self.instance.pk:
            self.initial.setdefault('role_tags', self.instance.role_tags or [])
        if agent is None:
            self.fields['referred_by'].queryset = CrmContact.objects.none()
        else:
            qs = CrmContact.objects.filter(agent=agent)
            active_filter = Q(archived_at__isnull=True, voided_at__isnull=True)
            if self.instance.pk and self.instance.referred_by_id:
                # Retain an existing referral link if the referrer was later
                # voided/deleted instead of silently clearing it on save.
                qs = qs.filter(Q(pk=self.instance.referred_by_id) | active_filter)
            else:
                qs = qs.filter(active_filter)
            qs = qs.order_by('name', 'pk')
            self.fields['referred_by'].queryset = qs
            self.fields['referred_by'].label_from_instance = (
                lambda c: f'{c.name}'
                + (f' — {c.phone}' if c.phone else '')
                + (' (voided)' if c.voided_at else '')
                + (' (deleted)' if c.archived_at else '')
            )
        self.fields['database_level'].label = 'A–D label (optional)'
        self.fields['database_level'].choices = [
            ('', 'No A–D label'),
            ('A', 'Label A'),
            ('B', 'Label B'),
            ('C', 'Label C'),
            ('D', 'Label D'),
        ]
        self.fields['database_level'].help_text = (
            'Optional A–D label, chosen by you. Leave blank if unlabelled; independent '
            'of CRM Status, reminders and linked files.'
        )
        self.fields['house_anniversary'].help_text = (
            'Optional manual date. A file possession date never overwrites this field.'
        )
        self.fields['marriage_anniversary'].help_text = 'Optional.'
        self.fields['next_follow_up_date'].label = 'Next follow-up date (manual)'
        self.fields['next_follow_up_date'].help_text = (
            'Optional manual date, preserved separately from scheduled activities. '
            'Next follow-up displays the earliest of this date, open scheduled '
            'follow-ups and an active Lead recurring reminder.'
        )
        self.fields['classification'].label = 'CRM Status'
        self.fields['classification'].help_text = (
            'Contact: in your database. Lead: initial interest or active follow-up. '
            'Customer: actively buying, selling or moving toward a transaction. '
            'Closed: reached the intended closed state. Cancelled: the opportunity '
            'did not proceed. Void is separate and managed from the contact profile.'
        )
        self.fields['referred_by'].help_text = 'Optional. Choose another contact in your own CRM.'
        self.fields['source'].required = False

    def clean_classification(self):
        value = self.cleaned_data.get('classification')
        # Accept the old value defensively without exposing it as a status.
        return 'lead' if value == 'prospect' else value

    def clean_referred_by(self):
        referrer = self.cleaned_data.get('referred_by')
        if referrer is None:
            return referrer
        if self.agent is None or referrer.agent_id != self.agent.pk:
            raise ValidationError('Choose a contact from your own CRM.')
        if self.instance.pk and referrer.pk == self.instance.pk:
            raise ValidationError('A contact cannot be their own referrer.')
        return referrer

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk and cleaned.get('referred_by') and \
                cleaned['referred_by'].pk == self.instance.pk:
            self.add_error('referred_by', 'A contact cannot be their own referrer.')
        last = cleaned.get('last_contacted_at')
        follow = cleaned.get('next_follow_up_date')
        if last and follow and follow < last:
            self.add_error('next_follow_up_date', 'Choose a date on or after the last contact.')
        # A–D labels are optional for every status, including Contact (stored as
        # database). They are agent-chosen labels and never required or derived.
        if not cleaned.get('source'):
            cleaned['source'] = 'personal'
        if 'bought_through_agent' not in self.data:
            cleaned['bought_through_agent'] = self.instance.bought_through_agent
        if cleaned.get('bought_through_agent') is False:
            cleaned['house_anniversary'] = self.instance.house_anniversary
        previous_stage = self.instance.classification if self.instance.pk else 'database'
        previous_pipeline = self.instance.pipeline_status if self.instance.pk else 'active'
        chosen_stage = cleaned.get('classification') or previous_stage
        if cleaned.get('classification'):
            from crm.services import resolve_contact_status
            stage, pipeline = resolve_contact_status(
                previous_stage, previous_pipeline, chosen_stage, None,
            )
            cleaned['classification'] = stage
            self._resolved_pipeline_status = pipeline
        else:
            self._resolved_pipeline_status = previous_pipeline
        return cleaned

    def save(self, commit=True):
        contact = super().save(commit=False)
        contact.role_tags = list(self.cleaned_data.get('role_tags') or [])
        resolved_pipeline = getattr(self, '_resolved_pipeline_status', None)
        if resolved_pipeline:
            # Keep internal historical Active/Pending values intact and keep
            # Closed/Cancelled synchronized with the one agent-facing status.
            contact.pipeline_status = resolved_pipeline
        if contact.pk is None:
            contact.agent = self.agent
            contact.created_by = getattr(self, 'actor', None)
        if commit:
            contact.save()
            self.save_m2m()
        return contact


class ContactStatusForm(forms.Form):
    classification = forms.ChoiceField(
        label='CRM Status',
        choices=CONTACT_CLASSIFICATION_CHOICES,
        required=False,
        widget=forms.Select(attrs={
            'class': 'h-9 px-2 rounded-md border border-line-strong bg-white text-xs '
                     'focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none',
        }),
    )
    database_level = forms.ChoiceField(
        label='A–D label',
        choices=[
            ('', 'No Label'),
            ('A', 'Label A'),
            ('B', 'Label B'),
            ('C', 'Label C'),
            ('D', 'Label D'),
        ],
        required=False,
        widget=forms.Select(attrs={
            'class': 'h-9 px-2 rounded-md border border-line-strong bg-white text-xs '
                     'focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none',
        }),
    )

    def clean(self):
        cleaned = super().clean()
        if not any(
            field in self.data
            for field in ('classification', 'database_level')
        ):
            raise ValidationError(
                'Choose a CRM Status or A–D label.',
            )
        return cleaned


class ContactVoidForm(forms.Form):
    """Agent void form for a Contact, Lead or Customer.

    For a Lead or Customer the agent must choose the ongoing person stage
    (Contact or Lead). A Contact record is marked Void separately and may then
    be soft-deleted. A–D labels and history are never changed by this form.
    """

    resulting_stage = forms.ChoiceField(
        label='Ongoing CRM Status',
        required=False,
        choices=[
            ('', 'Choose Contact or Lead'),
            ('contact', 'Contact'),
            ('lead', 'Lead'),
        ],
        help_text=(
            'Required when voiding a Lead or Customer. The same person and all '
            'history stay unchanged.'
        ),
        error_messages={
            'required': 'Choose whether the ongoing person record should be a Contact or a Lead.',
        },
        widget=forms.Select(attrs={'class': SELECT}),
    )
    reason = forms.CharField(
        label='Reason (optional)',
        required=False,
        max_length=1000,
        help_text='Private to you.',
        widget=forms.Textarea(attrs={
            'class': TEXTAREA, 'rows': 3, 'autocomplete': 'off',
            'placeholder': 'Optional private note about this void.',
        }),
    )

    def __init__(self, *args, require_choice=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['resulting_stage'].required = bool(require_choice)

    def clean_resulting_stage(self):
        value = (self.cleaned_data.get('resulting_stage') or '').strip().lower()
        if value in {'contact', 'database'}:
            return 'contact'
        if value == 'lead':
            return 'lead'
        return ''


class ContactRecurrenceForm(forms.Form):
    interval_value = forms.IntegerField(
        label='Every', min_value=1, max_value=365,
        widget=forms.NumberInput(attrs={'class': INPUT, 'min': '1'}),
    )
    interval_unit = forms.ChoiceField(
        label='Unit',
        choices=[('days', 'Days'), ('weeks', 'Weeks'), ('months', 'Months')],
        widget=forms.Select(attrs={'class': SELECT}),
    )
    next_due_date = forms.DateField(
        label='First / next reminder',
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )


class CrmContactFollowupForm(forms.ModelForm):
    """Focused future follow-up scheduler for one CRM contact.

    The contact is attached by the view/server; there are no Lead, File or
    contact selectors, and legacy associations are never copied here.
    """

    class Meta:
        model = CrmActivity
        fields = ['kind', 'subject', 'due_date', 'notes']
        widgets = {
            'kind': forms.Select(attrs={'class': SELECT}),
            'subject': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'due_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, contact=None, actor=None, **kwargs):
        self.contact = contact
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.fields['kind'].label = 'Activity type'
        self.fields['due_date'].required = True
        self.fields['due_date'].label = 'Due date'
        self.fields['due_date'].help_text = (
            'Required. The follow-up appears in Scheduled activities and in the '
            'contact’s derived Next follow-up date.'
        )
        self.fields['notes'].required = False
        self.fields['notes'].label = 'Notes'
        if not self.instance.pk:
            self.fields['kind'].initial = 'task'

    def clean_due_date(self):
        due_date = self.cleaned_data.get('due_date')
        if due_date is not None and due_date < timezone.localdate():
            raise ValidationError('Choose today or a future date for a follow-up.')
        return due_date

    def save(self, commit=True):
        activity = super().save(commit=False)
        activity.agent = self.contact.agent
        activity.crm_contact = self.contact
        activity.lead = None
        activity.contact = None
        activity.file = None
        activity.completed_on = None
        activity.completed_by = None
        activity.completed_at = None
        activity.is_referral = activity.kind == 'referral'
        if activity.pk is None:
            activity.created_by = self.actor
        if commit:
            activity.save()
            self.save_m2m()
        return activity


class CrmContactActivityForm(forms.ModelForm):
    """Simple completed-interaction logger from a contact profile.

    The current contact is attached server-side. This form intentionally has
    no contact/lead/file selectors and no due date.
    """

    INTERACTION_KINDS = [
        ('call', 'Call'),
        ('text', 'Text'),
        ('email', 'Email'),
        ('meeting', 'Meeting'),
        ('note', 'Note'),
        ('referral', 'Referral'),
    ]

    kind = forms.ChoiceField(
        choices=INTERACTION_KINDS,
        widget=forms.Select(attrs={'class': SELECT}),
    )

    class Meta:
        model = CrmActivity
        fields = ['kind', 'subject', 'notes', 'completed_on', 'is_referral']
        widgets = {
            'subject': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'completed_on': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
            'is_referral': forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['completed_on'].required = True
        self.fields['completed_on'].initial = timezone.localdate()
        self.fields['notes'].label = 'Notes / feedback'
        self.fields['is_referral'].label = 'Referral activity'

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('kind') == 'referral':
            cleaned['is_referral'] = True
        return cleaned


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
        contact_qs = CrmContact.objects.filter(agent=agent)
        active_contacts_q = Q(archived_at__isnull=True, voided_at__isnull=True)
        if self.instance.pk and self.instance.crm_contact_id:
            # Keep an existing linked Contact selectable so voiding/archiving
            # that Contact never silently detaches legacy lead history on save.
            contact_qs = contact_qs.filter(
                Q(pk=self.instance.crm_contact_id) | active_contacts_q,
            )
        else:
            contact_qs = contact_qs.filter(active_contacts_q)
        self.fields['crm_contact'].queryset = contact_qs.order_by('name', 'pk')
        self.fields['crm_contact'].label_from_instance = _crm_contact_option_label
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


def _crm_contact_option_label(contact):
    if contact.voided_at is not None:
        return f'{contact.name} — voided Contact (read-only history)'
    if contact.archived_at is not None:
        return f'{contact.name} — deleted Contact (read-only history)'
    return contact.name


class CrmActivityForm(forms.ModelForm):
    class Meta:
        model = CrmActivity
        fields = [
            'lead', 'kind', 'subject', 'due_date', 'completed_on',
            'crm_contact', 'file', 'notes', 'is_referral',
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
            'is_referral': forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        self.agent = agent
        super().__init__(*args, **kwargs)
        self.fields['lead'].required = False
        self.fields['crm_contact'].required = False
        self.fields['file'].required = False
        if agent is None:
            self.fields['lead'].queryset = Lead.objects.none()
            self.fields['crm_contact'].queryset = CrmContact.objects.none()
            self.fields['file'].queryset = CrmActivity._meta.get_field('file').related_model.objects.none()
            return
        leads = Lead.objects.filter(agent=agent)
        files = files_for_user(agent.user).filter(review_status='approved')
        self.fields['lead'].queryset = leads
        self.fields['file'].queryset = files
        contact_qs = CrmContact.objects.filter(agent=agent)
        active_contacts_q = Q(archived_at__isnull=True, voided_at__isnull=True)
        if self.instance.pk and self.instance.crm_contact_id:
            # Keep the existing association selectable even if that Contact was
            # later voided/deleted; never silently detach history on save.
            contact_qs = contact_qs.filter(
                Q(pk=self.instance.crm_contact_id) | active_contacts_q,
            )
        else:
            contact_qs = contact_qs.filter(active_contacts_q)
        self.fields['crm_contact'].queryset = contact_qs.order_by('name', 'pk')
        self.fields['crm_contact'].label_from_instance = _crm_contact_option_label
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
        if activity.kind == 'referral':
            activity.is_referral = True
        if activity.completed_on and not activity.completed_at:
            activity.completed_at = timezone.now()
            activity.completed_by = getattr(self, 'actor', None)
        if commit:
            activity.save()
            self.save_m2m()
        return activity


class OpenHouseLogForm(forms.ModelForm):
    """Private per-agent open-house / lead-source log entry."""

    existing_contact = forms.ModelChoiceField(
        label='Link an existing CRM contact (optional)',
        queryset=CrmContact.objects.none(),
        required=False,
        empty_label='— Create / review a new contact below —',
        widget=forms.Select(attrs={'class': SELECT}),
    )

    class Meta:
        from crm.models import OpenHouseLog

        model = OpenHouseLog
        fields = [
            'event_date', 'file', 'property_address', 'source', 'visitor_name',
            'email', 'phone', 'notes',
        ]
        widgets = {
            'event_date': forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
            'file': forms.Select(attrs={'class': SELECT}),
            'property_address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'source': forms.Select(attrs={'class': SELECT}),
            'visitor_name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'phone': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 3}),
        }

    def __init__(self, *args, agent=None, **kwargs):
        from crm.models import OpenHouseLog
        self.agent = agent
        super().__init__(*args, **kwargs)
        self.fields['event_date'].initial = timezone.localdate()
        self.fields['event_date'].required = True
        self.fields['visitor_name'].required = False
        if agent is None:
            self.fields['file'].queryset = OpenHouseLog._meta.get_field('file').related_model.objects.none()
            self.fields['existing_contact'].queryset = CrmContact.objects.none()
        else:
            self.fields['file'].queryset = files_for_user(agent.user).exclude(
                status__in=['void', 'cancelled'],
            ).order_by('-created_at', 'file_number')
            self.fields['existing_contact'].queryset = CrmContact.objects.filter(
                agent=agent, voided_at__isnull=True, archived_at__isnull=True,
            ).order_by('name', 'pk')

    def clean_existing_contact(self):
        contact = self.cleaned_data.get('existing_contact')
        if contact is not None and (self.agent is None or contact.agent_id != self.agent.pk):
            raise ValidationError('Choose a contact from your own CRM.')
        return contact

    def clean_file(self):
        transaction_file = self.cleaned_data.get('file')
        if transaction_file is not None and self.agent is not None:
            if not files_for_user(self.agent.user).filter(
                pk=transaction_file.pk,
            ).exclude(status__in=['void', 'cancelled']).exists():
                raise ValidationError('That file is not available to you.')
        return transaction_file

    def clean(self):
        cleaned = super().clean()
        existing = cleaned.get('existing_contact')
        if not existing and not (cleaned.get('visitor_name') or '').strip() \
                and not (cleaned.get('email') or '').strip() \
                and not (cleaned.get('phone') or '').strip():
            self.add_error(
                'visitor_name',
                'Choose an existing CRM contact or enter a visitor name, email or phone.',
            )
        if existing and not (cleaned.get('visitor_name') or '').strip():
            cleaned['visitor_name'] = existing.name
        if not cleaned.get('property_address') and cleaned.get('file'):
            cleaned['property_address'] = cleaned['file'].address
        return cleaned

    def save(self, commit=True):
        log = super().save(commit=False)
        log.agent = self.agent
        log.created_by = getattr(self, 'actor', None)
        if commit:
            log.save()
        return log


class CrmLevelCalendarForm(forms.Form):
    title = forms.CharField(
        label='Event title', max_length=150,
        widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
    )
    event_date = forms.DateField(
        label='Date', widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )
    start_time = forms.TimeField(
        label='Time (optional)', required=False,
        widget=forms.TimeInput(attrs={'class': INPUT, 'type': 'time'}),
    )
    description = forms.CharField(
        label='Notes for the event (optional)', required=False,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 3}),
    )

    def __init__(self, *args, level=None, **kwargs):
        self.level = level or 'A'
        super().__init__(*args, **kwargs)
        self.fields['title'].initial = f'Level {self.level} – Event'
        self.fields['event_date'].initial = timezone.localdate()


class EventForm(forms.ModelForm):
    class Meta:
        model = OpenHouseEvent
        fields = ['property_address', 'event_date', 'start_time', 'end_time']
        widgets = {
            'property_address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'event_date': forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
            'start_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': INPUT}),
            'end_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time', 'class': INPUT}),
        }

    def clean(self):
        data = super().clean()
        if data.get('start_time') and data.get('end_time') and data['start_time'] >= data['end_time']:
            self.add_error('end_time', 'Choose an end time after the start time.')
        return data


class VisitorForm(forms.Form):
    name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': INPUT}))
    phone = forms.CharField(max_length=40, widget=forms.TextInput(attrs={'class': INPUT, 'type': 'tel'}))
    email = forms.EmailField(widget=forms.EmailInput(attrs={'class': INPUT}))
    represented = forms.ChoiceField(label='Are you working with a Realtor?',
                                    choices=[('yes', 'Yes'), ('no', 'No')], widget=forms.RadioSelect)
    listings = forms.ChoiceField(
        label='Would you like to receive further information about available listings in this area?',
        choices=[('yes', 'Yes'), ('no', 'No')], widget=forms.RadioSelect, required=False,
    )

    def clean(self):
        data = super().clean()
        if data.get('represented') == 'no' and not data.get('listings'):
            self.add_error('listings', 'Please choose Yes or No.')
        return data
