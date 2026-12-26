from django import forms

from company.models import Office, Permission, Region, Role
from transactions.models import DealType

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
            'address': forms.TextInput(attrs={'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off'}),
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


class DealTypeForm(forms.ModelForm):
    """Add or rename one dynamic Deal Type; key is assigned once by the server."""

    class Meta:
        model = DealType
        fields = ['name', 'office_only']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'autocomplete': 'off', 'placeholder': 'Deal Type Name'}),
            'office_only': forms.CheckboxInput(attrs={'class': 'w-4 h-4 accent-accent'}),
        }
        labels = {
            'name': 'Deal Type Name',
            'office_only': 'Office only',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields['name'].initial = self.instance.name

    def clean_name(self):
        name = ' '.join((self.cleaned_data.get('name') or '').split()).strip()
        if not name:
            raise forms.ValidationError('Deal Type Name is required.')
        duplicates = self._meta.model.objects.filter(name__iexact=name)
        if self.instance and self.instance.pk:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise forms.ValidationError('A Deal Type with that name already exists.')
        return name
