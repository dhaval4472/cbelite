from django import forms
from django.db.models import Q

from agents.models import AgentProfile, FileCapPosting
from core.money import from_cents, to_cents
from transactions.models import TransactionFile

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
DATE = INPUT.replace('px-3', 'px-3') + ' date-input'
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class AgentChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.display_label  # "Full Name — Email"


class TransactionFileForm(forms.ModelForm):
    agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(status='active'),
        label='Assigned Agent',
        empty_label='Select an agent',
        required=False,
        widget=forms.Select(attrs={'class': SELECT, 'data-agent-select': 'true'}),
    )
    buyer_agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(status='active'),
        label='Buyer-side Agent',
        empty_label='Select a buyer-side agent',
        required=False,
        widget=forms.Select(attrs={'class': SELECT, 'data-agent-select': 'true'}),
    )
    seller_agent = AgentChoiceField(
        queryset=AgentProfile.objects.select_related('user').filter(status='active'),
        label='Seller-side Agent',
        empty_label='Select a seller-side agent',
        required=False,
        widget=forms.Select(attrs={'class': SELECT, 'data-agent-select': 'true'}),
    )
    cheque_amount = forms.DecimalField(
        label='Trust cheque amount', max_digits=14, decimal_places=2, required=False,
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

    class Meta:
        model = TransactionFile
        fields = [
            'agent', 'dual_agent_mode', 'buyer_agent', 'seller_agent',
            'status', 'type', 'mls_no', 'address', 'city', 'postal_code',
            'representation',
            'offer_date', 'condition_removal_date', 'possession_date',
            'list_date', 'date_cheque_received', 'date_cheque_deposited',
            'comments',
        ]
        labels = {
            'date_cheque_received': 'Trust date cheque received',
            'date_cheque_deposited': 'Trust date cheque deposited',
        }
        widgets = {
            'status': forms.Select(attrs={'class': SELECT}),
            'type': forms.Select(attrs={'class': SELECT}),
            'mls_no': forms.TextInput(attrs={'class': INPUT}),
            'address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'city': forms.TextInput(attrs={'class': INPUT}),
            'postal_code': forms.TextInput(attrs={'class': INPUT}),
            'representation': forms.Select(attrs={'class': SELECT, 'data-representation': 'true'}),
            'offer_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'condition_removal_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'possession_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'both'}),
            'list_date': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'date_cheque_received': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'date_cheque_deposited': forms.DateInput(attrs={'class': DATE, 'type': 'date', 'data-rep': 'seller'}),
            'comments': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['dual_agent_mode'].required = False
        self._restrict_agent_choices()
        if self.instance and self.instance.pk:
            if self.instance.trust_balance_cents is not None:
                self.fields['cheque_amount'].initial = from_cents(self.instance.trust_balance_cents)
            if self.instance.sale_price_cents is not None:
                self.fields['sale_price'].initial = from_cents(self.instance.sale_price_cents)
            if self.instance.list_price_cents is not None:
                self.fields['list_price'].initial = from_cents(self.instance.list_price_cents)

    def _restrict_agent_choices(self):
        """Only active agents for new assignments; keep already-saved ones.

        An existing file whose agent later moved to On Hold keeps that agent
        selectable so editing unrelated fields cannot silently reassign it.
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
            Q(status='active') | Q(pk__in=current_ids)
        ).order_by('last_name', 'first_name', 'pk')
        for name in ('agent', 'buyer_agent', 'seller_agent'):
            self.fields[name].queryset = queryset

    def clean(self):
        cleaned = super().clean()
        representation = cleaned.get('representation')
        mode = cleaned.get('dual_agent_mode') or 'same'
        agent = cleaned.get('agent')
        buyer_agent = cleaned.get('buyer_agent')
        seller_agent = cleaned.get('seller_agent')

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
        return cleaned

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
            'payout_date', 'comments',
        ]
        widgets = {
            'comments': forms.Textarea(attrs={'class': 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none', 'rows': 4}),
            'payout_date': forms.DateInput(attrs={'class': DATE, 'type': 'date'}),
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
        self.instance.sale_price_cents = (
            to_cents(cleaned['sale_price']) if cleaned.get('sale_price') is not None else None
        )
        self.instance.list_price_cents = (
            to_cents(cleaned['list_price']) if cleaned.get('list_price') is not None else None
        )
        self.instance.expected_agent_payout_cents = (
            to_cents(cleaned['expected_agent_payout'])
            if cleaned.get('expected_agent_payout') is not None else None
        )
        return cleaned


class TrustBalanceRecordForm(forms.ModelForm):
    """Admin-only editable trust balance record on the Details tab."""

    trust_balance = forms.DecimalField(
        label='Trust balance', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    balance = forms.DecimalField(
        label='Balance', max_digits=14, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )

    class Meta:
        model = TransactionFile
        fields = [
            'trust_balance', 'date_cheque_received', 'date_cheque_deposited',
            'balance', 'balance_received_date', 'balance_deposited_date',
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
        if self.instance.pk:
            if self.instance.trust_balance_cents is not None:
                self.fields['trust_balance'].initial = from_cents(self.instance.trust_balance_cents)
            if self.instance.balance_cents is not None:
                self.fields['balance'].initial = from_cents(self.instance.balance_cents)

    def clean(self):
        cleaned = super().clean()
        self.instance.trust_balance_cents = (
            to_cents(cleaned['trust_balance']) if cleaned.get('trust_balance') is not None else None
        )
        self.instance.balance_cents = (
            to_cents(cleaned['balance']) if cleaned.get('balance') is not None else None
        )
        return cleaned
