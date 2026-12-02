from django import forms
from django.conf import settings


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


class AgentStatusForm(forms.ModelForm):
    """The only field an agent may change on their own profile."""

    class Meta:
        from agents.models import AgentProfile
        model = AgentProfile
        fields = ['status']
