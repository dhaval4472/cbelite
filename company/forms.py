from django import forms

from company.models import (
    EsignProfile, MemberProfile, Office, Permission, Region, Role,
)

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class RegionForm(forms.ModelForm):
    class Meta:
        model = Region
        fields = ['name', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'is_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
        }


class OfficeForm(forms.ModelForm):
    class Meta:
        model = Office
        fields = [
            'name', 'region', 'is_active', 'address', 'city', 'province',
            'postal_code', 'country', 'phone', 'time_zone',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'region': forms.Select(attrs={'class': SELECT}),
            'is_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
            'address': forms.TextInput(attrs={'class': INPUT}),
            'city': forms.TextInput(attrs={'class': INPUT}),
            'province': forms.TextInput(attrs={'class': INPUT}),
            'postal_code': forms.TextInput(attrs={'class': INPUT}),
            'country': forms.TextInput(attrs={'class': INPUT}),
            'phone': forms.TextInput(attrs={'class': INPUT}),
            'time_zone': forms.TextInput(attrs={'class': INPUT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from django.db.models import Q
        self.fields['region'].queryset = Region.objects.filter(
            Q(is_active=True) | Q(pk=self.instance.region_id),
        )


class RoleForm(forms.ModelForm):
    permissions = forms.ModelMultipleChoiceField(
        queryset=Permission.objects.all(), required=False,
    )

    class Meta:
        model = Role
        fields = ['name', 'is_active', 'permissions']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'is_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
        }


class EsignProfileForm(forms.ModelForm):
    permissions = forms.ModelMultipleChoiceField(
        queryset=Permission.objects.all(), required=False,
    )

    class Meta:
        model = EsignProfile
        fields = ['name', 'is_active', 'permissions']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT}),
            'is_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
        }


class MemberProfileForm(forms.ModelForm):
    """Access scope assigned from the existing Add/Edit Agent page."""

    class Meta:
        model = MemberProfile
        fields = ['brokerage_role', 'access_level', 'regions', 'offices', 'esign_profile']
        widgets = {
            'brokerage_role': forms.Select(attrs={'class': SELECT}),
            'access_level': forms.Select(attrs={'class': SELECT}),
            'regions': forms.SelectMultiple(attrs={'class': SELECT, 'size': '5'}),
            'offices': forms.SelectMultiple(attrs={'class': SELECT, 'size': '5'}),
            'esign_profile': forms.Select(attrs={'class': SELECT}),
        }
        labels = {
            'brokerage_role': 'Brokerage role',
            'access_level': 'Access level',
            'regions': 'Applicable regions',
            'offices': 'Applicable offices',
            'esign_profile': 'E-signature profile',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['access_level'].required = False
        self.fields['access_level'].help_text = (
            'Contributor is the most restrictive default. Company access never '
            'widens an agent beyond their assigned files.'
        )
        self.fields['brokerage_role'].queryset = Role.objects.filter(is_active=True)
        self.fields['esign_profile'].queryset = EsignProfile.objects.filter(is_active=True)
        self.fields['regions'].queryset = Region.objects.filter(is_active=True)
        self.fields['offices'].queryset = Office.objects.filter(is_active=True)
        self.fields['regions'].required = False
        self.fields['offices'].required = False
        self.fields['brokerage_role'].required = False
        self.fields['esign_profile'].required = False

    def clean_access_level(self):
        return self.cleaned_data.get('access_level') or 'contributor'

    def clean(self):
        cleaned = super().clean()
        level = cleaned.get('access_level') or 'contributor'
        if level == 'region' and not cleaned.get('regions'):
            self.add_error('regions', 'Choose at least one region for Region access.')
        if level == 'office' and not cleaned.get('offices'):
            self.add_error('offices', 'Choose at least one office for Office access.')
        return cleaned
