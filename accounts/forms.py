from django import forms

from accounts.passwords import password_rule_error, password_rule_text


INPUT = 'w-full h-10 pl-10 pr-16 rounded-md border border-line-strong bg-white text-sm focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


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


class AgentStatusForm(forms.ModelForm):
    """The only profile field an agent may change on their own page."""

    class Meta:
        from agents.models import AgentProfile
        model = AgentProfile
        fields = ['status']
