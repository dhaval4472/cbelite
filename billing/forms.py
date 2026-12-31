from decimal import Decimal

from django import forms

from agents.models import CapDealOverride
from billing.models import BillingSide
from contacts.models import Contact
from core.money import from_cents

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class MonthlyDueDeductionForm(forms.Form):
    """Admin-only monthly due deduction withheld from one agent's final pay."""

    amount = forms.DecimalField(
        label='Monthly due deduction', max_digits=14, decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0.01'}),
    )
    comment = forms.CharField(
        label='Comment (optional, visible to the agent)',
        max_length=500, required=False,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2, 'maxlength': 500}),
    )


class ClearTrustAccountForm(forms.Form):
    """Billing action to record an actual trust-to-chequing commission transfer."""

    amount = forms.DecimalField(
        label='Amount to transfer', max_digits=14, decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0.01'}),
    )
    date_paid = forms.DateField(
        label='Transfer date',
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )
    method = forms.ChoiceField(
        label='Transfer method',
        choices=[
            ('direct_transfer', 'Direct transfer to brokerage chequing'),
            ('e_transfer', 'E-transfer'),
            ('cheque', 'Cheque'),
            ('wire_transfer', 'Wire transfer'),
            ('eft', 'Electronic funds transfer'),
        ],
        initial='direct_transfer',
        widget=forms.Select(attrs={'class': SELECT}),
    )
    reference = forms.CharField(
        label='Transfer reference', max_length=100,
        widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off'}),
    )
    scan = forms.FileField(
        label='Supporting document', required=False,
        widget=forms.ClearableFileInput(attrs={
            'class': 'block w-full text-xs text-ink-2 file:mr-3 file:rounded-full file:border-0 file:bg-inset file:px-3 file:py-1.5 file:text-xs file:font-semibold',
            'accept': '.pdf,.jpg,.jpeg,.png',
        }),
    )
    notes = forms.CharField(
        label='Description (optional)', max_length=500, required=False,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )

    def clean_scan(self):
        scan = self.cleaned_data.get('scan')
        if not scan:
            return scan
        from transactions.forms import clean_trust_scan
        return clean_trust_scan(scan)

    def clean_date_paid(self):
        from django.utils import timezone
        value = self.cleaned_data.get('date_paid')
        if value and value > timezone.localdate():
            raise forms.ValidationError('The transfer date cannot be in the future.')
        return value


class CapDealOverrideForm(forms.ModelForm):
    """Administrator entry of confirmed pre-tax commission and qualifying date."""

    expected_commission = forms.DecimalField(
        label='Expected pre-tax commission override',
        max_digits=14, decimal_places=2, required=False,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
        help_text='Leave blank to use the represented saved BillingSide commission.',
    )
    actual_commission = forms.DecimalField(
        label='Actual pre-tax commission (0 is a known zero)',
        max_digits=14, decimal_places=2, required=False,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
        help_text='When entered (including 0.00), actual replaces the expected amount.',
    )
    qualifying_date = forms.DateField(
        label='Confirmed qualifying date',
        required=False,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
        help_text='Confirmed condition removal/finalization or offer acceptance date.',
    )
    qualifying_date_source = forms.ChoiceField(
        label='Qualifying date source',
        required=False,
        choices=[('', 'Use source record / not overridden')] + CapDealOverride.SOURCE_CHOICES,
        widget=forms.Select(attrs={'class': SELECT}),
    )
    note = forms.CharField(
        label='Office note (audited, optional)',
        required=False, max_length=500,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )

    class Meta:
        model = CapDealOverride
        fields = []

    def __init__(self, *args, instance=None, prefix=None, **kwargs):
        super().__init__(*args, instance=instance, prefix=prefix, **kwargs)
        self.cap_override_instance = instance
        if instance is not None and not self.is_bound:
            if instance.expected_commission_cents is not None:
                self.initial['expected_commission'] = from_cents(
                    instance.expected_commission_cents,
                )
            if instance.actual_commission_cents is not None:
                self.initial['actual_commission'] = from_cents(
                    instance.actual_commission_cents,
                )
            self.initial['qualifying_date'] = instance.qualifying_date
            self.initial['qualifying_date_source'] = instance.qualifying_date_source
            self.initial['note'] = instance.note

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('qualifying_date_source') and not cleaned.get('qualifying_date'):
            self.add_error(
                'qualifying_date_source',
                'Enter the confirmed qualifying date that this source explains.',
            )
        return cleaned


class BillingSideForm(forms.ModelForm):
    percentage_base = forms.DecimalField(
        label='Manual percentage base', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
        help_text='Used only when the configured percentage base is "Manually entered base".',
    )

    class Meta:
        model = BillingSide
        fields = ['brokerage_contact', 'commission_mode', 'entered_value']
        widgets = {
            'brokerage_contact': forms.Select(attrs={'class': SELECT}),
            'commission_mode': forms.Select(attrs={'class': SELECT, 'data-commission-mode': 'true'}),
            'entered_value': forms.TextInput(attrs={
                'class': INPUT,
                'inputmode': 'decimal',
                'autocomplete': 'off',
            }),
        }

    def __init__(self, *args, file=None, side=None, represented=False, commission_only=False, **kwargs):
        from core.models import BusinessConfig

        super().__init__(*args, **kwargs)
        from billing.services import (
            active_split_waivers, agent_sides, cap_posted, cap_spec_mode, commission_input,
        )
        if self.is_bound:
            key = self.add_prefix('entered_value')
            value = commission_input(self.data.get(key), self.data.get(self.add_prefix('commission_mode')))
            if value != self.data.get(key):
                self.data = self.data.copy()
                self.data[key] = value
        from transactions.services import WORKFLOW_SELLER_RESALE, assigned_agents, transaction_workflow

        if (file and side == 'seller' and represented
                and transaction_workflow(file) == WORKFLOW_SELLER_RESALE and not cap_spec_mode()):
            mapping = agent_sides(file)
            agent = next(iter(mapping), None)
            if (agent and assigned_agents(file) == [agent] and agent.plan == 'split' and not cap_posted(file)
                    and not active_split_waivers(file, agent) and not file.agent_payouts.exists()):
                self.fields['office_split_rate'] = forms.DecimalField(
                    label='Office split (%) for this file', required=False,
                    initial=self.instance.office_split_rate, decimal_places=3, max_digits=6,
                    min_value=Decimal('0.001'), max_value=Decimal('100'),
                    widget=forms.NumberInput(attrs={'class': INPUT, 'placeholder': str(agent.split_percentage)}),
                    help_text=f'Leave blank for the agent rate ({agent.split_percentage}%). Use a waiver for zero.',
                )
        self.side_name = side
        self.represented = represented
        if not self.is_bound and self.instance.entered_value is None and self.instance.calculation_state == 'empty':
            self.initial['commission_mode'] = '%'
        if represented or commission_only:
            self.fields.pop('brokerage_contact', None)
        else:
            self.fields['brokerage_contact'].queryset = Contact.objects.filter(
                file_links__file=file,
                file_links__role='opposite_brokerage',
            ).distinct()
            self.fields['brokerage_contact'].empty_label = 'Unknown'
            current = self.instance.brokerage_contact
            self.fields['outside_company'] = forms.CharField(
                required=False, label='Opposite brokerage', max_length=150,
                initial=current.company if current else '',
                widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'list': 'brokerage-names'}),
            )
            self.fields['outside_agent'] = forms.CharField(
                required=False, label='Outside agent', max_length=201,
                initial=f'{current.first_name} {current.last_name}'.strip() if current else '',
                widget=forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'list': 'brokerage-agents'}),
            )
            # A normal Billing save must respect the same payee lock as autosave.
            if file.is_payout_locked or hasattr(file, 'payout_state'):
                for key in ('brokerage_contact', 'outside_company', 'outside_agent'):
                    self.fields[key].disabled = True
        config = BusinessConfig.get_singleton()
        if config.percentage_base_mode == 'sale_price':
            self.fields.pop('percentage_base', None)
            self.fields['entered_value'].help_text = ''
        elif self.instance.pk and self.instance.percentage_base_cents is not None:
            from core.money import from_cents
            self.fields['percentage_base'].initial = from_cents(self.instance.percentage_base_cents)
        self.fields['entered_value'].label = 'Entered commission value'
        if not self.is_bound and self.instance.pk and self.instance.entered_value is not None:
            value = self.instance.entered_value
            self.initial['entered_value'] = (
                f'{value:.2f}' if self.instance.commission_mode == '$'
                else f'{value.normalize():f}'
            )

    def clean(self):
        data = super().clean()
        if 'outside_company' in self.fields:
            agent = data.get('outside_agent') or ''
            if agent and not data.get('outside_company'):
                self.add_error('outside_company', 'Enter the brokerage for this agent.')
            if any(len(part) > 100 for part in agent.rsplit(None, 1)):
                self.add_error('outside_agent', 'Use up to 100 characters each for first and last names.')
        return data

    def save(self, commit=True):
        from core.money import round_money, to_cents
        side = super().save(commit=False)
        if 'office_split_rate' in self.fields and self.add_prefix('office_split_rate') in self.data:
            side.office_split_rate = self.cleaned_data['office_split_rate']
        if side.commission_mode == '$' and side.entered_value is not None:
            side.entered_value = round_money(side.entered_value)
        if 'percentage_base' in self.fields:
            side.percentage_base_cents = (
                to_cents(self.cleaned_data['percentage_base'])
                if self.cleaned_data.get('percentage_base') is not None else None
            )
        if not self.represented and 'brokerage_contact' in self.changed_data:
            side.brokerage_contact_manual = True
        if commit:
            side.save()
        return side
