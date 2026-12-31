import re
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from agents.models import AgentProfile, FileCapPosting
from accounts.models import User
from company.models import Office, Role
from contacts.models import Contact, FileContact
from core.money import apply_percentage, format_cad_cents, from_cents, to_cents
from transactions.deal_types import (
    allowed_deal_type_keys, deal_type_form_choices, default_deal_type_key,
)
from transactions.services import editable_file_status_choices
from transactions.trust_workflow import is_late_deposit_values
from transactions.models import (
    FileAgentAllocation, FileCondition, NonTrustReceipt, OutsideBrokeragePayment,
    TaskTemplate, TaskTemplateItem, TransactionFile, TrustBalancePayment,
    TrustDeposit, TrustFileProfile, TrustPayout, WorkspaceDocument,
)

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
DATE = INPUT.replace('px-3', 'px-3') + ' date-input'
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
FILE = 'block w-full text-xs text-ink-2 file:mr-3 file:rounded-full file:border-0 file:bg-inset file:px-3 file:py-1.5 file:text-xs file:font-semibold'


def clean_trust_scan(upload):
    if not upload:
        return upload
    suffix = '.' + upload.name.rsplit('.', 1)[-1].lower() if '.' in upload.name else ''
    if suffix not in {'.pdf', '.jpg', '.jpeg', '.png'}:
        raise ValidationError('Upload a PDF, JPG or PNG file.')
    if upload.size > 10 * 1024 * 1024:
        raise ValidationError('The file is too large. Maximum size is 10 MB.')
    return upload


class FileStatusReasonForm(forms.Form):
    """Reason required when an administrator voids or cancels a file."""

    reason = forms.CharField(
        label='Reason',
        max_length=1000,
        required=False,
        widget=forms.Textarea(attrs={
            'class': TEXTAREA, 'rows': 3, 'autocomplete': 'off',
            'placeholder': 'Explain why this file is being changed.',
        }),
    )

    def clean_reason(self):
        reason = (self.cleaned_data.get('reason') or '').strip()
        if not reason:
            raise forms.ValidationError('Enter a reason before continuing.')
        return reason


class QuickStatusForm(forms.Form):
    """Compact status change from the shared transaction listing."""

    status = forms.ChoiceField(
        label='Status',
        choices=[],
        widget=forms.Select(attrs={
            'class': SELECT,
            'id': 'quick-file-status-select',
            'data-quick-status-select': 'true',
            'autocomplete': 'off',
        }),
        error_messages={
            'required': 'Select a status.',
            'invalid_choice': 'Select an authorized status: Finalized, Pending or Sold.',
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['status'].choices = editable_file_status_choices()


class AgentFileVoidForm(forms.Form):
    """Agent draft-file Void confirmation with linked-Customer CRM Status choice."""

    resulting_stage = forms.ChoiceField(
        label='Ongoing CRM Status',
        required=False,
        choices=[
            ('', 'Choose Contact or Lead'),
            ('contact', 'Contact'),
            ('lead', 'Lead'),
        ],
        help_text=(
            'Required when the linked person has CRM Status Customer: choose whether '
            'the same person continues as a Contact or a Lead. Their A–D label, '
            'notes, activities, referrals and linked files stay unchanged.'
        ),
        error_messages={
            'required': 'Choose whether the ongoing linked person should become a Contact or a Lead.',
        },
        widget=forms.Select(attrs={'class': SELECT}),
    )
    reason = forms.CharField(
        label='Reason (optional)',
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={
            'class': TEXTAREA, 'rows': 3, 'autocomplete': 'off',
            'placeholder': 'Optional note about why this draft is void.',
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


class AgentChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.display_label  # "Full Name — Email"


def _validate_offer_dates(form, values):
    accepted = values.get('acceptance_date')
    if accepted and values.get('offer_date') and accepted < values['offer_date']:
        form.add_error('acceptance_date', 'Acceptance cannot be before the written offer.')
    if accepted and values.get('possession_date') and accepted > values['possession_date']:
        form.add_error('possession_date', 'Possession cannot be before acceptance.')


class TransactionFileForm(forms.ModelForm):
    enforce_creation_requirements = True

    deal_type = forms.ChoiceField(
        label='Deal Type', required=False,
        choices=[], widget=forms.Select(attrs={'class': SELECT}),
    )
    file_number = forms.CharField(
        label='File Number', required=False, max_length=20,
        help_text=(
            'Optional. Leave blank to use the next number automatically. '
            'The file number cannot be changed after the file is created.'
        ),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'off',
            'placeholder': 'e.g. 001 or CBE-000001',
        }),
    )
    agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True,
        ),
        label='Agent',
        empty_label='Select an agent',
        required=False,
        widget=forms.Select(attrs={'class': 'sr-only', 'data-agent-select': 'true', 'tabindex': '-1'}),
    )
    buyer_agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True,
        ),
        label='Buyer Agent',
        empty_label='Select a buyer-side agent',
        required=False,
        widget=forms.Select(attrs={'class': 'sr-only', 'data-agent-select': 'true', 'tabindex': '-1'}),
    )
    seller_agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True,
        ),
        label='Seller Agent',
        empty_label='Select a seller-side agent',
        required=False,
        widget=forms.Select(attrs={'class': 'sr-only', 'data-agent-select': 'true', 'tabindex': '-1'}),
    )
    cheque_amount = forms.DecimalField(
        label='Trust cheque amount', max_digits=14, decimal_places=2, required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    sale_price = forms.DecimalField(
        label='Sale Price', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    list_price = forms.DecimalField(
        label='List Price', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    acceptance_date = forms.DateField(
        label='Offer accepted on',
        required=False,
        widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
    )
    buyer_co_agents = forms.ModelMultipleChoiceField(
        label='Buyer Agents',
        queryset=AgentProfile.objects.none(), required=False,
        widget=forms.SelectMultiple(attrs={'class': 'sr-only', 'tabindex': '-1'}),
    )
    seller_co_agents = forms.ModelMultipleChoiceField(
        label='Seller Agents',
        queryset=AgentProfile.objects.none(), required=False,
        widget=forms.SelectMultiple(attrs={'class': 'sr-only', 'tabindex': '-1'}),
    )

    class Meta:
        model = TransactionFile
        fields = [
            'agent', 'dual_agent_mode', 'buyer_agent', 'seller_agent',
            'status', 'type', 'deal_type', 'mls_no', 'address', 'city', 'postal_code',
            'representation', 'multiple_offers',
            'offer_date', 'condition_removal_date',
            'mortgage_condition_date', 'inspection_condition_date',
            'lawyer_condition_date', 'other_condition_date', 'other_condition_text',
            'possession_date', 'list_date', 'date_cheque_received',
            'date_cheque_deposited', 'comments',
        ]
        labels = {
            'date_cheque_received': 'Trust date cheque received',
            'date_cheque_deposited': 'Trust date cheque deposited',
        }
        widgets = {
            'status': forms.Select(attrs={'class': SELECT}),
            'dual_agent_mode': forms.Select(attrs={'class': SELECT}),
            'type': forms.Select(attrs={'class': SELECT}),
            'deal_type': forms.Select(attrs={'class': SELECT}),
            'multiple_offers': forms.RadioSelect(attrs={'class': 'accent-accent'}),
            'other_condition_text': forms.TextInput(attrs={'class': INPUT, 'placeholder': 'Required name when Other condition is used'}),
            'mls_no': forms.TextInput(attrs={'class': INPUT}),
            'address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'city': forms.TextInput(attrs={'class': INPUT}),
            'postal_code': forms.TextInput(attrs={'class': INPUT}),
            'representation': forms.Select(attrs={'class': SELECT, 'data-representation': 'true'}),
            'offer_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'condition_removal_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'mortgage_condition_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'inspection_condition_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'lawyer_condition_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'other_condition_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'possession_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'list_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'date_cheque_received': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'date_cheque_deposited': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'comments': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, allow_file_number_assignment=False, **kwargs):
        self.allow_file_number_assignment = allow_file_number_assignment
        super().__init__(*args, **kwargs)
        if type(self) is TransactionFileForm and not self.instance.pk:
            self.fields['opening_payer'] = forms.CharField(
                label='Received from', required=False, max_length=150, widget=forms.TextInput(attrs={'class': INPUT}),
            )
            self.fields['opening_cheque_date'] = forms.DateField(
                label='Cheque date', required=False, widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
            )
            self.fields['opening_scan'] = forms.FileField(
                label='Cheque copy', required=False, validators=[clean_trust_scan],
            )
        if 'dual_agent_mode' in self.fields:
            self.fields['dual_agent_mode'].required = False
            self.fields['dual_agent_mode'].choices = [
                ('same', 'Same agent for both sides'),
                ('different', 'Different buyer and seller agents'),
            ]
        if 'representation' in self.fields:
            self.fields['representation'].label = 'Representing Side'
            self.fields['representation'].choices = [
                ('buyer', 'Buyer'),
                ('seller', 'Seller'),
                ('dual', 'Dual'),
            ]
        if self.instance and self.instance.pk:
            try:
                profile = self.instance.trust_profile
            except Exception:
                profile = None
            if profile is not None:
                self.fields['acceptance_date'].initial = profile.acceptance_date
        else:
            self.fields['acceptance_date'].initial = None
        if 'deal_type' in self.fields:
            # Dynamic Deal Types come from Settings. Existing records keep their
            # current key selectable even if it was later archived.
            existing_deal_type = (
                self.instance.deal_type if self.instance and self.instance.pk else ''
            )
            self.fields['deal_type'].choices = deal_type_form_choices(
                include_office_only=True, existing_key=existing_deal_type,
            )
            self.fields['deal_type'].required = False
            self.fields['deal_type'].help_text = ''
            if not existing_deal_type:
                default_key = default_deal_type_key()
                available_keys = {key for key, _ in self.fields['deal_type'].choices}
                self.fields['deal_type'].initial = default_key if default_key in available_keys else ''
        if 'status' in self.fields:
            # Void and Cancel are dedicated, reason-required actions, never
            # silent choices in the general file form.
            self.fields['status'].choices = editable_file_status_choices()
        # The number is chosen once on creation and is immutable afterwards.
        # An unnumbered agent-created file may be assigned its official number
        # by the office from the edit/review form.
        if self.instance and self.instance.pk:
            if not (allow_file_number_assignment and not self.instance.file_number):
                self.fields.pop('file_number', None)
            else:
                self.fields['file_number'].label = 'File number'
                self.fields['file_number'].initial = ''
                self.fields['file_number'].help_text = ''
                self.fields['file_number'].widget.attrs['placeholder'] = 'Assign official number (e.g. 001)'
        self._restrict_agent_choices()
        co_queryset = AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True,
        ).order_by('last_name', 'first_name', 'pk')
        if self.instance and self.instance.pk:
            current_co_ids = set(self.instance.agent_assignments.values_list('agent_id', flat=True))
            co_queryset = AgentProfile.objects.select_related('user').filter(
                Q(status='active', user__is_active=True) | Q(pk__in=current_co_ids),
            ).order_by('last_name', 'first_name', 'pk')
            if 'buyer_co_agents' in self.fields:
                self.initial['buyer_co_agents'] = self.instance.agent_assignments.filter(
                    side='buyer',
                ).exclude(
                    agent_id__in=[pk for pk in (self.instance.buyer_agent_id, self.instance.agent_id) if pk],
                ).values_list('agent_id', flat=True)
            if 'seller_co_agents' in self.fields:
                self.initial['seller_co_agents'] = self.instance.agent_assignments.filter(
                    side='seller',
                ).exclude(
                    agent_id__in=[pk for pk in (self.instance.seller_agent_id, self.instance.agent_id) if pk],
                ).values_list('agent_id', flat=True)
        for name in ('buyer_co_agents', 'seller_co_agents'):
            if name in self.fields:
                self.fields[name].queryset = co_queryset
        if self.instance and self.instance.pk:
            if (
                self.instance.trust_balance_cents is not None
                and 'cheque_amount' in self.fields
            ):
                self.fields['cheque_amount'].initial = from_cents(self.instance.trust_balance_cents)
            if self.instance.sale_price_cents is not None:
                self.fields['sale_price'].initial = from_cents(self.instance.sale_price_cents)
            if self.instance.list_price_cents is not None:
                self.fields['list_price'].initial = from_cents(self.instance.list_price_cents)

    def clean_file_number(self):
        """Normalise an admin-entered file number and keep it unique.

        Any short, readable format is allowed, preserving leading zeros. Blank
        stays blank so the view can allocate the next sequence number.
        """
        from transactions.services import validate_file_number
        return validate_file_number(
            self.cleaned_data.get('file_number'),
            exclude_pk=self.instance.pk if self.instance and self.instance.pk else None,
        )

    def _restrict_agent_choices(self):
        """Only active agents for new assignments; keep already-saved ones.

        An existing file whose agent later moved to On Hold keeps that agent
        selectable so editing unrelated fields cannot silently reassign it.
        A deactivated (deleted with history) agent is also kept for the same
        reason but never offered for a new assignment.
        """
        current_ids = set()
        if self.instance and self.instance.pk:
            current_ids = {
                pk for pk in (
                    self.instance.agent_id,
                    self.instance.buyer_agent_id,
                    self.instance.seller_agent_id,
                ) if pk
            }
        queryset = AgentProfile.objects.select_related('user').filter(
            Q(status='active', user__is_active=True) | Q(pk__in=current_ids)
        ).order_by('last_name', 'first_name', 'pk')
        for name in ('agent', 'buyer_agent', 'seller_agent'):
            if name in self.fields:
                self.fields[name].queryset = queryset

    def clean(self):
        cleaned = super().clean()
        representation = cleaned.get('representation')
        mode = cleaned.get('dual_agent_mode') or 'same'
        agent = cleaned.get('agent')
        buyer_agent = cleaned.get('buyer_agent')
        seller_agent = cleaned.get('seller_agent')

        if not cleaned.get('deal_type'):
            if self.instance.pk:
                cleaned['deal_type'] = self.instance.deal_type
            else:
                default_key = default_deal_type_key()
                if default_key:
                    cleaned['deal_type'] = default_key
                else:
                    self.add_error('deal_type', 'Select a deal type.')
        if 'multiple_offers' in self.fields:
            if 'multiple_offers' not in self.data and self.instance.pk:
                cleaned['multiple_offers'] = self.instance.multiple_offers or ''
            elif cleaned.get('multiple_offers') not in {'', 'yes', 'no'}:
                cleaned['multiple_offers'] = ''
        if not self.instance.pk and self.enforce_creation_requirements:
            sale = cleaned.get('sale_price')
            if sale is not None and sale <= 0:
                self.add_error('sale_price', 'Enter a sale price greater than zero or leave it blank.')
            if cleaned.get('multiple_offers') not in {'yes', 'no'}:
                self.add_error('multiple_offers', 'Choose Yes or No for Multiple Offers.')
        # Changing transaction side hides the other side's controls. Preserve
        # already-saved values when an omitted field was only hidden by the UI,
        # while still allowing an explicit posted blank value to clear a field.
        if self.instance.pk:
            for field_name in (
                'list_date', 'listing_expiry', 'offer_date', 'condition_removal_date',
                'mortgage_condition_date', 'inspection_condition_date',
                'lawyer_condition_date', 'other_condition_date',
                'other_condition_text', 'possession_date',
                'date_cheque_received', 'date_cheque_deposited',
            ):
                if field_name in self.fields and field_name not in self.data:
                    cleaned[field_name] = getattr(self.instance, field_name)
            if self.data.get('offer_number', str(self.instance.offer_number)) != str(self.instance.offer_number):
                self.add_error(None, 'This offer changed. Reopen the listing to edit the current offer.')
            if (self.instance.offer_number > 1 and not self.instance.offer_date
                    and (cleaned.get('offer_date') or cleaned.get('acceptance_date'))):
                from transactions.services import previous_offer_unsettled
                if previous_offer_unsettled(self.instance):
                    self.add_error('offer_date', 'The office must finish the previous offer before you can add another.')
            if self.instance.representation in ('seller', 'dual') and self.instance.status == 'pending':
                # Clearing a live offer in the full editor must not bypass the
                # cancellation snapshot or reuse the same trade for a new offer.
                accepted = getattr(getattr(self.instance, 'trust_profile', None), 'acceptance_date', None)
                if 'acceptance_date' not in self.data:
                    cleaned['acceptance_date'] = accepted
                if self.instance.offer_date and not cleaned.get('offer_date') and (
                        accepted or self.instance.trust_deposits.filter(is_void=False).exists()):
                    self.add_error('offer_date', 'Use Cancel current offer on the listing to preserve the original offer.')
                elif self.instance.offer_date and accepted and not cleaned.get('acceptance_date'):
                    self.add_error('acceptance_date', 'Use Cancel current offer on the listing to preserve the original offer.')
        if representation in ('seller', 'dual') and (not self.instance.pk or self.instance.status == 'pending'):
            _validate_offer_dates(self, cleaned)
            expiry = cleaned.get('listing_expiry', self.instance.listing_expiry)
            if cleaned.get('offer_date') and (self.instance.listing_withdrawn or (
                    expiry and expiry < cleaned['offer_date'])):
                self.add_error('offer_date', 'Extend or reactivate the listing before adding an offer.')
        if cleaned.get('deal_type') == 'shay_homes' and representation == 'buyer':
            self.add_error(
                'deal_type',
                'Shay Homes is only available for Seller or Dual representation.',
            )
        if self.instance.pk and 'status' in cleaned and cleaned['status'] != self.instance.status:
            from transactions.services import pending_payout_issue
            if pending_payout_issue(self.instance):
                self.add_error('status', 'Resolve the outstanding file issue before changing status.')
        if cleaned.get('opening_cheque_date') and cleaned.get('date_cheque_deposited'):
            if cleaned['opening_cheque_date'] > cleaned['date_cheque_deposited']:
                self.add_error('date_cheque_deposited', 'Deposit cannot precede the cheque date.')
        if any(cleaned.get(key) for key in ('opening_cheque_date', 'opening_scan', 'opening_payer')):
            if (cleaned.get('cheque_amount') or 0) <= 0:
                self.add_error('cheque_amount', 'Enter the opening cheque amount.')
        # Opening trust dates must be actual, non-future, and not posted into a locked period.
        from transactions.trust_workflow import (
            _check_not_future, _check_period_unlocked,
        )
        received = cleaned.get('date_cheque_received')
        deposited = cleaned.get('date_cheque_deposited')
        for field_name, value, label in (
            ('date_cheque_received', received, 'Date received'),
            ('date_cheque_deposited', deposited, 'Deposit date'),
        ):
            if value is not None:
                try:
                    _check_not_future(value, label)
                    _check_period_unlocked(value)
                except ValueError as exc:
                    self.add_error(field_name, str(exc))
        if received and deposited and deposited < received:
            self.add_error(
                'date_cheque_deposited',
                'Date deposited cannot be earlier than date received.',
            )
        if cleaned.get('deal_type') == 'shay_homes' and representation in {'seller', 'dual'} \
                and self.instance.pk is None:
            # Initial deposit is held by the builder; do not treat it as brokerage trust.
            self.instance.trust_balance_cents = None
            cleaned['cheque_amount'] = None
        if self.instance.pk:
            posted_opening = self.instance.trust_deposits.filter(
                is_opening=True, date_deposited__isnull=False,
            ).exclude(amount_cents__isnull=True).exclude(amount_cents=0).exists()
            if posted_opening and 'cheque_amount' in self.fields:
                new_amount = (
                    to_cents(cleaned['cheque_amount'])
                    if cleaned.get('cheque_amount') is not None else None
                )
                if new_amount != self.instance.trust_balance_cents:
                    self.add_error(
                        'cheque_amount',
                        'The posted opening trust deposit is immutable. '
                        'Use a reviewed correction/reversal entry instead.',
                    )
                if received != self.instance.date_cheque_received:
                    self.add_error(
                        'date_cheque_received',
                        'The posted opening trust receipt date cannot be changed.',
                    )
                if deposited != self.instance.date_cheque_deposited:
                    self.add_error(
                        'date_cheque_deposited',
                        'The posted opening trust deposit date cannot be changed.',
                    )
        if representation == 'buyer':
            if agent is None:
                self.add_error('agent', 'Select the agent assigned to this Buyer file.')
            cleaned['dual_agent_mode'] = 'same'
            cleaned['buyer_agent'] = agent
            cleaned['seller_agent'] = None
        elif representation == 'seller':
            if agent is None:
                self.add_error('agent', 'Select the agent assigned to this Seller file.')
            cleaned['dual_agent_mode'] = 'same'
            cleaned['seller_agent'] = agent
            cleaned['buyer_agent'] = None
        elif representation == 'dual':
            if mode == 'different':
                if buyer_agent is None:
                    self.add_error('buyer_agent', 'Select the buyer-side agent.')
                if seller_agent is None:
                    self.add_error('seller_agent', 'Select the seller-side agent.')
                if buyer_agent is not None and seller_agent is not None \
                        and buyer_agent.pk == seller_agent.pk:
                    self.add_error(
                        'seller_agent',
                        'Choose two different agents for a Dual file, or use the same '
                        'agent for both sides.',
                    )
                cleaned['dual_agent_mode'] = 'different'
                # The buyer agent mirrors into the primary/listing agent field.
                if buyer_agent is not None:
                    cleaned['agent'] = buyer_agent
            else:
                if agent is None:
                    self.add_error('agent', 'Select the agent assigned to both sides.')
                cleaned['dual_agent_mode'] = 'same'
                cleaned['buyer_agent'] = agent
                cleaned['seller_agent'] = agent

        if cleaned.get('cheque_amount') is not None:
            self.instance.trust_balance_cents = to_cents(cleaned['cheque_amount'])
        if 'sale_price' in self.data:
            self.instance.sale_price_cents = (
                to_cents(cleaned['sale_price']) if cleaned.get('sale_price') is not None else None
            )
        elif not self.instance.pk:
            self.instance.sale_price_cents = None
        if 'list_price' in self.data:
            self.instance.list_price_cents = (
                to_cents(cleaned['list_price']) if cleaned.get('list_price') is not None else None
            )
        elif not self.instance.pk:
            self.instance.list_price_cents = None
        if self.instance.pk and 'comments' not in self.data:
            cleaned['comments'] = self.initial.get('comments', self.instance.comments)
        self._block_posted_agent_changes(cleaned)
        self._validate_co_agent_changes(cleaned)
        return cleaned

    def _validate_co_agent_changes(self, cleaned):
        """Freeze only sides whose cap or payout history has already posted."""
        if not self.instance.pk:
            return
        existing_rows = list(self.instance.agent_assignments.values_list('agent_id', 'side'))
        if not existing_rows:
            return
        existing_by_side = {
            'buyer': {agent_id for agent_id, side in existing_rows if side == 'buyer'},
            'seller': {agent_id for agent_id, side in existing_rows if side == 'seller'},
        }
        buyer_agents, seller_agents = self.side_assignment_agents(cleaned)
        desired_by_side = {
            'buyer': {agent.pk for agent in buyer_agents},
            'seller': {agent.pk for agent in seller_agents},
        }
        posted_cap_agent_ids = set(
            FileCapPosting.objects.filter(file=self.instance).values_list(
                'agent_id', flat=True,
            )
        )
        has_payout = self.instance.agent_payouts.filter(kind='payout').exists()
        for side_name in ('buyer', 'seller'):
            old_ids = existing_by_side[side_name]
            new_ids = desired_by_side[side_name]
            if old_ids == new_ids or not old_ids:
                continue
            affected_ids = old_ids | new_ids
            if has_payout:
                self.add_error(
                    None,
                    'Agent assignments for this file cannot be changed after a payout Push. '
                    'Keep the historical assignment; contact the office administrator for a reviewed correction.',
                )
                break
            if posted_cap_agent_ids & old_ids:
                self.add_error(
                    None,
                    f'The {side_name} side has posted cap history. Keep its assigned agent(s); '
                    'money corrections are still allowed, or use a reviewed office correction.',
                )
                break

    def side_assignment_agents(self, cleaned=None):
        """Return explicit buyer/seller agent lists for assignment sync."""
        cleaned = cleaned or getattr(self, 'cleaned_data', {}) or {}
        representation = cleaned.get('representation') or self.instance.representation
        mode = cleaned.get('dual_agent_mode') or self.instance.dual_agent_mode or 'same'
        agent = cleaned.get('agent') or self.instance.agent
        buyer_agent = cleaned.get('buyer_agent') or self.instance.buyer_agent
        seller_agent = cleaned.get('seller_agent') or self.instance.seller_agent
        buyer_co = list(cleaned.get('buyer_co_agents') or [])
        seller_co = list(cleaned.get('seller_co_agents') or [])

        def unique(items):
            result = []
            for item in items:
                if item is not None and item not in result:
                    result.append(item)
            return result

        if representation == 'buyer':
            return unique([agent] + buyer_co), []
        if representation == 'seller':
            return [], unique([agent] + seller_co)
        if representation == 'dual' and mode == 'different':
            return unique([buyer_agent] + buyer_co), unique([seller_agent] + seller_co)
        primary = agent or buyer_agent or seller_agent
        return unique([primary] + buyer_co), unique([primary] + seller_co)

    def _block_posted_agent_changes(self, cleaned):
        """Keep cap postings immutable: a posted side cannot change agent.

        Money corrections remain possible. Reassigning a side whose cap has
        already posted would move historical cap money between agents, so it is
        blocked with a clear message instead of silently reversing it.
        """
        if not self.instance.pk:
            return
        from transactions.services import side_agents

        posted_agent_ids = set(
            FileCapPosting.objects.filter(file=self.instance).values_list('agent_id', flat=True)
        )
        if not posted_agent_ids:
            return

        representation = cleaned.get('representation')
        mode = cleaned.get('dual_agent_mode') or 'same'
        agent = cleaned.get('agent')
        buyer_agent = cleaned.get('buyer_agent')
        seller_agent = cleaned.get('seller_agent')

        if representation == 'buyer':
            new_mapping = {'buyer': agent}
        elif representation == 'seller':
            new_mapping = {'seller': agent}
        elif representation == 'dual' and mode == 'different':
            new_mapping = {'buyer': buyer_agent, 'seller': seller_agent}
        elif representation == 'dual':
            new_mapping = {'buyer': agent, 'seller': agent}
        else:
            new_mapping = {}

        old_mapping = side_agents(self.instance)
        for side_name in ('buyer', 'seller'):
            old_agent = old_mapping.get(side_name)
            new_agent = new_mapping.get(side_name)
            if old_agent is None or old_agent.pk not in posted_agent_ids:
                continue
            if new_agent is not None and new_agent.pk == old_agent.pk:
                continue
            field = 'agent'
            if representation == 'dual' and mode == 'different':
                field = f'{side_name}_agent'
            self.add_error(
                field,
                f'The {side_name} side cap has already posted for '
                f'{old_agent.full_name}. Keep that agent on this side; money '
                f'corrections are still allowed.',
            )


class AgentDraftFileForm(TransactionFileForm):
    """The restricted file form available to an agent's own draft.

    Agent assignment, file number, transaction status and trust cheque fields
    are not agent-controlled. The assigned agent is fixed to the signed-in
    agent, and a Dual file always uses that same agent for both sides.
    """

    enforce_creation_requirements = False

    class Meta(TransactionFileForm.Meta):
        fields = [
            'agent', 'type', 'deal_type', 'mls_no', 'address', 'city', 'postal_code',
            'representation', 'multiple_offers',
            'primary_crm_contact', 'primary_crm_contact_role',
            'offer_date', 'condition_removal_date',
            'mortgage_condition_date', 'inspection_condition_date',
            'lawyer_condition_date', 'other_condition_date', 'other_condition_text',
            'possession_date', 'list_date', 'listing_expiry', 'sale_price',
        ]

    def __init__(self, *args, agent, **kwargs):
        self.agent_profile = agent
        super().__init__(*args, **kwargs)
        self.fields['listing_expiry'].widget = forms.DateInput(attrs={'class': DATE, 'type': 'date'})
        self.fields['agent'].queryset = AgentProfile.objects.filter(pk=agent.pk)
        self.fields['agent'].initial = agent
        self.fields['agent'].required = True
        self.fields['agent'].widget = forms.HiddenInput()
        # Active non-office Deal Types are available to agents. Office-only
        # and archived categories stay blocked for new selections, while an
        # existing file's current key remains editable without being changed.
        existing_deal_type = (
            self.instance.deal_type if self.instance and self.instance.pk else ''
        )
        self.fields['deal_type'].choices = deal_type_form_choices(
            include_office_only=False, existing_key=existing_deal_type,
        )
        self.fields['deal_type'].required = False
        if not existing_deal_type:
            default_key = default_deal_type_key()
            available_keys = {key for key, _ in self.fields['deal_type'].choices}
            self.fields['deal_type'].initial = default_key if default_key in available_keys else ''
        allowed_deal_types = allowed_deal_type_keys(
            include_office_only=False, existing_key=existing_deal_type,
        )
        self.fields['multiple_offers'].required = False
        self._allowed_deal_types = allowed_deal_types
        from crm.models import CrmContact

        self.fields['primary_crm_contact'].widget = forms.HiddenInput()
        self.fields['primary_crm_contact_role'].widget = forms.HiddenInput()
        active_contacts = Q(archived_at__isnull=True, voided_at__isnull=True)
        contact_qs = CrmContact.objects.filter(agent=agent)
        existing_contact_id = (
            self.instance.primary_crm_contact_id if self.instance.pk else None
        )
        if existing_contact_id:
            # Preserve an existing historical file-to-contact link while
            # keeping voided/deleted contacts out of new selections.
            contact_qs = contact_qs.filter(
                Q(pk=existing_contact_id) | active_contacts,
            )
        else:
            contact_qs = contact_qs.filter(active_contacts)
        self.fields['primary_crm_contact'].queryset = contact_qs.order_by(
            'name', 'pk',
        )
        for name, side in [('additional_contacts', 'buyer'), ('additional_sellers', 'seller')]:
            field = forms.ModelMultipleChoiceField(
                queryset=contact_qs.filter(active_contacts).order_by('name', 'pk'),
                required=False, widget=forms.MultipleHiddenInput(),
            )
            self.fields[name] = field
            # Explicitly added names are posted separately from selected CRM IDs.
            self.fields['new_' + name] = forms.CharField(required=False, widget=forms.HiddenInput)
            if self.instance.pk:
                links = self.instance.crm_links.filter(contact__agent=agent)
                if self.instance.representation == 'dual':
                    links = links.filter(role=side)
                elif name == 'additional_sellers':
                    continue
                self.initial[name] = list(links.values_list('contact_id', flat=True))
        self.fields['save_to_crm'] = forms.BooleanField(
            required=False, label='Also save new buyers and sellers to my CRM',
        )
        self.fields['deal_type'].label = 'Deal Type'
        self.fields['other_condition_text'].label = 'Other condition name'
        for name in (
            'file_number', 'status', 'dual_agent_mode', 'buyer_agent',
            'seller_agent', 'cheque_amount', 'date_cheque_received',
            'date_cheque_deposited', 'buyer_co_agents', 'seller_co_agents',
            'comments', 'commission_note',
        ):
            self.fields.pop(name, None)

    def draft_contact_options(self):
        # Share one scoped search list between both roles. Never include private notes.
        return list(self.fields['primary_crm_contact'].queryset.values('id', 'name', 'email', 'phone'))

    def manual_parties(self):
        if not self.instance.pk:
            return []
        return self.instance.file_contacts.filter(role__in=('buyer', 'seller')).exclude(source='draft_crm')

    def clean(self):
        cleaned = super().clean()
        for price in ('sale_price', 'list_price'):
            if cleaned.get(price) is not None and cleaned[price] < 0:
                self.add_error(price, 'Enter a non-negative amount or leave it blank.')
        # The hidden agent field is restricted to this agent by its queryset.
        # Force the same-agent Dual mode regardless of any posted value.
        cleaned['dual_agent_mode'] = 'same'
        posted_deal_type = cleaned.get('deal_type')
        raw_deal_type = self.data.get('deal_type') if self.is_bound else ''
        if raw_deal_type and raw_deal_type not in self._allowed_deal_types:
            self.add_error('deal_type', 'That deal type is not available to agents.')
        elif posted_deal_type and posted_deal_type not in self._allowed_deal_types:
            self.add_error('deal_type', 'That deal type is not available to agents.')
        elif not posted_deal_type:
            if self.instance.pk:
                cleaned['deal_type'] = self.instance.deal_type
            else:
                default_key = default_deal_type_key()
                if default_key and default_key in self._allowed_deal_types:
                    cleaned['deal_type'] = default_key
                else:
                    self.add_error('deal_type', 'Select a deal type.')
        contact = cleaned.get('primary_crm_contact')
        side = cleaned.get('representation')
        if side in ('seller', 'dual'):
            if not cleaned.get('list_date'):
                self.add_error('list_date', 'Enter the listing date.')
            if not cleaned.get('list_price'):
                self.add_error('list_price', 'Enter the listing price.')
            expiry = cleaned.get('listing_expiry')
            if expiry and cleaned.get('list_date') and expiry < cleaned['list_date']:
                self.add_error('listing_expiry', 'Expiry cannot be before the listing date.')
            if cleaned.get('acceptance_date') and not cleaned.get('sale_price'):
                self.add_error('sale_price', 'Enter the sale price for an accepted offer.')
        if side in {'buyer', 'seller'}:
            cleaned['primary_crm_contact_role'] = side if contact else ''
        selected = {contact.pk} if contact else set()
        for name in ('additional_contacts', 'additional_sellers'):
            extra = cleaned.get(name)
            if not extra:
                continue
            ids = {item.pk for item in extra}
            if name == 'additional_sellers' and side != 'dual':
                self.add_error(name, 'Use one list for single-side files.')
            elif selected & ids:
                self.add_error(name, 'Select each person only once on this file.')
            selected.update(ids)
        new_names = set()
        for field_name in ('new_additional_contacts', 'new_additional_sellers'):
            names = [' '.join(raw.split()) for raw in (cleaned.get(field_name) or '').splitlines()
                     if raw.strip()]
            cleaned[field_name] = names
            if not names:
                continue
            if field_name.endswith('sellers') and side != 'dual':
                self.add_error(field_name, 'Use one list for single-side files.')
                continue
            existing = self.fields['additional_contacts'].queryset
            for name in names:
                if len(name) > 150:
                    self.add_error(field_name, 'Enter a name up to 150 characters.')
                elif name.casefold() in new_names:
                    self.add_error(field_name, 'Add each new person only once.')
                elif cleaned.get('save_to_crm') and existing.filter(name__iexact=name).exists():
                    self.add_error(field_name, 'This name is in your CRM. Select the existing contact instead.')
                elif not cleaned.get('save_to_crm') and any(len(part) > 100 for part in name.rsplit(None, 1)):
                    self.add_error(field_name, 'Enter first and last names up to 100 characters each.')
                new_names.add(name.casefold())
        if not contact:
            cleaned['primary_crm_contact_role'] = ''
        role = cleaned.get('primary_crm_contact_role')
        if contact and role not in {'buyer', 'seller'}:
            self.add_error(
                'primary_crm_contact_role',
                'Choose whether this CRM contact is the Buyer or Seller.',
            )
        if contact and contact.agent_id != self.agent_profile.pk:
            self.add_error('primary_crm_contact', 'That CRM contact is not yours.')
        if contact and (
            contact.voided_at is not None or contact.archived_at is not None
        ):
            existing_id = (
                self.instance.primary_crm_contact_id if self.instance.pk else None
            )
            if contact.pk != existing_id:
                self.add_error(
                    'primary_crm_contact',
                    'Voided or deleted contacts cannot be selected for a new file.',
                )
        return cleaned

    def sync_contacts(self, file):
        from contacts.models import Contact, FileContact
        from core.models import AuditLog
        from crm.models import ContactFileLink, CrmContact

        links = file.crm_links.filter(
            contact__agent=self.agent_profile, contact__archived_at=None,
            contact__voided_at=None,
        )
        if file.primary_crm_contact_id:
            links.filter(contact_id=file.primary_crm_contact_id).delete()
        if not any(name in self.data for name in (
                'edit_contacts', 'additional_contacts', 'additional_sellers',
                'new_additional_contacts', 'new_additional_sellers')):
            return
        selected = {}
        for name, side in [('additional_contacts', 'buyer'), ('additional_sellers', 'seller')]:
            role = side if file.representation == 'dual' else file.representation
            for contact in self.cleaned_data[name]:
                selected[contact.pk] = role
            for new_name in self.cleaned_data['new_' + name]:
                if not self.cleaned_data['save_to_crm']:
                    first_name, *last = new_name.rsplit(None, 1)
                    person = Contact.objects.create(first_name=first_name, last_name=last[0] if last else '')
                    link = FileContact(file=file, contact=person, role=role)
                    link.apply_snapshot()
                    link.save()
                    AuditLog.record(self.agent_profile.user, 'Draft party attached', 'TransactionFile', file.pk, role)
                    continue
                person = CrmContact.objects.create(
                    agent=self.agent_profile, name=new_name, classification='customer',
                )
                AuditLog.record(self.agent_profile.user, 'CRM contact created', 'CrmContact',
                                person.pk, 'Added from an agent draft.')
                selected[person.pk] = role
        links.exclude(contact_id__in=selected).delete()
        for pk, role in selected.items():
            ContactFileLink.objects.update_or_create(
                file=file, contact_id=pk, defaults={'role': role},
            )

    def save(self, commit=True):
        file = super().save(commit=False)
        file.agent = self.agent_profile
        file.buyer_agent = self.agent_profile
        file.seller_agent = self.agent_profile
        file.dual_agent_mode = 'same'
        if commit:
            file.save()
        return file


class FileDetailsForm(forms.ModelForm):
    """Admin-only Details tab fields."""

    sale_price = forms.DecimalField(
        label='Sale Price', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    list_price = forms.DecimalField(
        label='List Price', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    expected_agent_payout = forms.DecimalField(
        label='Expected Agent Payout', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )

    class Meta:
        model = TransactionFile
        fields = [
            'sale_price', 'list_price', 'expected_agent_payout',
            'pending_date', 'close_date', 'payout_date', 'billing_pushed_on',
            'comments', 'commission_note', 'multiple_offers',
        ]
        labels = {
            'pending_date': 'Pending Date',
            'close_date': 'Close Date',
            'billing_pushed_on': 'Pushed to billing date',
        }
        widgets = {
            'comments': forms.Textarea(attrs={'class': 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none', 'rows': 4}),
            'commission_note': forms.Textarea(attrs={'class': 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none', 'rows': 3}),
            'pending_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'close_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'payout_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'billing_pushed_on': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'multiple_offers': forms.RadioSelect(attrs={'class': 'accent-accent'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            if self.instance.sale_price_cents is not None:
                self.fields['sale_price'].initial = from_cents(self.instance.sale_price_cents)
            if self.instance.list_price_cents is not None:
                self.fields['list_price'].initial = from_cents(self.instance.list_price_cents)
            if self.instance.expected_agent_payout_cents is not None:
                self.fields['expected_agent_payout'].initial = from_cents(
                    self.instance.expected_agent_payout_cents
                )

    def clean(self):
        cleaned = super().clean()
        pending_date = cleaned.get('pending_date')
        close_date = cleaned.get('close_date')
        if pending_date and close_date and close_date < pending_date:
            self.add_error(
                'close_date',
                'Close Date cannot be earlier than the Pending Date.',
            )
        if self.instance.pk and self.instance.is_payout_locked:
            new_payout_date = cleaned.get('payout_date')
            if new_payout_date != self.instance.payout_date:
                self.add_error(
                    'payout_date',
                    'The payout date is locked after a payout Push. Use an audited payout correction instead.',
                )
        self.instance.sale_price_cents = (
            to_cents(cleaned['sale_price']) if cleaned.get('sale_price') is not None else None
        )
        self.instance.list_price_cents = (
            to_cents(cleaned['list_price']) if cleaned.get('list_price') is not None else None
        )
        if 'expected_agent_payout' in self.changed_data or 'sale_price' in self.changed_data:
            self.instance.review_estimate_percent = None
        self.instance.expected_agent_payout_cents = (
            to_cents(cleaned['expected_agent_payout'])
            if cleaned.get('expected_agent_payout') is not None else None
        )
        if 'multiple_offers' not in self.data and self.instance.pk:
            self.instance.multiple_offers = self.instance.multiple_offers or ''
        elif cleaned.get('multiple_offers') not in {'', 'yes', 'no'}:
            self.instance.multiple_offers = ''
        return cleaned


class TrustBalanceRecordForm(forms.ModelForm):
    """Admin-only editable trust deposit record on the Details tab.

    The Balance amount is no longer entered here: it is derived from the
    billing draft. Only the dates stay editable so the deposit status is kept.
    """

    trust_balance = forms.DecimalField(
        label='Trust deposit', max_digits=14, decimal_places=2, required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )

    class Meta:
        model = TransactionFile
        fields = [
            'trust_balance', 'date_cheque_received', 'date_cheque_deposited',
            'balance_received_date', 'balance_deposited_date',
        ]
        labels = {
            'date_cheque_received': 'Trust date cheque received',
            'date_cheque_deposited': 'Trust date cheque deposited',
            'balance_received_date': 'Balance received date',
            'balance_deposited_date': 'Balance deposited date',
        }
        widgets = {
            'date_cheque_received': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'date_cheque_deposited': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'balance_received_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'balance_deposited_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.trust_balance_cents is not None:
            self.fields['trust_balance'].initial = from_cents(
                self.instance.trust_balance_cents
            )

    def clean(self):
        cleaned = super().clean()
        self.instance.trust_balance_cents = (
            to_cents(cleaned['trust_balance']) if cleaned.get('trust_balance') is not None else None
        )
        return cleaned


class TrustDepositForm(forms.ModelForm):
    """One trust entry: a cheque received, or an adjustment.

    The amount may be negative to record an adjustment, which then needs a
    reason so the trust history explains it. A deposit date is what makes an
    entry count towards Current Trust; there is no separate checkbox.
    """

    amount = forms.DecimalField(
        label='Amount', max_digits=14, decimal_places=2, required=False,
        help_text='For a negative adjustment, enter a reason below.',
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01'}),
    )

    class Meta:
        model = TrustDeposit
        fields = [
            'amount', 'payer', 'method', 'cheque_date', 'date_received',
            'date_deposited', 'reference', 'notes', 'scan',
        ]
        widgets = {
            'payer': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'placeholder': 'Enter payer name'}),
            'method': forms.Select(attrs={'class': SELECT, 'data-trust-method': 'true'}),
            'date_received': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'date_deposited': forms.DateInput(
                attrs={'class': DATE, 'type': 'date', 'data-trust-date-deposited': 'true'},
            ),
            'cheque_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-cheque-date': 'true'}),
            'reference': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'scan': forms.ClearableFileInput(attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png', 'data-cheque-scan': 'true'}),
        }
        labels = {
            'date_received': 'Date received',
            'date_deposited': 'Date deposited',
            'cheque_date': 'Cheque date',
            'reference': 'Cheque number / reference',
            'notes': 'Description',
            'scan': 'Cheque photo or PDF',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.amount_cents is not None:
            self.fields['amount'].initial = from_cents(self.instance.amount_cents)
        routine = [('cheque', 'Cheque'), ('bank_draft', 'Bank Draft'), ('e_transfer', 'E-transfer')]
        legacy = getattr(self.instance, 'method', '')
        if legacy and legacy not in {'cheque', 'bank_draft', 'e_transfer'}:
            routine.append((legacy, 'Historical: ' + dict(TrustDeposit.METHOD_CHOICES).get(legacy, legacy)))
        self.fields['method'].choices = routine
        self.fields['date_deposited'].help_text = (
            'For negative adjustments, enter the transaction date here.'
        )
        self.fields['notes'].help_text = ''
        self.fields['reference'].help_text = ''
        if self.is_bound and self.data.get('method') == 'e_transfer' and 'reference' not in self.data:
            if self.instance.pk and self.instance.method == 'e_transfer':
                self.fields['reference'].disabled = True
        for legacy_field in ('date_cleared', 'receipt_no', 'receipt_sent_offeror_on',
                             'receipt_sent_offeree_on', 'migrated'):
            if legacy_field in self.fields:
                self.fields.pop(legacy_field)
        if self.instance.pk and self.instance.scan:
            self.fields['remove_scan'] = forms.BooleanField(
                label='Remove saved cheque photo / PDF', required=False,
                widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
            )

    def clean_scan(self):
        return clean_trust_scan(self.cleaned_data.get('scan'))

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('method'):
            cleaned['method'] = 'cheque'
        amount = cleaned.get('amount')
        if amount is None and 'amount' not in self.errors:
            self.add_error('amount', 'Enter the amount.')
        elif amount == 0:
            self.add_error('amount', 'The amount cannot be zero.')
        if amount is not None and amount < 0 and not (cleaned.get('notes') or '').strip():
            self.add_error(
                'notes', 'Give a reason for the adjustment so the history explains it.',
            )
        received = cleaned.get('date_received')
        deposited = cleaned.get('date_deposited')
        cleared = cleaned.get('date_cleared')
        cheque_date = cleaned.get('cheque_date')
        if (cleaned.get('method') or 'cheque') != 'cheque':
            cleaned['cheque_date'] = None
            cheque_date = None
        today = timezone.localdate()
        if received and received > today:
            self.add_error('date_received', 'Date received cannot be in the future.')
        if deposited and deposited > today:
            self.add_error('date_deposited', 'Deposit date cannot be in the future.')
        if cleared and cleared > today:
            self.add_error('date_cleared', 'Date cleared cannot be in the future.')
        if received and deposited and deposited < received:
            self.add_error('date_deposited', 'Date deposited cannot be earlier than date received.')
        if cleared and not deposited:
            self.add_error('date_cleared', 'Enter the deposit date before a clearance date.')
        if cleared and deposited and cleared < deposited:
            self.add_error('date_cleared', 'Date cleared cannot be earlier than date deposited.')
        if cheque_date and received and deposited and cheque_date > received \
                and deposited < cheque_date:
            self.add_error(
                'date_deposited',
                'A post-dated cheque must remain pending until its cheque date or later.',
            )
        if amount is not None and amount > 0 and deposited:
            if not (cleaned.get('method') or '').strip():
                self.add_error('method', 'Choose an approved trust payment method.')
            if not (cleaned.get('payer') or '').strip():
                self.add_error('payer', 'Enter the payer for the trust deposit.')
            if not received:
                self.add_error('date_received', 'Enter the date the payment was received.')
            has_scan = bool(cleaned.get('scan') and not cleaned.get('remove_scan'))
            method = cleaned.get('method') or 'cheque'
            if (method == 'cheque' and not (cleaned.get('reference') or '').strip()
                    and not has_scan and 'scan' not in self.errors):
                self.add_error('reference', 'Enter the cheque number or transaction reference, attach a scan, or use another method.')
            if is_late_deposit_values(received, deposited) and not (cleaned.get('notes') or '').strip():
                self.add_error('notes', 'A late deposit needs a note or explanation before saving.')
        return cleaned

    def save(self, commit=True):
        record = super().save(commit=False)
        amount = self.cleaned_data.get('amount')
        record.amount_cents = to_cents(amount) if amount is not None else None
        if not record.method:
            record.method = 'cheque'
        if commit:
            record.save()
        return record


class PostedDepositForm(TrustDepositForm):
    """Validate a proposed correction without saving over the posted receipt."""

    def __init__(self, data=None, files=None, *, deposit):
        self.deposit = deposit
        # Older amount/copy-only forms omit the receipt details entirely.
        if data is not None and 'method' not in data:
            data = data.copy()
            for name in ('payer', 'method', 'cheque_date', 'date_received',
                         'date_deposited', 'reference', 'notes'):
                data.setdefault(name, str(getattr(deposit, name) or ''))
        super().__init__(data, files, instance=deposit)
        self.fields['amount'].help_text = ''
        self.fields['date_deposited'].help_text = ''
        self.fields['scan'].label = 'Photo or PDF'
        self.fields['scan'].widget = forms.FileInput(attrs=self.fields['scan'].widget.attrs)
        if 'remove_scan' in self.fields:
            self.fields['remove_scan'].label = 'Remove saved photo or PDF'

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if amount is not None and amount < 0:
            raise ValidationError('Enter a positive deposit amount.')
        return amount

    def clean_scan(self):
        if 'scan' not in self.files:
            return self.cleaned_data.get('scan')
        return super().clean_scan()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('remove_scan') and 'scan' in self.files:
            self.add_error('scan', 'Choose either a replacement or removal.')
        return cleaned


class TrustBalancePaymentForm(forms.ModelForm):
    """An additional amount received, entered by the administrator.

    The amount may be negative to record an adjustment, which then needs a
    reason. A deposit date is what makes an entry count towards Current Trust.
    """

    amount = forms.DecimalField(
        label='Amount', max_digits=14, decimal_places=2, required=False,
        help_text='For a negative adjustment, enter a reason below.',
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01'}),
    )

    class Meta:
        model = TrustBalancePayment
        fields = [
            'amount', 'received_from', 'payer', 'source_type', 'method',
            'cheque_date', 'date_received', 'date_deposited', 'reference',
            'notes', 'scan',
        ]
        widgets = {
            'received_from': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'placeholder': 'Enter payer or issuer name'}),
            'payer': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'source_type': forms.Select(attrs={'class': SELECT}),
            'method': forms.Select(attrs={'class': SELECT, 'data-trust-method': 'true'}),
            'date_received': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'date_deposited': forms.DateInput(
                attrs={'class': DATE, 'type': 'date', 'data-trust-date-deposited': 'true'},
            ),
            'cheque_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-cheque-date': 'true'}),
            'reference': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'scan': forms.ClearableFileInput(attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png', 'data-cheque-scan': 'true'}),
        }
        labels = {
            'received_from': 'Received from (payer / issuer)',
            'source_type': 'Source type',
            'date_received': 'Date received',
            'date_deposited': 'Date deposited',
            'cheque_date': 'Cheque date',
            'reference': 'Cheque number / reference (optional)',
            'notes': 'Description',
            'scan': 'Cheque photo or PDF',
        }

    def __init__(self, *args, **kwargs):
        transaction_file = kwargs.pop('transaction_file', None)
        super().__init__(*args, **kwargs)
        from transactions.services import resale_settlement
        self.resale = transaction_file is not None and resale_settlement(transaction_file)
        if self.instance.planned_received:
            self.initial['date_received'] = self.instance.planned_received
        if self.instance.planned_deposit:
            self.initial['date_deposited'] = self.instance.planned_deposit
        if transaction_file is not None and not self.instance.pk:
            from transactions.services import WORKFLOW_BUYER_NEW_HOME, transaction_workflow
            if transaction_workflow(transaction_file) == WORKFLOW_BUYER_NEW_HOME:
                if not self.is_bound:
                    self.initial.setdefault('source_type', 'builder')
        if self.instance.pk and self.instance.amount_cents is not None:
            self.fields['amount'].initial = from_cents(self.instance.amount_cents)
        if self.instance.pk and not self.initial.get('received_from'):
            self.initial['received_from'] = self.instance.received_from or self.instance.payer
        routine = [('cheque', 'Cheque'), ('bank_draft', 'Bank Draft'), ('e_transfer', 'E-transfer')]
        legacy = getattr(self.instance, 'method', '')
        if legacy and legacy not in {'cheque', 'bank_draft', 'e_transfer'}:
            routine.append((legacy, 'Historical: ' + dict(TrustDeposit.METHOD_CHOICES).get(legacy, legacy)))
        self.fields['method'].choices = routine
        self.fields['payer'].required = False
        self.fields['payer'].widget = forms.HiddenInput()
        self.fields['source_type'].required = False
        self.fields['date_deposited'].help_text = (
            'For negative adjustments, enter the transaction date here.'
        )
        self.fields['notes'].help_text = ''
        for legacy_field in ('date_cleared', 'receipt_no', 'receipt_sent_offeror_on',
                             'receipt_sent_offeree_on', 'migrated'):
            if legacy_field in self.fields:
                self.fields.pop(legacy_field)
        if self.instance.pk and self.instance.scan:
            self.fields['remove_scan'] = forms.BooleanField(
                label='Remove saved cheque photo / PDF', required=False,
                widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
            )

    def clean_scan(self):
        return clean_trust_scan(self.cleaned_data.get('scan'))

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('method'):
            cleaned['method'] = 'cheque'
        amount = cleaned.get('amount')
        if amount is None:
            self.add_error('amount', 'Enter the amount.')
        elif amount == 0:
            self.add_error('amount', 'The amount cannot be zero.')
        if amount is not None and amount < 0 and not (cleaned.get('notes') or '').strip():
            self.add_error(
                'notes', 'Give a reason for the adjustment so the history explains it.',
            )
        received = cleaned.get('date_received')
        deposited = cleaned.get('date_deposited')
        cleared = cleaned.get('date_cleared')
        cheque_date = cleaned.get('cheque_date')
        if (cleaned.get('method') or 'cheque') != 'cheque':
            cleaned['cheque_date'] = None
            cheque_date = None
        today = timezone.localdate()
        self.instance.planned_received = self.instance.planned_deposit = None
        if self.resale and amount and amount > 0 and cleaned['method'] == 'cheque':
            if received and deposited and deposited < received:
                self.add_error('date_deposited', 'Date deposited cannot be earlier than date received.')
            if received and received > today:
                self.instance.planned_received = received
                received = cleaned['date_received'] = None
            if deposited and (deposited > today or (cheque_date and deposited < cheque_date)):
                self.instance.planned_deposit = max(deposited, cheque_date or deposited)
                deposited = cleaned['date_deposited'] = None
        if received and received > today:
            self.add_error('date_received', 'Date received cannot be in the future.')
        if deposited and deposited > today:
            self.add_error('date_deposited', 'Deposit date cannot be in the future.')
        if cleared and cleared > today:
            self.add_error('date_cleared', 'Date cleared cannot be in the future.')
        if received and deposited and deposited < received:
            self.add_error('date_deposited', 'Date deposited cannot be earlier than date received.')
        if cleared and not deposited:
            self.add_error('date_cleared', 'Enter the deposit date before a clearance date.')
        if cleared and deposited and cleared < deposited:
            self.add_error('date_cleared', 'Date cleared cannot be earlier than date deposited.')
        if cheque_date and received and deposited and cheque_date > received \
                and deposited < cheque_date:
            self.add_error(
                'date_deposited',
                'A post-dated cheque must remain pending until its cheque date or later.',
            )
        received_from = (cleaned.get('received_from') or cleaned.get('payer') or '').strip()
        if received_from:
            cleaned['received_from'] = received_from
            cleaned['payer'] = received_from
        if amount is not None and amount > 0 and deposited:
            if not (cleaned.get('method') or '').strip():
                self.add_error('method', 'Choose an approved trust payment method.')
            if not received_from:
                self.add_error('received_from', 'Enter the payer / issuer who sent the money.')
            if not received:
                self.add_error('date_received', 'Enter the date the payment was received.')
        return cleaned

    def save(self, commit=True):
        record = super().save(commit=False)
        amount = self.cleaned_data.get('amount')
        record.amount_cents = to_cents(amount) if amount is not None else None
        if not record.method:
            record.method = 'cheque'
        if commit:
            record.save()
        return record


class TrustPayoutForm(forms.ModelForm):
    """A confirmed payment out of the file's trust money.

    The amount is the actual amount paid, entered by an administrator. A paid
    date and a non-zero amount are what make the payout count, and it always
    reduces the trust balance (a debit).
    """

    amount = forms.DecimalField(
        label='Amount', max_digits=14, decimal_places=2, required=False,
        help_text='The actual amount paid out of trust.',
        widget=forms.TextInput(attrs={'class': INPUT, 'inputmode': 'decimal'}),
    )

    class Meta:
        model = TrustPayout
        fields = [
            'amount', 'paid_to', 'method', 'date_paid', 'cheque_date',
            'date_cleared', 'reference', 'notes', 'scan',
            'refund_recipient_type', 'instruction_date',
        ]
        widgets = {
            'paid_to': forms.TextInput(attrs={'class': INPUT}),
            'method': forms.Select(attrs={'class': SELECT}),
            'date_paid': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'cheque_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'date_cleared': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'reference': forms.TextInput(attrs={'class': INPUT}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'scan': forms.ClearableFileInput(attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png'}),
            'migrated': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'refund_recipient_type': forms.Select(attrs={'class': SELECT}),
            'instruction_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
        }
        labels = {
            'date_paid': 'Date paid',
            'cheque_date': 'Cheque date',
            'notes': 'Reason / description',
            'migrated': 'Migrated / Historical Transaction',
            'refund_recipient_type': 'Refund recipient authority',
            'instruction_date': 'Written instruction date',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and self.instance.amount_cents is not None:
            self.fields['amount'].initial = from_cents(self.instance.amount_cents)
        allowed_methods = [
            ('cheque', 'Cheque'),
            ('e_transfer', 'E-transfer'),
            ('direct_transfer', 'Direct deposit'),
        ]
        if self.instance.pk and self.instance.method in {'wire_transfer', 'eft', 'money_order', 'other'}:
            allowed_methods.append((
                self.instance.method,
                'Historical: ' + self.instance.get_method_display(),
            ))
        self.fields['method'].choices = allowed_methods
        self.fields['refund_recipient_type'].required = False
        self.fields['instruction_date'].required = False
        self.fields['refund_recipient_type'].choices = [
            ('', 'Not applicable'),
            ('original_depositor', 'Original depositor'),
            ('purchaser', 'Verified purchaser'),
            ('seller_lawyer', "Seller's lawyer"),
        ]
        self.fields['notes'].help_text = ''

    def configure_deposit_transfer(self):
        method = self['method'].value() or 'cheque'
        self.fields['date_paid'].required = True
        if method == 'e_transfer':
            self.fields['cheque_date'].disabled = True
            self.initial['cheque_date'] = None
            self.fields['date_paid'].label = 'Date sent'
            self.fields['date_cleared'].label = 'Date transferred'
            self.fields['reference'].label = 'Transfer reference'
            self.fields['date_paid'].error_messages['required'] = 'Enter the date sent.'
        else:
            cheque = method == 'cheque'
            self.fields['date_paid'].label = 'Cheque transfer date' if cheque else 'Transfer date'
            self.fields['date_cleared'].label = 'Cheque cleared date' if cheque else 'Date cleared'
            self.fields['reference'].label = 'Cheque number / reference'

    def clean_scan(self):
        return clean_trust_scan(self.cleaned_data.get('scan'))

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('method'):
            cleaned['method'] = 'cheque'
        amount = cleaned.get('amount')
        if amount is None:
            self.add_error('amount', 'Enter the amount.')
        elif amount <= 0:
            self.add_error(
                'amount',
                'The payout amount must be greater than zero. Record a negative '
                'amount as an adjustment instead.',
            )
        if self.data.get('bank_dates') == '1' and not self.fields['date_paid'].required:
            cheque = cleaned['method'] == 'cheque'
            field = 'cheque_date' if cheque else 'date_cleared'
            if not cheque:
                cleaned['cheque_date'] = None
            cleaned['date_paid'] = cleaned.get(field)
            if not cleaned['date_paid']:
                self.add_error(field, 'Enter the cheque date.' if cheque else 'Enter the bank clearance date.')
            elif cheque and cleaned['date_paid'] > timezone.localdate():
                self.add_error(field, 'Cheque date cannot be in the future.')
        date_paid = cleaned.get('date_paid')
        date_cleared = cleaned.get('date_cleared')
        today = timezone.localdate()
        electronic = self.fields['cheque_date'].disabled
        if date_paid and date_paid > today:
            self.add_error('date_paid', 'Date sent cannot be in the future.' if electronic
                           else 'Payment issue date cannot be in the future.')
        if date_cleared and date_cleared > today:
            self.add_error('date_cleared', 'Date transferred cannot be in the future.' if electronic
                           else 'Date cleared cannot be in the future.')
        if date_paid and date_cleared and date_cleared < date_paid:
            self.add_error('date_cleared', 'Date transferred cannot be earlier than date sent.' if electronic
                           else 'Date cleared cannot be earlier than the payment issue date.')
        if date_paid and not cleaned.get('migrated'):
            if not (cleaned.get('method') or '').strip():
                self.add_error('method', 'Choose an approved payment method.')
            if not (cleaned.get('reference') or '').strip():
                self.add_error('reference', 'Enter the cheque or electronic transfer reference.')
        return cleaned

    def save(self, commit=True):
        record = super().save(commit=False)
        amount = self.cleaned_data.get('amount')
        record.amount_cents = to_cents(amount) if amount is not None else None
        if not record.method:
            record.method = 'cheque'
        if commit:
            record.save()
        return record


class CommissionPayoutPaymentForm(TrustPayoutForm):
    """One typed outgoing payment in the commission payout workflow.

    The payment type (outside brokerage, seller's lawyer, brokerage transfer)
    is chosen by the workflow, not the administrator, so it is passed in by the
    view. The amount, payee and date are always entered by the administrator and
    the view posts exactly one trust debit through the service layer.
    """

    def __init__(self, *args, payment_type='other', **kwargs):
        self.payment_type = payment_type
        super().__init__(*args, **kwargs)
        if payment_type in {'outside_brokerage', 'seller_lawyer'}:
            self.fields['date_cleared'].label = 'Recipient deposit confirmed on'
            self.fields['date_cleared'].help_text = 'Leave blank until confirmed in bank records.'

    def save(self, commit=True):
        record = super().save(commit=False)
        record.payment_type = self.payment_type
        if commit:
            record.save()
        return record


class OutsideBrokerageForm(forms.ModelForm):
    """Record only: never posts a trust debit until the workflow is defined."""

    amount = forms.DecimalField(
        label='Amount payable', max_digits=14, decimal_places=2, required=False,
        help_text='Leave blank if not entered. Enter 0 only when no payment is required.',
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    brokerage_contact = forms.ModelChoiceField(
        queryset=Contact.objects.none(), required=False,
        label='Outside brokerage contact',
        empty_label='No saved contact',
        widget=forms.Select(attrs={'class': SELECT}),
    )

    class Meta:
        model = OutsideBrokeragePayment
        fields = [
            'brokerage_contact', 'brokerage_name', 'amount', 'cheque_date',
            'cheque_date_sent', 'cheque_date_deposited', 'reference', 'status', 'notes',
        ]
        widgets = {
            'brokerage_name': forms.TextInput(attrs={'class': INPUT}),
            'cheque_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'cheque_date_sent': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'cheque_date_deposited': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'reference': forms.TextInput(attrs={'class': INPUT}),
            'status': forms.Select(attrs={'class': SELECT}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
        }

    def __init__(self, *args, transaction_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        if transaction_file is not None:
            contact_ids = FileContact.objects.filter(
                file=transaction_file,
            ).values_list('contact_id', flat=True)
            self.fields['brokerage_contact'].queryset = Contact.objects.filter(
                pk__in=contact_ids,
            ).order_by('company', 'last_name', 'first_name', 'pk')
        if self.instance.pk and self.instance.amount_cents is not None:
            self.fields['amount'].initial = from_cents(self.instance.amount_cents)

    def clean(self):
        cleaned = super().clean()
        amount = cleaned.get('amount')
        if amount is not None and amount < 0:
            self.add_error('amount', 'The amount cannot be negative.')
        sent = cleaned.get('cheque_date_sent')
        deposited = cleaned.get('cheque_date_deposited')
        if sent and deposited and deposited < sent:
            self.add_error(
                'cheque_date_deposited',
                'The cheque deposit date cannot be earlier than the date sent.',
            )
        return cleaned

    def save(self, commit=True):
        record = super().save(commit=False)
        amount = self.cleaned_data.get('amount')
        record.amount_cents = to_cents(amount) if amount is not None else None
        if commit:
            record.save()
        return record


# -- transaction workspace ------------------------------------------------
class TaskTemplateForm(forms.ModelForm):
    class Meta:
        model = TaskTemplate
        fields = ['name', 'description', 'is_active', 'availability', 'regions', 'offices']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'description': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'is_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'availability': forms.Select(attrs={'class': SELECT}),
            'regions': forms.SelectMultiple(attrs={'class': SELECT, 'size': '5'}),
            'offices': forms.SelectMultiple(attrs={'class': SELECT, 'size': '5'}),
        }
        labels = {
            'availability': 'Available to',
            'regions': 'Selected regions',
            'offices': 'Selected offices',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from company.models import Office, Region
        self.fields['regions'].queryset = Region.objects.filter(is_active=True)
        self.fields['offices'].queryset = Office.objects.filter(is_active=True)
        for name in ('regions', 'offices'):
            self.fields[name].required = False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('availability') == 'regions' and not cleaned.get('regions'):
            self.add_error('regions', 'Choose at least one region.')
        if cleaned.get('availability') == 'offices' and not cleaned.get('offices'):
            self.add_error('offices', 'Choose at least one office.')
        return cleaned


class TaskTemplateItemForm(forms.ModelForm):
    class Meta:
        model = TaskTemplateItem
        fields = [
            'name', 'description', 'is_required', 'requires_review',
            'due_offset_days', 'assigned_role', 'document_type',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'description': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'is_required': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'requires_review': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'due_offset_days': forms.NumberInput(attrs={'class': INPUT, 'min': '0'}),
            'assigned_role': forms.Select(attrs={'class': SELECT}),
            'document_type': forms.TextInput(attrs={'class': INPUT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from company.models import Role
        self.fields['assigned_role'].queryset = Role.objects.filter(is_active=True)
        self.fields['assigned_role'].required = False
        self.fields['due_offset_days'].required = False


class ApplyTemplateForm(forms.Form):
    template = forms.ModelChoiceField(
        queryset=TaskTemplate.objects.none(), empty_label='Choose a task template',
        label='Task template',
        widget=forms.Select(attrs={'class': SELECT}),
    )

    def __init__(self, *args, transaction_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        if transaction_file is not None:
            templates = TaskTemplate.objects.filter(is_active=True).prefetch_related(
                'regions', 'offices',
            )
            allowed = [item.pk for item in templates if item.is_available_for(transaction_file)]
            self.fields['template'].queryset = TaskTemplate.objects.filter(pk__in=allowed)


class WorkspaceTaskCreateForm(forms.Form):
    name = forms.CharField(label='Task name', max_length=150)
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}))
    is_required = forms.BooleanField(required=False, initial=True)
    requires_review = forms.BooleanField(required=False)
    due_date = forms.DateField(required=False)
    assigned_role = forms.ModelChoiceField(
        queryset=Role.objects.none(), required=False, empty_label='No role',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['assigned_role'].queryset = Role.objects.filter(is_active=True)
        for name in ('name', 'description', 'due_date'):
            self.fields[name].widget.attrs.setdefault('class', INPUT if name != 'description' else TEXTAREA)
        self.fields['due_date'].widget.input_type = 'date'
        self.fields['assigned_role'].widget.attrs['class'] = SELECT


class WorkspaceTaskActionForm(forms.Form):
    ACTION_CHOICES = [
        ('save', 'Save assignment'),
        ('complete', 'Mark complete / send for review'),
        ('approve', 'Approve review'),
        ('reopen', 'Reopen'),
    ]

    action = forms.ChoiceField(choices=ACTION_CHOICES)
    assigned_user = forms.ModelChoiceField(
        queryset=User.objects.none(), required=False, empty_label='No person assigned',
    )
    due_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    document = forms.ModelChoiceField(
        queryset=WorkspaceDocument.objects.none(), required=False, empty_label='No document',
    )

    def __init__(self, *args, transaction_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['assigned_user'].queryset = User.objects.filter(
            is_active=True,
        ).order_by('email')
        if transaction_file is not None:
            self.fields['document'].queryset = WorkspaceDocument.objects.filter(
                file=transaction_file,
            )
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', INPUT)


class WorkspaceDocumentForm(forms.ModelForm):
    class Meta:
        model = WorkspaceDocument
        fields = ['name', 'document_type', 'uploaded_file']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'document_type': forms.TextInput(attrs={'class': INPUT}),
            'uploaded_file': forms.ClearableFileInput(attrs={'class': INPUT, 'accept': '.pdf,.jpg,.jpeg,.png,.doc,.docx'}),
        }
        labels = {'uploaded_file': 'Document file'}


class WorkspaceParticipantForm(forms.Form):
    role = forms.CharField(
        max_length=80,
        help_text='For example Buyer, Seller, Lawyer, Buyer agent, Seller agent.',
    )
    user = forms.ModelChoiceField(
        queryset=User.objects.none(), required=False, empty_label='No existing agent',
        label='Existing agent account',
    )
    contact = forms.ModelChoiceField(
        queryset=Contact.objects.none(), required=False, empty_label='No saved contact',
    )
    name = forms.CharField(required=False, max_length=150, label='External name')
    email = forms.EmailField(required=False, label='External email')

    def __init__(self, *args, transaction_file=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['user'].queryset = User.objects.filter(
            role='agent', is_active=True,
        ).order_by('email')
        if transaction_file is not None:
            self.fields['contact'].queryset = Contact.objects.filter(
                file_links__file=transaction_file,
            ).distinct().order_by('company', 'last_name', 'first_name', 'pk')
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', INPUT)

    def clean(self):
        cleaned = super().clean()
        if not (cleaned.get('user') or cleaned.get('contact') or cleaned.get('name')):
            self.add_error('name', 'Choose an existing agent or contact, or enter an external name.')
        return cleaned


class TrustFileProfileForm(forms.ModelForm):
    """Admin-only trust file header/status fields (draft module extension)."""

    deal_type = forms.ChoiceField(
        required=False, choices=[], widget=forms.Select(attrs={'class': SELECT}),
    )

    class Meta:
        model = TrustFileProfile
        fields = [
            'side', 'deal_type', 'status', 'condition_status',
            'acceptance_date', 'buyer_lawyer', 'seller_lawyer',
            'other_brokerage', 'initial_deposit_held_by_builder',
            'builder_deposit_reference', 'hold_reason',
            'collapse_date', 'collapse_reason', 'collapse_confirmed',
            'collapse_document',
        ]
        widgets = {
            'side': forms.Select(attrs={'class': SELECT}),
            'deal_type': forms.Select(attrs={'class': SELECT}),
            'status': forms.Select(attrs={'class': SELECT}),
            'condition_status': forms.Select(attrs={'class': SELECT}),
            'acceptance_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'buyer_lawyer': forms.TextInput(attrs={'class': INPUT}),
            'seller_lawyer': forms.TextInput(attrs={'class': INPUT}),
            'other_brokerage': forms.TextInput(attrs={'class': INPUT}),
            'builder_deposit_reference': forms.TextInput(attrs={'class': INPUT}),
            'hold_reason': forms.TextInput(attrs={'class': INPUT}),
            'collapse_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'collapse_reason': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'collapse_confirmed': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'collapse_document': forms.ClearableFileInput(
                attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png'},
            ),
        }
        labels = {
            'builder_deposit_reference': 'Builder-held deposit details / reference',
            'collapse_date': 'Cancellation / collapse date',
            'collapse_reason': 'Collapse reason',
            'collapse_confirmed': 'Confirmed conditions were not satisfied',
            'collapse_document': 'Condition-not-satisfied form or confirmation email',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        existing_deal_type = (
            self.instance.deal_type if self.instance and self.instance.pk else ''
        )
        self.fields['deal_type'].choices = deal_type_form_choices(
            include_office_only=True, existing_key=existing_deal_type,
        )
        if not existing_deal_type:
            default_key = default_deal_type_key()
            available_keys = {key for key, _ in self.fields['deal_type'].choices}
            self.fields['deal_type'].initial = default_key if default_key in available_keys else ''

    def clean_collapse_document(self):
        return clean_trust_scan(self.cleaned_data.get('collapse_document'))

    def clean(self):
        cleaned = super().clean()
        side = cleaned.get('side')
        deal_type = cleaned.get('deal_type')
        if not deal_type:
            deal_type = (
                self.instance.deal_type if self.instance and self.instance.pk
                else default_deal_type_key()
            )
            cleaned['deal_type'] = deal_type
        status = cleaned.get('status')
        hold_reason = (cleaned.get('hold_reason') or '').strip()
        if deal_type == 'shay_homes' and side == 'buyer':
            self.add_error(
                'deal_type',
                'Shay Homes is only available for Seller or Dual representation.',
            )
        if deal_type == 'shay_homes' and side in {'seller', 'dual'}:
            cleaned['initial_deposit_held_by_builder'] = True
        if status == 'closed' and self.instance.pk and self.instance.file_id:
            from transactions.services import trust_current_balance_cents
            from transactions.trust_workflow import (
                financial_shortfall_state, trust_close_balance_message,
            )
            balance = trust_current_balance_cents(self.instance.file)
            if self.instance.status == 'on_hold':
                self.add_error(
                    'status',
                    'This trust file is on hold. Release the hold with a documented '
                    'reason before closing.',
                )
            shortfall = financial_shortfall_state(self.instance.file)
            if shortfall['shortfall_cents'] > 0:
                self.add_error(
                    'status',
                    'This trust file cannot close while a financial shortfall of '
                    f'{format_cad_cents(shortfall["shortfall_cents"])} remains.',
                )
            if balance != 0:
                self.add_error('status', trust_close_balance_message(balance))
        if status == 'on_hold' and not hold_reason:
            self.add_error('hold_reason', 'A reason is required to place a trust file on hold.')
        if (
            self.instance.pk and self.instance.status == 'on_hold'
            and status == 'open'
        ):
            from transactions.trust_workflow import financial_shortfall_state
            shortfall = financial_shortfall_state(self.instance.file)
            if shortfall['shortfall_cents'] > 0:
                self.add_error(
                    'status',
                    'This trust hold cannot be released while a financial shortfall of '
                    f'{format_cad_cents(shortfall["shortfall_cents"])} remains.',
                )
            if not hold_reason:
                self.add_error('hold_reason', 'A reason is required to release a trust hold.')
        if cleaned.get('condition_status') == 'collapsed':
            collapse_date = cleaned.get('collapse_date')
            today = timezone.localdate()
            if collapse_date is None:
                self.add_error('collapse_date', 'Enter the cancellation or collapse date.')
            elif collapse_date > today:
                self.add_error('collapse_date', 'The collapse date cannot be in the future.')
            if not (cleaned.get('collapse_reason') or '').strip():
                self.add_error('collapse_reason', 'Enter the reason the conditions were not satisfied.')
            if not cleaned.get('collapse_confirmed'):
                self.add_error(
                    'collapse_confirmed',
                    'Confirm that the conditions were not satisfied.',
                )
            has_document = bool(cleaned.get('collapse_document')) or bool(
                self.instance.pk and self.instance.collapse_document
            )
            if not has_document:
                self.add_error(
                    'collapse_document',
                    'Upload the condition-not-satisfied form or supporting confirmation email.',
                )
        return cleaned


class NonTrustReceiptForm(forms.ModelForm):
    """Commission received directly into brokerage chequing (never trust)."""

    amount = forms.DecimalField(
        label='Amount', max_digits=14, decimal_places=2, required=True, min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0.01'}),
    )
    payment_method = forms.ChoiceField(
        label='Payment method',
        required=True,
        choices=[('', 'Select payment method')] + list(TrustDeposit.METHOD_CHOICES),
        error_messages={'required': 'Choose the payment method or confirmation type.'},
        widget=forms.Select(attrs={'class': SELECT}),
    )

    class Meta:
        model = NonTrustReceipt
        fields = [
            'source', 'amount', 'received_on', 'received_time', 'cheque_date', 'deposited_on', 'payer', 'payment_method',
            'reference', 'notes', 'scan',
        ]
        widgets = {
            'source': forms.Select(attrs={'class': SELECT}),
            'received_time': forms.TimeInput(format='%H:%M', attrs={'class': INPUT, 'type': 'time'}),
            'received_on': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'cheque_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'deposited_on': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'payer': forms.TextInput(attrs={'class': INPUT}),
            'payment_method': forms.Select(attrs={'class': SELECT}),
            'reference': forms.TextInput(attrs={'class': INPUT}),
            'notes': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
            'scan': forms.ClearableFileInput(attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png'}),
        }
        labels = {
            'source': 'Receipt type',
            'received_on': 'Received date',
            'received_time': 'Received time (optional)',
            'deposited_on': 'Date deposited (optional)',
            'cheque_date': 'Cheque date (optional)',
            'payer': 'Payer',
            'payment_method': 'Payment method',
            'reference': 'Cheque / transfer reference',
            'scan': 'Supporting attachment',
        }

    def __init__(self, *args, receipt=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.receipt = receipt
        if receipt:
            for name in ('source', 'payer', 'payment_method', 'reference', 'notes', 'scan'):
                del self.fields[name]
            self.initial['amount'] = from_cents(receipt.amount_cents)
            for name in ('received_on', 'received_time', 'cheque_date', 'deposited_on'):
                self.initial[name] = getattr(receipt, name)
            if receipt.payment_method != 'cheque':
                del self.fields['cheque_date']
            return
        self.fields['payment_method'].widget.attrs['data-trust-method'] = '1'
        self.fields['source'].choices = [
            ('buyer_commission', 'Commission received into chequing'),
            ('other', 'Other non-trust receipt'),
        ]

    def clean_scan(self):
        return clean_trust_scan(self.cleaned_data.get('scan'))

    def clean_received_on(self):
        value = self.cleaned_data.get('received_on')
        if value and value > timezone.localdate():
            raise ValidationError('Received date cannot be in the future.')
        return value

    def clean(self):
        cleaned = super().clean()
        now = timezone.localtime()
        if (cleaned.get('received_on') == now.date() and cleaned.get('received_time')
                and cleaned['received_time'] > now.time()):
            self.add_error('received_time', 'Received time cannot be in the future.')
        method = self.receipt.payment_method if self.receipt else cleaned.get('payment_method')
        if method != 'cheque':
            cleaned['cheque_date'] = None
        elif cleaned.get('cheque_date') and cleaned['cheque_date'] > timezone.localdate():
            self.add_error('cheque_date', 'Record a post-dated cheque once it has been deposited into chequing.')
        deposited = cleaned.get('deposited_on')
        if deposited:
            if deposited > timezone.localdate():
                self.add_error('deposited_on', 'Deposit date cannot be in the future.')
            elif any(day and deposited < day for day in (cleaned.get('received_on'), cleaned.get('cheque_date'))):
                self.add_error('deposited_on', 'Deposit date cannot precede receipt or the cheque date.')
        if self.receipt:
            return cleaned
        if not (cleaned.get('payer') or '').strip():
            self.add_error('payer', 'Enter the payer for the commission received.')
        if not (cleaned.get('payment_method') or '').strip():
            self.add_error('payment_method', 'Choose the payment method or confirmation type.')
        if not (cleaned.get('reference') or '').strip():
            self.add_error('reference', 'Enter the cheque or transfer reference.')
        return cleaned


class FileConditionForm(forms.ModelForm):
    """Add/update an individual file condition row (supports multiple rows)."""

    class Meta:
        model = FileCondition
        fields = ['condition_type', 'custom_label', 'deadline', 'extended_to', 'actual_removal_date', 'notes']
        widgets = {
            'condition_type': forms.Select(attrs={'class': SELECT}),
            'custom_label': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
            'deadline': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'extended_to': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'actual_removal_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
            'notes': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
        }
        labels = {
            'custom_label': 'Other condition name / custom text',
            'deadline': 'Condition satisfaction deadline',
            'actual_removal_date': 'Actual removal date',
        }

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('condition_type') == 'other' and not (cleaned.get('custom_label') or '').strip():
            self.add_error('custom_label', 'Enter the custom condition name when type is Other.')
        extension = cleaned.get('extended_to')
        if extension and cleaned.get('deadline') and extension <= cleaned['deadline']:
            self.add_error('extended_to', 'Choose a date after the original deadline.')
        removed = cleaned.get('actual_removal_date')
        if removed and removed > timezone.localdate():
            self.add_error('actual_removal_date', 'Actual removal date cannot be in the future. '
                           'For an extension, enter Extended to and leave Actual removal blank.')
        return cleaned


class ListingRenewalForm(forms.Form):
    listing_expiry = forms.DateField(
        label='New listing expiry', widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
    )

    def clean_listing_expiry(self):
        expiry = self.cleaned_data['listing_expiry']
        if expiry <= timezone.localdate():
            raise ValidationError('Choose an expiry date after today.')
        return expiry


class ListingForm(forms.Form):
    list_price = forms.DecimalField(label='List price', min_value=Decimal('0.01'), max_digits=14,
                                    decimal_places=2, widget=forms.NumberInput(attrs={'class': INPUT}))
    list_date = forms.DateField(widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    listing_expiry = forms.DateField(required=False, widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))

    def clean(self):
        values = super().clean()
        if values.get('listing_expiry') and values.get('list_date') and values['listing_expiry'] < values['list_date']:
            self.add_error('listing_expiry', 'Expiry cannot be before the listing date.')
        return values


class ListingOfferForm(forms.Form):
    sale_price = forms.DecimalField(min_value=Decimal('0.01'), max_digits=14, decimal_places=2,
                                    widget=forms.NumberInput(attrs={'class': INPUT}))
    offer_date = forms.DateField(label='Offer written', widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    same_date = forms.BooleanField(required=False, label='Accepted on the same day')
    acceptance_date = forms.DateField(label='Offer accepted on', required=False,
                                      widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    possession_date = forms.DateField(widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    multiple_offers = forms.ChoiceField(choices=TransactionFile.MULTIPLE_OFFERS_CHOICES,
                                        widget=forms.Select(attrs={'class': SELECT}))

    def clean(self):
        values = super().clean()
        if values.get('same_date'):
            values['acceptance_date'] = values.get('offer_date')
        if not values.get('acceptance_date'):
            self.add_error('acceptance_date', 'Enter the acceptance date.')
        _validate_offer_dates(self, values)
        return values


class ReviewFinalizeForm(forms.ModelForm):
    """Office review + Finalize for Billing in one atomic action."""

    deal_type = forms.ChoiceField(
        required=False, choices=[], widget=forms.Select(attrs={'class': SELECT}),
    )
    file_number = forms.CharField(
        label='File Number', required=False, max_length=20,
        widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'placeholder': 'e.g. 001'}),
    )
    sale_price = forms.DecimalField(
        label='Sale Price', max_digits=14, decimal_places=2, required=True,
        min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0.01'}),
    )
    estimate_mode = forms.ChoiceField(
        label='Estimate method', required=False, initial='percent',
        choices=[('percent', 'Percentage of sale price (%)'), ('fixed', 'Fixed amount (CAD)')],
        widget=forms.Select(attrs={'class': SELECT}),
    )
    expected_agent_payout = forms.DecimalField(
        help_text='Estimate only. This does not record a payment or change Billing.',
        label='Expected Agent Payout', max_digits=14, decimal_places=2, required=False,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )

    # Dates and notes are entered once in the Details tab (their authoritative
    # source); this review step only confirms the figures and the review decision.
    class Meta:
        model = TransactionFile
        fields = [
            'sale_price', 'estimate_mode', 'expected_agent_payout', 'deal_type', 'multiple_offers',
        ]
        widgets = {
            'deal_type': forms.Select(attrs={'class': SELECT}),
            'multiple_offers': forms.RadioSelect(attrs={'class': 'accent-accent'}),
        }
        labels = {
            'deal_type': 'Deal Type',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'deal_type' in self.fields:
            existing_deal_type = (
                self.instance.deal_type if self.instance and self.instance.pk else ''
            )
            self.fields['deal_type'].choices = deal_type_form_choices(
                include_office_only=True, existing_key=existing_deal_type,
            )
            self.fields['deal_type'].required = False
            if not existing_deal_type:
                default_key = default_deal_type_key()
                available_keys = {key for key, _ in self.fields['deal_type'].choices}
                self.fields['deal_type'].initial = default_key if default_key in available_keys else ''
        if self.instance.pk:
            if self.instance.file_number:
                self.fields.pop('file_number', None)
            if self.instance.sale_price_cents is not None:
                self.fields['sale_price'].initial = from_cents(self.instance.sale_price_cents)
            if self.instance.review_estimate_percent is not None:
                self.initial['estimate_mode'] = 'percent'
                self.initial['expected_agent_payout'] = self.instance.review_estimate_percent
            elif self.instance.expected_agent_payout_cents is not None:
                self.initial['estimate_mode'] = 'fixed'
                self.initial['expected_agent_payout'] = from_cents(self.instance.expected_agent_payout_cents)
        self.fields['multiple_offers'].required = False
        self.fields['multiple_offers'].choices = [('yes', 'Yes'), ('no', 'No')]

    def clean(self):
        cleaned = super().clean()
        sale = cleaned.get('sale_price')
        if sale is not None and sale <= 0:
            self.add_error('sale_price', 'Enter a sale price greater than zero.')
        self.instance.sale_price_cents = to_cents(sale) if sale is not None else None
        payout = cleaned.get('expected_agent_payout')
        self.instance.review_estimate_percent = None
        if cleaned.get('estimate_mode') == 'percent' and payout is not None:
            if payout > 100:
                self.add_error('expected_agent_payout', 'Enter a percentage from 0 to 100.')
            elif sale is not None:
                self.instance.review_estimate_percent = payout
                payout = apply_percentage(sale, payout)
        self.instance.expected_agent_payout_cents = (
            to_cents(payout) if payout is not None else None
        )
        if 'file_number' in self.fields:
            raw_number = cleaned.get('file_number')
            if raw_number:
                from transactions.services import validate_file_number
                try:
                    self.instance.file_number = validate_file_number(
                        raw_number, exclude_pk=self.instance.pk,
                    )
                except ValidationError as exc:
                    self.add_error('file_number', exc)
        if 'multiple_offers' not in self.data and self.instance.pk:
            self.instance.multiple_offers = self.instance.multiple_offers or ''
        if not cleaned.get('deal_type'):
            cleaned['deal_type'] = (
                self.instance.deal_type if self.instance.pk
                else default_deal_type_key()
            )
            if not cleaned['deal_type']:
                self.add_error('deal_type', 'Select a deal type.')
        return cleaned


class PayloadFilterForm(forms.Form):
    q = forms.CharField(label='File number, address or agent', required=False,
                        widget=forms.TextInput(attrs={'class': INPUT, 'type': 'search'}))
    date_from = forms.DateField(label='Queued from', required=False,
                                widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    date_to = forms.DateField(label='Queued to', required=False,
                              widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}))
    status = forms.ChoiceField(label='Payment status', required=False,
                               choices=[('', 'All'), ('paid', 'Paid'), ('unpaid', 'Not paid')],
                               widget=forms.Select(attrs={'class': SELECT}))

    def clean(self):
        data = super().clean()
        if data.get('date_from') and data.get('date_to') and data['date_to'] < data['date_from']:
            self.add_error('date_to', 'Choose an end date on or after the start date.')
        return data


class PayoutPushForm(forms.Form):
    payout_date = forms.DateField(
        label='Actual payout date', required=True,
        widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
    )
    payment_method = forms.ChoiceField(
        label='Payment method', required=True,
        choices=[
            ('e_transfer', 'E-transfer'),
            ('cheque', 'Cheque'),
            ('direct_deposit', 'Direct deposit'),
            ('payload', 'Payload'),
            ('other', 'Other'),
        ],
        widget=forms.Select(attrs={'class': SELECT}),
    )
    reference = forms.CharField(
        label='Payment reference / cheque number', max_length=120,
        required=False,
        widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
    )
    notes = forms.CharField(
        label='Notes', required=False,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 3}),
    )
    confirm = forms.BooleanField(
        label='I confirm these funds were actually sent/paid on this date and this records the payout — it does not transfer money.',
        required=True,
        widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
    )
    preview_token = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['payout_date'].initial = timezone.localdate()
        self.planning = self.is_bound and self.data.get('intent') == 'plan'
        if self.planning:
            self.fields['confirm'].required = False
            self.fields['payment_method'].required = False

    def clean_payout_date(self):
        value = self.cleaned_data['payout_date']
        if self.planning and value <= timezone.localdate():
            raise ValidationError('Choose a future date to plan a payout.')
        if not self.planning and value > timezone.localdate():
            raise ValidationError('Payout date cannot be in the future. Confirm when funds were actually sent.')
        return value


class PayoutCorrectionForm(forms.Form):
    adjustment_date = forms.DateField(
        label='Correction date', required=True,
        widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
    )
    amount = forms.DecimalField(
        label='Correction amount (negative credits the agent)', max_digits=14,
        decimal_places=2, required=True,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01'}),
    )
    reason = forms.CharField(
        label='Reason (required, audited)', max_length=500, required=True,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )
    reference = forms.CharField(
        label='Reference (optional)', max_length=120, required=False,
        widget=forms.TextInput(attrs={'class': INPUT}),
    )

class OutsideBrokerageAgreementForm(forms.Form):
    original_entitlement = forms.DecimalField(
        label='Original outside brokerage entitlement', max_digits=14,
        decimal_places=2, min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    agreed_amount = forms.DecimalField(
        label='Agreed settlement amount', max_digits=14, decimal_places=2,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    agreement_date = forms.DateField(
        label='Agreement date', required=True,
        widget=forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
    )
    supporting_document = forms.FileField(
        label='Supporting agreement document (PDF/JPG/PNG)', required=False,
        widget=forms.ClearableFileInput(attrs={'class': FILE, 'accept': '.pdf,.jpg,.jpeg,.png'}),
    )
    reason = forms.CharField(
        label='Reason / explanation', required=True, max_length=1000,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )

    def clean_supporting_document(self):
        return clean_trust_scan(self.cleaned_data.get('supporting_document'))

    def clean_agreement_date(self):
        value = self.cleaned_data.get('agreement_date')
        if value and value > timezone.localdate():
            raise ValidationError('Agreement date cannot be in the future.')
        return value



class BaseFileConditionFormSet(forms.BaseModelFormSet):
    """Validate dynamic condition rows; multiple conditions of a type are allowed."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        for form in self.forms:
            data = getattr(form, 'cleaned_data', None)
            if not data or data.get('DELETE'):
                continue
            if data.get('condition_type') == 'other' and not (data.get('custom_label') or '').strip():
                form.add_error('custom_label', 'Enter the custom condition name when type is Other.')


FileConditionFormSet = forms.modelformset_factory(
    FileCondition,
    form=FileConditionForm,
    formset=BaseFileConditionFormSet,
    extra=0,
    can_delete=True,
)
