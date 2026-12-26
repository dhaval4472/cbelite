import calendar
from datetime import date
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from accounts.passwords import password_rule_error, password_rule_text
from accounts.username_utils import normalize_username, username_error
from agents.models import AgentMonthlyDue, AgentProfile
from agents.services import (
    add_monthly_due, due_paid_cents, due_remaining_cents, record_due_payment,
    update_monthly_due_amount,
)
from core.money import format_cad_cents, format_percentage, from_cents, to_cents

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
MONTH_CHOICES = [('', 'Month')] + [
    (str(month), calendar.month_name[month]) for month in range(1, 13)
]


class PercentageInput(forms.NumberInput):
    """Render a percentage without insignificant trailing zeros."""

    def format_value(self, value):
        if value is None or value == '':
            return value
        return format_percentage(value)


class AgentAccountForm(forms.Form):
    """Admin creates an agent with a unique username, password and optional email."""

    username = forms.CharField(
        label='Username (used to sign in)',
        max_length=30,
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'off', 'placeholder': 'jordan.lee',
        }),
        help_text='3–30 letters, numbers, dots, underscores or hyphens. Shared with the agent.',
    )
    email = forms.EmailField(
        label='Email (optional)',
        required=False,
        widget=forms.EmailInput(attrs={
            'class': INPUT, 'autocomplete': 'off', 'placeholder': 'name@cbelite.ca',
        }),
        help_text='Optional. The agent can add and verify one from their profile; no email is sent at creation.',
    )
    password1 = forms.CharField(
        label='Password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
        help_text=(
            f'Pilot rule set by the brokerage: {password_rule_text()}. '
            'Share the username and password with the agent directly. Never email passwords.'
        ),
    )
    password2 = forms.CharField(
        label='Confirm password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
    )

    def clean_username(self):
        from accounts.models import User

        username = normalize_username(self.cleaned_data.get('username'))
        error = username_error(username)
        if error:
            raise forms.ValidationError(error)
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError('That username is already in use. Choose another.')
        if User.objects.filter(email__iexact=username).exists():
            raise forms.ValidationError('That username matches another account email. Choose another.')
        return username

    def clean_email(self):
        from accounts.models import User

        email = (self.cleaned_data.get('email') or '').strip().lower()
        if email and User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('An account already uses that email address.')
        return email

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get('password1'), cleaned.get('password2')
        if p1 and p2 and p1 != p2:
            self.add_error('password2', 'The passwords do not match.')
        if p1:
            error = password_rule_error(p1)
            if error:
                self.add_error('password1', error)
        return cleaned


class AgentUsernameForm(forms.Form):
    """Admin assigns or confirms an agent's unique sign-in username."""

    username = forms.CharField(
        label='Username',
        max_length=30,
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'off', 'placeholder': 'jordan.lee',
        }),
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if user is not None:
            self.initial.setdefault('username', user.username or '')

    def clean_username(self):
        from accounts.models import User

        username = normalize_username(self.cleaned_data.get('username'))
        error = username_error(username)
        if error:
            raise forms.ValidationError(error)
        duplicates = User.objects.filter(username__iexact=username)
        if self.user is not None and self.user.pk:
            duplicates = duplicates.exclude(pk=self.user.pk)
        if duplicates.exists():
            raise forms.ValidationError('That username is already in use. Choose another.')
        if User.objects.filter(email__iexact=username).exclude(
            pk=getattr(self.user, 'pk', None),
        ).exists():
            raise forms.ValidationError('That username matches another account email. Choose another.')
        return username


class SetAgentPasswordForm(forms.Form):
    """Admin-only password replacement. No stored password is ever displayed."""

    password1 = forms.CharField(
        label='New password', strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
        help_text=(
            f'Pilot rule set by the brokerage: {password_rule_text()}. '
            'This rule is pending security review.'
        ),
    )
    password2 = forms.CharField(
        label='Confirm new password', strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
    )

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get('password1'), cleaned.get('password2')
        if p1 and p2 and p1 != p2:
            self.add_error('password2', 'The passwords do not match.')
        if p1:
            error = password_rule_error(p1)
            if error:
                self.add_error('password1', error)
        return cleaned


class NotificationPreferencesForm(forms.ModelForm):
    """Agent-controlled reminder settings. No brokerage or financial fields."""

    class Meta:
        model = AgentProfile
        fields = [
            'email_reminders', 'notify_birthdays',
            'notify_home_anniversaries', 'notify_home_six_month',
            'notify_home_one_year',
            'notify_work_anniversaries', 'notify_condition_reminders',
            'notify_lead_followups', 'notify_inactivity',
            'inactivity_reminder_days',
        ]
        labels = {
            'email_reminders': 'Send me daily reminder emails',
            'notify_birthdays': 'Birthdays of contacts on my files',
            'notify_home_anniversaries': 'Yearly home purchase anniversaries on my files',
            'notify_home_six_month': 'Six-month home purchase reminders',
            'notify_home_one_year': 'One-year home purchase reminders',
            'notify_work_anniversaries': 'My CB Elite work anniversary',
            'notify_condition_reminders': 'Transaction condition-removal and deadline alerts',
            'notify_lead_followups': 'Prospect, lead and contact follow-up reminders',
            'notify_inactivity': 'Inactivity reminders when I have not logged client contact',
        }
        widgets = {
            'email_reminders': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_birthdays': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_home_anniversaries': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_home_six_month': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_home_one_year': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_work_anniversaries': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_condition_reminders': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_lead_followups': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'notify_inactivity': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'inactivity_reminder_days': forms.Select(attrs={'class': SELECT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['inactivity_reminder_days'].required = False

    def clean_inactivity_reminder_days(self):
        return (
            self.cleaned_data.get('inactivity_reminder_days')
            or self.instance.inactivity_reminder_days
        )


class AgentIncomeGoalForm(forms.Form):
    yearly_income_goal = forms.DecimalField(
        label='Yearly income goal',
        max_digits=14, decimal_places=2, required=False, min_value=Decimal('0'),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'inputmode': 'decimal', 'autocomplete': 'off',
            'placeholder': '0.00',
        }),
        help_text='Stored on your agent profile. Progress uses recorded commission on closed sales and is provisional.',
    )

    def __init__(self, *args, profile=None, **kwargs):
        self.profile = profile
        super().__init__(*args, **kwargs)
        if profile is not None and not self.is_bound:
            self.initial.setdefault(
                'yearly_income_goal', from_cents(profile.yearly_income_goal_cents),
            )


class AgentProfileForm(forms.ModelForm):
    profile_visible_to_agent = forms.BooleanField(
        label='Show My Profile to this agent', required=False, initial=True,
        help_text='Controls only the profile page. Account access is managed separately below.',
        widget=forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
    )
    fixed_fee = forms.DecimalField(
        label='Brokerage Fee per Transaction', max_digits=12, decimal_places=2,
        required=False, widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    monthly_fee = forms.DecimalField(
        label='Monthly Brokerage Fee', max_digits=12, decimal_places=2,
        required=False, widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
        help_text='Optional for Fixed or Split plans. Recorded for reference only; not used in per-file billing.',
    )
    annual_cap = forms.DecimalField(
        label='Annual Brokerage Cap', max_digits=12, decimal_places=2,
        required=False, widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    fee_after_cap = forms.DecimalField(
        label='Fee After Cap', max_digits=12, decimal_places=2,
        required=False, widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    split_percentage = forms.DecimalField(
        label='Brokerage Split Percentage', max_digits=6, decimal_places=3, required=False,
        initial=Decimal('13.500'),
        widget=PercentageInput(attrs={'class': INPUT + ' pr-8 percentage-input', 'step': '0.001', 'min': '0', 'max': '100'}),
    )
    dob = forms.DateField(
        label='Date of Birth', required=False,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )
    date_joined_cb = forms.DateField(
        label='Date Joined CB Elite', required=False,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )

    class Meta:
        model = AgentProfile
        fields = [
            'mls_id', 'first_name', 'last_name', 'dob', 'gender',
            'cell_phone', 'emergency_number', 'address', 'city', 'postal_code',
            'status', 'profile_visible_to_agent', 'gst_no', 'date_joined_cb',
            'msc_renewal_month', 'msc_renewal_day', 'plan',
        ]
        widgets = {
            'mls_id': forms.TextInput(attrs={'class': INPUT}),
            'first_name': forms.TextInput(attrs={'class': INPUT}),
            'last_name': forms.TextInput(attrs={'class': INPUT}),
            'gender': forms.Select(attrs={'class': SELECT}),
            'cell_phone': forms.TextInput(attrs={'class': INPUT}),
            'emergency_number': forms.TextInput(attrs={'class': INPUT}),
            'address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
            'city': forms.TextInput(attrs={'class': INPUT}),
            'postal_code': forms.TextInput(attrs={'class': INPUT}),
            'status': forms.Select(attrs={'class': SELECT}),
            'gst_no': forms.TextInput(attrs={'class': INPUT}),
            'msc_renewal_month': forms.Select(attrs={'class': SELECT}, choices=MONTH_CHOICES),
            'msc_renewal_day': forms.NumberInput(attrs={'class': INPUT, 'min': '1', 'max': '31'}),
            'plan': forms.Select(attrs={'class': SELECT, 'data-plan-select': 'true'}),
        }

    def __init__(self, *args, require_identity=False, cap_spec_mode=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_identity = require_identity
        self.cap_spec_mode = cap_spec_mode
        self._locked_plan_snapshot = None
        self.fields['gender'].required = False
        self.fields['status'].help_text = (
            'Active allows an enabled account to sign in. On Hold blocks sign-in; '
            'cap history is preserved and reactivation does not reset the cap. '
            'Moved permanently closes this account; historical records are retained.'
            if cap_spec_mode else
            'Active allows an enabled account to sign in. On Hold blocks sign-in and resets '
            'the accumulated cap when reactivated. Moved permanently closes this account; '
            'historical records are retained.'
        )
        if self.instance and self.instance.pk and self.instance.status == 'moved':
            self.fields['status'].choices = [('moved', 'Moved — account closed')]
            self.fields['status'].disabled = True
        if self.instance and self.instance.pk:
            from core.money import from_cents
            self.fields['fixed_fee'].initial = from_cents(self.instance.fixed_fee_cents)
            self.fields['monthly_fee'].initial = from_cents(self.instance.monthly_fee_cents)
            self.fields['annual_cap'].initial = from_cents(self.instance.annual_cap_cents)
            self.fields['fee_after_cap'].initial = from_cents(self.instance.fee_after_cap_cents)
            self.fields['split_percentage'].initial = self.instance.split_percentage
            if cap_spec_mode:
                self._locked_plan_snapshot = {
                    'plan': self.instance.plan,
                    'fixed_fee_cents': self.instance.fixed_fee_cents,
                    'monthly_fee_cents': self.instance.monthly_fee_cents,
                    'split_percentage': self.instance.split_percentage,
                    'annual_cap_cents': self.instance.annual_cap_cents,
                    'fee_after_cap_cents': self.instance.fee_after_cap_cents,
                }
                for field_name in (
                    'plan', 'fixed_fee', 'monthly_fee', 'annual_cap',
                    'fee_after_cap', 'split_percentage',
                ):
                    self.fields[field_name].disabled = True
        else:
            self.fields['annual_cap'].initial = '10000.00'
            self.fields['fee_after_cap'].initial = '250.00'

    def clean(self):
        cleaned = super().clean()
        if (
            self.instance and self.instance.pk and self.instance.status == 'moved'
            and cleaned.get('status') != 'moved'
        ):
            self.add_error(
                'status',
                'A Moved account cannot be reopened. Create a new account if the agent returns.',
            )
        if self.require_identity:
            for field in ('first_name', 'last_name'):
                if not cleaned.get(field):
                    self.add_error(field, 'This field is required for account creation.')
        plan = cleaned.get('plan')
        if plan == 'fixed' and cleaned.get('fixed_fee') is None:
            self.add_error('fixed_fee', 'Enter the brokerage fee for a Fixed plan.')
        if plan == 'split':
            if cleaned.get('split_percentage') is None:
                self.add_error('split_percentage', 'Enter the brokerage split percentage.')
            if cleaned.get('annual_cap') is None:
                self.add_error('annual_cap', 'Enter the annual brokerage cap.')
        return cleaned

    def save_money_fields(self, commit=True):
        from core.money import to_cents
        agent = super().save(commit=False)
        if self.cap_spec_mode and self._locked_plan_snapshot is not None:
            snapshot = self._locked_plan_snapshot
            agent.plan = snapshot['plan']
            agent.fixed_fee_cents = snapshot['fixed_fee_cents']
            agent.monthly_fee_cents = snapshot['monthly_fee_cents']
            agent.split_percentage = snapshot['split_percentage']
            agent.annual_cap_cents = snapshot['annual_cap_cents']
            agent.fee_after_cap_cents = snapshot['fee_after_cap_cents']
        else:
            agent.fixed_fee_cents = to_cents(self.cleaned_data.get('fixed_fee') or 0)
            agent.monthly_fee_cents = to_cents(self.cleaned_data.get('monthly_fee') or 0)
            agent.annual_cap_cents = to_cents(self.cleaned_data.get('annual_cap') or 0)
            # Preserve the configured after-cap fee when the field is not submitted.
            fee_after = self.cleaned_data.get('fee_after_cap')
            if fee_after is None:
                fee_after = self.fields['fee_after_cap'].initial or 0
            agent.fee_after_cap_cents = to_cents(fee_after)
            agent.split_percentage = (
                self.cleaned_data.get('split_percentage') or agent.split_percentage
            )
        if commit:
            agent.save()
            self.save_m2m()
        return agent


class CommissionPlanChangeForm(forms.Form):
    """Admin schedule/preview of an effective-dated plan change."""

    requested_on = forms.DateField(
        label='Request date',
        initial=date.today,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
        help_text='The new plan starts on the 1st of the month after this request, even when requested on day one.',
    )
    effective_from = forms.DateField(
        label='Explicitly scheduled effective date (optional)',
        required=False,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
        help_text='Only for confirming an already scheduled date; it is never shifted a second time.',
    )
    plan = forms.ChoiceField(
        label='New plan type', choices=AgentProfile.PLAN_CHOICES,
        widget=forms.Select(attrs={'class': SELECT}),
    )
    split_percentage = forms.DecimalField(
        label='Split percentage', max_digits=6, decimal_places=3, required=False,
        min_value=Decimal('0'), max_value=Decimal('100'),
        widget=PercentageInput(attrs={'class': INPUT, 'step': '0.001'}),
    )
    fixed_fee = forms.DecimalField(
        label='Fixed fee per deal', max_digits=12, decimal_places=2, required=False,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    annual_cap = forms.DecimalField(
        label='Annual cap (before GST)', max_digits=12, decimal_places=2, required=True,
        min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    fee_after_cap = forms.DecimalField(
        label='Crossing minimum / post-cap fee', max_digits=12, decimal_places=2,
        required=True, min_value=Decimal('0'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0'}),
    )
    gst_rate = forms.DecimalField(
        label='GST fraction (0.05 = 5%)', max_digits=5, decimal_places=4,
        required=True, min_value=Decimal('0'), max_value=Decimal('1'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.0001', 'min': '0', 'max': '1'}),
        help_text='Enter a fraction, not percentage points: 0.05 means 5% GST.',
    )
    change_reason = forms.CharField(
        label='Reason / note (audited)', required=False, max_length=500,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )
    confirm = forms.BooleanField(
        label='I confirm this scheduled change and the fresh full cap in the preview.',
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
    )

    def __init__(self, *args, agent=None, period=None, **kwargs):
        super().__init__(*args, **kwargs)
        source = period or agent
        if agent is not None and not self.is_bound:
            from core.money import from_cents
            if period is not None:
                self.initial.update({
                    'plan': period.plan,
                    'split_percentage': period.split_percentage,
                    'fixed_fee': from_cents(period.fixed_fee_cents),
                    'annual_cap': from_cents(period.annual_cap_cents),
                    'fee_after_cap': from_cents(period.fee_after_cap_cents),
                    'gst_rate': period.gst_rate,
                })
            else:
                self.initial.update({
                    'plan': agent.plan,
                    'split_percentage': agent.split_percentage,
                    'fixed_fee': from_cents(agent.fixed_fee_cents),
                    'annual_cap': from_cents(agent.annual_cap_cents),
                    'fee_after_cap': from_cents(agent.fee_after_cap_cents),
                    'gst_rate': '0.0500',
                })

    def clean(self):
        cleaned = super().clean()
        plan = cleaned.get('plan')
        if plan == 'split' and cleaned.get('split_percentage') is None:
            self.add_error('split_percentage', 'Enter the split percentage.')
        if plan == 'fixed' and cleaned.get('fixed_fee') is None:
            self.add_error('fixed_fee', 'Enter the fixed fee per deal.')
        return cleaned


class CapObligationSettlementForm(forms.Form):
    """Admin manual partial/full settlement of one cap invoice or credit."""

    amount = forms.DecimalField(
        label='Settlement amount', max_digits=14, decimal_places=2,
        required=True, min_value=Decimal('0.01'),
        widget=forms.NumberInput(attrs={'class': INPUT, 'step': '0.01', 'min': '0.01'}),
    )
    settled_on = forms.DateField(
        label='Settlement / payment date', required=True,
        widget=forms.DateInput(attrs={'class': INPUT, 'type': 'date'}),
    )
    reference = forms.CharField(
        label='Payment / adjustment reference', required=False, max_length=160,
        widget=forms.TextInput(attrs={'class': INPUT}),
    )
    note = forms.CharField(
        label='Note (audited)', required=False, max_length=500,
        widget=forms.TextInput(attrs={'class': INPUT}),
    )
    confirm = forms.BooleanField(
        label='I confirm this settlement record is accurate and does not re-assess the cap charge.',
        required=True,
        widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
    )


class CapObligationReverseForm(forms.Form):
    """Admin reversal by adjustment of an open cap invoice/credit."""

    reason = forms.CharField(
        label='Reversal reason', required=True, max_length=500,
        widget=forms.Textarea(attrs={'class': TEXTAREA, 'rows': 2}),
    )
    reference = forms.CharField(
        label='Reference', required=False, max_length=160,
        widget=forms.TextInput(attrs={'class': INPUT}),
    )
    confirm = forms.BooleanField(
        label='I confirm this creates an opposite adjusting obligation and preserves history.',
        required=True,
        widget=forms.CheckboxInput(attrs={'class': 'h-4 w-4 accent-accent'}),
    )


class MonthlyDueForm(forms.Form):
    """Admin-only creation of one monthly due for one agent.

    ``optional`` is used on the Add Agent page, where leaving the amount blank
    means "no first due" even though the month is pre-filled. ``form_id``
    associates the inputs with a separate form element placed outside the
    profile form (nested forms are invalid).
    """

    period = forms.DateField(
        label='Due month',
        input_formats=['%Y-%m'],
        widget=forms.DateInput(
            format='%Y-%m', attrs={'type': 'month', 'class': INPUT},
        ),
    )
    amount = forms.DecimalField(
        label='Amount due', max_digits=12, decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'inputmode': 'decimal', 'autocomplete': 'off',
            'placeholder': '0.00',
        }),
    )
    note = forms.CharField(
        label='Note', required=False, max_length=200,
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'off', 'placeholder': 'Optional',
        }),
    )

    def __init__(self, *args, agent=None, optional=False, form_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.agent = agent
        self.optional = optional
        if optional:
            self.fields['period'].required = False
            self.fields['amount'].required = False
        if form_id:
            for field in self.fields.values():
                field.widget.attrs['form'] = form_id
        if not self.is_bound:
            self.initial.setdefault('period', date.today().replace(day=1))

    def _submitted(self, name):
        return (self.data.get(self.add_prefix(name)) or '').strip()

    @property
    def is_empty(self):
        """True when the optional first-due amount was left blank.

        The Due month input is pre-filled with the current month, so the form
        cannot use "every field blank" as the signal. The amount is the only
        field that actually creates an obligation.
        """
        if not self.is_bound:
            return True
        return not self._submitted('amount')

    def clean_period(self):
        period = self.cleaned_data.get('period')
        return period.replace(day=1) if period else period

    def clean(self):
        cleaned = super().clean()
        amount = cleaned.get('amount')
        # On Add Agent, a blank amount means "no first due". The pre-filled
        # month and any note are ignored rather than turning the amount into a
        # required field. A malformed amount still leaves its own field error.
        if self.optional and amount is None:
            return cleaned
        period = cleaned.get('period')
        if self.optional and period is None:
            self.add_error('period', 'Choose the month this due covers.')
        if period and self.agent is not None:
            if AgentMonthlyDue.objects.filter(agent=self.agent, period=period).exists():
                self.add_error(
                    'period', f'A monthly due already exists for {period:%B %Y}.',
                )
        return cleaned

    def save(self, agent=None, actor=None):
        return add_monthly_due(
            agent=agent or self.agent,
            period=self.cleaned_data['period'],
            amount_cents=to_cents(self.cleaned_data['amount']),
            note=self.cleaned_data.get('note') or '',
            actor=actor,
        )


class MonthlyDuePaymentForm(forms.Form):
    """Record one full or partial payment against a monthly due."""

    amount = forms.DecimalField(
        label='Payment amount', max_digits=12, decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'inputmode': 'decimal', 'autocomplete': 'off',
            'placeholder': '0.00',
        }),
    )
    received_on = forms.DateField(
        label='Received on',
        widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
    )
    cheque_date = forms.DateField(
        label='Cheque date', required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
    )
    note = forms.CharField(
        label='Note', required=False, max_length=200,
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'off', 'placeholder': 'Optional',
        }),
    )

    def __init__(self, *args, due=None, form_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.due = due
        if form_id:
            for field in self.fields.values():
                field.widget.attrs['form'] = form_id
        if not self.is_bound:
            self.initial.setdefault('received_on', date.today())

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if self.due is not None:
            remaining = due_remaining_cents(self.due)
            if amount > from_cents(remaining):
                raise ValidationError(
                    'The payment cannot exceed the remaining balance of '
                    f'{format_cad_cents(remaining)}.'
                )
        return amount

    def save(self, actor=None):
        return record_due_payment(
            due=self.due,
            amount_cents=to_cents(self.cleaned_data['amount']),
            received_on=self.cleaned_data['received_on'],
            cheque_date=self.cleaned_data.get('cheque_date'),
            note=self.cleaned_data.get('note') or '',
            actor=actor,
        )


class MonthlyDueQuickForm(forms.Form):
    """Fast list-row form: the month comes from the shared month picker."""

    period = forms.DateField(input_formats=['%Y-%m'], widget=forms.HiddenInput)
    amount = forms.DecimalField(
        label='Amount due', max_digits=12, decimal_places=2,
        min_value=Decimal('0.01'),
    )

    def __init__(self, *args, agent=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.agent = agent

    def clean_period(self):
        period = self.cleaned_data.get('period')
        return period.replace(day=1) if period else period

    def clean(self):
        cleaned = super().clean()
        period = cleaned.get('period')
        if period and self.agent is not None:
            if AgentMonthlyDue.objects.filter(agent=self.agent, period=period).exists():
                self.add_error(
                    'period', f'A monthly due already exists for {period:%B %Y}.',
                )
        return cleaned

    def save(self, agent=None, actor=None):
        return add_monthly_due(
            agent=agent or self.agent,
            period=self.cleaned_data['period'],
            amount_cents=to_cents(self.cleaned_data['amount']),
            actor=actor,
        )


class MonthlyDueReceivedForm(forms.Form):
    """Mark the whole remaining balance of one due as received."""

    received_on = forms.DateField(
        label='Received on',
        widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
    )
    cheque_date = forms.DateField(
        label='Cheque date', required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': INPUT}),
    )

    def __init__(self, *args, due=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.due = due
        if not self.is_bound:
            self.initial.setdefault('received_on', date.today())

    def clean(self):
        cleaned = super().clean()
        if self.due is not None and due_remaining_cents(self.due) <= 0:
            raise ValidationError('This due is already paid.')
        return cleaned

    def save(self, actor=None):
        return record_due_payment(
            due=self.due,
            amount_cents=due_remaining_cents(self.due),
            received_on=self.cleaned_data['received_on'],
            cheque_date=self.cleaned_data.get('cheque_date'),
            note='',
            actor=actor,
        )


class MonthlyDueAmountEditForm(forms.Form):
    """Correct an unpaid due amount; locked once money has been received."""

    amount = forms.DecimalField(
        label='Due amount', max_digits=12, decimal_places=2,
        min_value=Decimal('0.01'),
        widget=forms.TextInput(attrs={
            'class': INPUT, 'inputmode': 'decimal', 'autocomplete': 'off',
            'placeholder': '0.00',
        }),
    )

    def __init__(self, *args, due=None, form_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.due = due
        if form_id:
            for field in self.fields.values():
                field.widget.attrs['form'] = form_id
        if not self.is_bound and due is not None:
            self.initial.setdefault('amount', from_cents(due.amount_cents))

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if self.due is not None and due_paid_cents(self.due):
            raise ValidationError(
                'The amount cannot be changed after a payment has been recorded.'
            )
        return amount

    def save(self, actor=None):
        return update_monthly_due_amount(
            self.due, to_cents(self.cleaned_data['amount']), actor=actor,
        )
