from django import forms

from contacts.models import Contact, FileContact

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT


class ContactFieldsForm(forms.ModelForm):
    """All requested contact fields. Excludes unrequested legacy fields."""

    class Meta:
        model = Contact
        fields = [
            'first_name', 'last_name', 'company', 'address', 'city',
            'country', 'province', 'postal_code', 'phone', 'mobile', 'email',
            'dob',
        ]
        widgets = {
            field: forms.TextInput(attrs={'class': INPUT})
            for field in [
                'first_name', 'last_name', 'company', 'address', 'city',
                'country', 'province', 'postal_code', 'phone', 'mobile', 'email',
            ]
        }
        widgets['company'] = forms.TextInput(attrs={'class': INPUT, 'data-company-field': 'true'})
        widgets['dob'] = forms.DateInput(attrs={'class': INPUT, 'type': 'date'})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['first_name'].label = 'First Name'
        self.fields['last_name'].label = 'Last Name'
        self.fields['email'].widget.input_type = 'email'
        self.fields['dob'].label = 'Date of Birth'
        self.fields['dob'].help_text = 'Optional. Used only for birthday reminders.'
        self._original_dob = self.instance.dob if self.instance.pk else None

    def save(self, commit=True):
        contact = super().save(commit=False)
        # A date newly entered by an administrator includes a real year. A
        # month/day-only Google birthday keeps its placeholder year when an
        # unrelated field is edited.
        if contact.dob and contact.dob != self._original_dob:
            contact.dob_year_known = True
        if commit:
            contact.save()
            self.save_m2m()
        return contact


class RoleChoiceForm(forms.Form):
    role = forms.ChoiceField(
        label='Contact Type', choices=FileContact.MANUAL_ROLE_CHOICES,
        widget=forms.Select(attrs={'class': SELECT, 'data-contact-role-select': 'true'}),
    )


class ContactSourceSelect(forms.Select):
    """Carries each saved contact's details so the form can be prefilled in the browser."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.contact_details = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        details = self.contact_details.get(str(value)) if value else None
        if details:
            for field, detail in details.items():
                option['attrs'][f'data-{field.replace("_", "-")}'] = detail
        return option


class CrmContactSourceSelect(ContactSourceSelect):
    """Carries a private CRM contact's public fields for the shared contact form.

    Notes, role tags, priority level and lifecycle status are deliberately not
    carried into the shared office contact.
    """


class SavedContactForm(forms.Form):
    source_contact = forms.ModelChoiceField(
        label='Start from a saved office contact (optional)',
        queryset=Contact.objects.all(),
        required=False,
        empty_label='— Enter details below —',
        widget=ContactSourceSelect(attrs={'class': SELECT, 'data-contact-source': 'true'}),
    )
    crm_source_contact = forms.ModelChoiceField(
        label='Start from one of your CRM contacts (optional)',
        queryset=None,
        required=False,
        empty_label='— No private CRM contact selected —',
        widget=CrmContactSourceSelect(attrs={'class': SELECT, 'data-contact-source': 'true'}),
    )
    link_mode = forms.ChoiceField(
        label='When a saved contact is selected',
        required=False,
        initial='new',
        choices=[
            ('new', 'Create a new contact from the details below'),
            ('link', 'Attach the selected saved office contact directly'),
            ('link_crm', 'Attach the selected private CRM contact to this file'),
        ],
        widget=forms.RadioSelect,
    )

    def __init__(self, *args, contacts=None, crm_contacts=None, **kwargs):
        super().__init__(*args, **kwargs)
        from crm.models import CrmContact
        self.fields['crm_source_contact'].queryset = (
            crm_contacts if crm_contacts is not None else CrmContact.objects.none()
        )
        if contacts is not None:
            self.fields['source_contact'].queryset = contacts

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get('link_mode')
        if mode == 'link' and not cleaned.get('source_contact'):
            self.add_error(
                'source_contact',
                'Choose a saved office contact to attach directly, or choose to create a new contact.',
            )
        if mode == 'link_crm' and not cleaned.get('crm_source_contact'):
            self.add_error(
                'crm_source_contact',
                'Choose a private CRM contact to attach, or choose to create a new contact.',
            )
        return cleaned


class FileContactEditForm(forms.Form):
    role = forms.ChoiceField(
        label='Contact Type', choices=FileContact.ROLE_CHOICES,
        widget=forms.Select(attrs={'class': SELECT, 'data-contact-role-select': 'true'}),
    )
    scope = forms.ChoiceField(
        label='Apply changes to',
        choices=[
            ('this_file', 'This file only (preserves history on other files)'),
            ('address_book', 'Reusable contact and this file'),
        ],
        widget=forms.RadioSelect,
        initial='this_file',
    )
