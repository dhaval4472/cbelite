from decimal import Decimal

from django import forms

from billing.models import BillingSide
from contacts.models import Contact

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
        label='Comment (visible to the agent)',
        max_length=500,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 3, 'maxlength': 500}),
    )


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

    def __init__(self, *args, file=None, side=None, represented=False, **kwargs):
        from core.models import BusinessConfig

        super().__init__(*args, **kwargs)
        self.side_name = side
        self.represented = represented
        if represented:
            self.fields.pop('brokerage_contact', None)
        else:
            self.fields['brokerage_contact'].queryset = Contact.objects.filter(
                file_links__file=file,
                file_links__role='opposite_brokerage',
            ).distinct()
            self.fields['brokerage_contact'].empty_label = 'Unknown'
        config = BusinessConfig.get_singleton()
        if config.percentage_base_mode == 'sale_price':
            self.fields.pop('percentage_base', None)
            self.fields['entered_value'].help_text = (
                'Enter 2.5 for 2.5% of the Sale Price, or enter a dollar amount '
                'when the mode is Fixed amount ($).'
            )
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

    def save(self, commit=True):
        from core.money import round_money, to_cents
        side = super().save(commit=False)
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
