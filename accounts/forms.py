from django import forms

from accounts.models import User
from accounts.passwords import password_rule_error, password_rule_text


INPUT = 'w-full h-10 pl-10 pr-16 rounded-md border border-line-strong bg-white text-sm focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
FORM_INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
PASSWORD_HELP = (
    f'Pilot rule set by the brokerage: {password_rule_text()}. '
    'This rule is pending security review.'
)


class OpenHouseSignatureForm(forms.Form):
    signature = forms.CharField(
        max_length=500, required=False, label='Open house email signature',
        widget=forms.Textarea(attrs={'rows': 3, 'class': FORM_INPUT + ' h-auto py-2'}),
    )


class LoginForm(forms.Form):
    email = forms.EmailField(
        label='Email',
        widget=forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'email', 'placeholder': 'name@cbelite.ca'}),
    )
    password = forms.CharField(
        label='Password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'current-password', 'placeholder': 'Enter password'}),
    )


class AgentLoginForm(forms.Form):
    """Agents sign in with username and password. Email remains an interim option."""

    username = forms.CharField(
        label='Username or email',
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'username',
            'placeholder': 'username',
        }),
    )
    password = forms.CharField(
        label='Password',
        strip=False,
        widget=forms.PasswordInput(attrs={
            'class': INPUT, 'autocomplete': 'current-password',
            'placeholder': 'Enter password',
        }),
    )

    def clean_username(self):
        return self.cleaned_data['username'].strip().lower()


class ChangePasswordForm(forms.Form):
    """An agent changes their own password by proving the current one first."""

    current_password = forms.CharField(
        label='Current password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'current-password'}),
    )
    new_password1 = forms.CharField(
        label='New password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
        help_text=f'{password_rule_text()}. Your password is never displayed or emailed.',
    )
    new_password2 = forms.CharField(
        label='Confirm new password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_current_password(self):
        value = self.cleaned_data['current_password']
        if self.user is None or not self.user.check_password(value):
            raise forms.ValidationError('Your current password is not correct.')
        return value

    def clean_new_password1(self):
        value = self.cleaned_data['new_password1']
        error = password_rule_error(value)
        if error:
            raise forms.ValidationError(error)
        if value == self.cleaned_data.get('current_password'):
            raise forms.ValidationError(
                'Choose a password different from your current one.'
            )
        return value

    def clean_new_password2(self):
        value = self.cleaned_data['new_password2']
        first = self.cleaned_data.get('new_password1')
        if first and value != first:
            raise forms.ValidationError('The passwords do not match.')
        return value


class NewPasswordForm(forms.Form):
    """Set a password from an emailed one-time link (invite or reset)."""

    password1 = forms.CharField(
        label='New password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
        help_text=f'{password_rule_text()}. Your password is never displayed or emailed.',
    )
    password2 = forms.CharField(
        label='Confirm new password',
        strip=False,
        widget=forms.PasswordInput(attrs={'class': INPUT, 'autocomplete': 'new-password'}),
    )

    def clean_password1(self):
        value = self.cleaned_data['password1']
        error = password_rule_error(value)
        if error:
            raise forms.ValidationError(error)
        return value

    def clean_password2(self):
        value = self.cleaned_data['password2']
        first = self.cleaned_data.get('password1')
        if first and value != first:
            raise forms.ValidationError('The passwords do not match.')
        return value


class ForgotPasswordForm(forms.Form):
    identifier = forms.CharField(
        label='Username or email',
        widget=forms.TextInput(attrs={
            'class': INPUT, 'autocomplete': 'username',
            'placeholder': 'username or name@cbelite.ca',
        }),
    )

    def clean_identifier(self):
        return self.cleaned_data['identifier'].strip().lower()


class AgentEmailForm(forms.Form):
    """An agent may save one contact email for verification."""

    email = forms.EmailField(
        label='Email address',
        widget=forms.EmailInput(attrs={
            'class': FORM_INPUT, 'autocomplete': 'email',
            'placeholder': 'name@example.com',
        }),
        help_text='Used only for account notices and password reset after verification.',
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        duplicates = User.objects.filter(email__iexact=email)
        if self.user is not None and self.user.pk:
            duplicates = duplicates.exclude(pk=self.user.pk)
        if duplicates.exists():
            raise forms.ValidationError('Another account already uses that email address.')
        return email


class AgentEmailChangeForm(forms.Form):
    """An administrator requests a new saved email for an agent."""

    new_email = forms.EmailField(
        label='New email address',
        widget=forms.EmailInput(attrs={
            'class': FORM_INPUT, 'autocomplete': 'off',
            'placeholder': 'name@cbelite.ca',
        }),
    )

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_new_email(self):
        email = self.cleaned_data['new_email'].strip().lower()
        if self.user is not None and email == self.user.email:
            raise forms.ValidationError('That is already the saved email.')
        duplicates = User.objects.filter(email__iexact=email)
        if self.user is not None and self.user.pk:
            duplicates = duplicates.exclude(pk=self.user.pk)
        if duplicates.exists():
            raise forms.ValidationError('Another account already uses that email address.')
        return email


class AdminAccountForm(forms.Form):
    """Create another administrator account.

    Admins have no AgentProfile, so the name and login live on ``User``. The
    shared brokerage password rule is enforced here like every other form.
    """

    first_name = forms.CharField(
        label='First name', max_length=100,
        widget=forms.TextInput(attrs={'class': FORM_INPUT, 'autocomplete': 'off'}),
    )
    last_name = forms.CharField(
        label='Last name', max_length=100,
        widget=forms.TextInput(attrs={'class': FORM_INPUT, 'autocomplete': 'off'}),
    )
    email = forms.EmailField(
        label='Email (used as username)',
        widget=forms.EmailInput(attrs={
            'class': FORM_INPUT, 'autocomplete': 'off',
            'placeholder': 'name@cbelite.ca',
        }),
    )
    password1 = forms.CharField(
        label='Password', strip=False,
        widget=forms.PasswordInput(attrs={'class': FORM_INPUT, 'autocomplete': 'new-password'}),
        help_text=PASSWORD_HELP,
    )
    password2 = forms.CharField(
        label='Confirm password', strip=False,
        widget=forms.PasswordInput(attrs={'class': FORM_INPUT, 'autocomplete': 'new-password'}),
    )
    designation = forms.ChoiceField(
        label='Designation', required=False,
        choices=[
            ('administrator', 'Administrator'),
            ('broker', 'Broker'),
        ],
        initial='administrator',
        widget=forms.Select(attrs={'class': FORM_INPUT}),
        help_text='Broker can manage administrators and settings; Administrator has ordinary office access.',
    )

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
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


class AdminDetailsForm(forms.ModelForm):
    """Edit an existing administrator's name and login email."""

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'designation']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': FORM_INPUT, 'autocomplete': 'off'}),
            'last_name': forms.TextInput(attrs={'class': FORM_INPUT, 'autocomplete': 'off'}),
            'email': forms.EmailInput(attrs={'class': FORM_INPUT, 'autocomplete': 'off'}),
            'designation': forms.Select(attrs={'class': FORM_INPUT}),
        }
        labels = {
            'email': 'Email (used as username)',
            'designation': 'Designation',
        }
        help_texts = {
            'designation': 'Broker can manage administrators and settings; Administrator has ordinary office access.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['designation'].choices = [
            ('administrator', 'Administrator'),
            ('broker', 'Broker'),
        ]
        self.fields['designation'].required = False

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        duplicates = User.objects.filter(email__iexact=email)
        if self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError('An account already uses that email address.')
        return email

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('designation') and self.instance.pk:
            cleaned['designation'] = self.instance.designation or 'administrator'
        if cleaned.get('designation') not in {'administrator', 'broker'}:
            cleaned['designation'] = self.instance.designation or 'administrator'
        return cleaned


class AdminPasswordForm(forms.Form):
    """Admin-only password replacement. No stored password is ever displayed."""

    password1 = forms.CharField(
        label='New password', strip=False,
        widget=forms.PasswordInput(attrs={'class': FORM_INPUT, 'autocomplete': 'new-password'}),
        help_text=PASSWORD_HELP,
    )
    password2 = forms.CharField(
        label='Confirm new password', strip=False,
        widget=forms.PasswordInput(attrs={'class': FORM_INPUT, 'autocomplete': 'new-password'}),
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
