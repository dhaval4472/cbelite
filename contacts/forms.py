from django import forms

from contacts.models import Contact, FileContact

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT


class ContactFieldsForm(forms.ModelForm):
    """Short transaction contact form: one phone field, no birthday, no duplicate mobile field.

    Legacy Contact.mobile and Contact.dob values remain on the model and are
    preserved because omitted form fields are never overwritten.
    """

    class Meta:
        model = Contact
        fields = [
            'first_name', 'last_name', 'company', 'address', 'city',
            'country', 'province', 'postal_code', 'phone', 'email',
        ]
        widgets = {
            field: forms.TextInput(attrs={'class': INPUT})
            for field in [
                'first_name', 'last_name', 'company', 'address', 'city',
                'country', 'province', 'postal_code', 'phone', 'email',
            ]
        }
        widgets['company'] = forms.TextInput(attrs={'class': INPUT, 'data-company-field': 'true'})
        widgets['address'] = forms.TextInput(attrs={
            'class': INPUT, 'data-address-suggest': 'true', 'autocomplete': 'off',
        })
        widgets['phone'] = forms.TextInput(attrs={'class': INPUT, 'inputmode': 'tel', 'autocomplete': 'tel'})
        widgets['email'] = forms.EmailInput(attrs={'class': INPUT, 'autocomplete': 'email'})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['first_name'].label = 'First Name'
        self.fields['last_name'].label = 'Last Name'
        self.fields['phone'].label = 'Phone'
        self.fields['address'].label = 'Street address'
        self.fields['province'].label = 'Province'
        self.fields['postal_code'].label = 'Postal code'
        self.fields['country'].label = 'Country'

    def save(self, commit=True):
        contact = super().save(commit=False)
        if commit:
            contact.save()
            self.save_m2m()
        return contact


NEW_FILE_CONTACT_ROLES = [
    ('buyer', 'Buyer'),
    ('seller', 'Seller'),
    ('lawyer_buyer', 'Lawyer — Buyer Side'),
    ('lawyer_seller', 'Lawyer — Seller Side'),
    ('lawyer_dual', 'Lawyer — Dual'),
    ('lawyer_builder', "Builder's Lawyer"),
    ('opposite_brokerage', 'Opposite Brokerage'),
    ('builder', 'Builder'),
]


class RoleChoiceForm(forms.Form):
    role = forms.ChoiceField(
        label='Contact Type', choices=NEW_FILE_CONTACT_ROLES,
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
        initial='link',
        choices=[
            ('link', 'Attach the selected saved office contact directly'),
            ('new', 'Create a new contact from the details below'),
            ('link_crm', 'Attach the selected private CRM contact to this file'),
        ],
        widget=forms.HiddenInput,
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
        # Manual entry in the same form is a new contact. A selected saved
        # office or CRM contact attaches directly on one Save without a second
        # create-versus-attach confirmation step.
        if mode == 'link' and not cleaned.get('source_contact'):
            cleaned['link_mode'] = 'new'
        elif mode == 'link_crm' and not cleaned.get('crm_source_contact'):
            cleaned['link_mode'] = 'new'
        elif cleaned.get('source_contact'):
            cleaned['link_mode'] = 'link'
        elif cleaned.get('crm_source_contact'):
            cleaned['link_mode'] = 'link_crm'
        return cleaned


class FileContactEditForm(forms.Form):
    role = forms.ChoiceField(
        label='Contact Type', choices=FileContact.ROLE_CHOICES,
        widget=forms.Select(attrs={'class': SELECT, 'data-contact-role-select': 'true'}),
    )

    def __init__(self, *args, current_role='', **kwargs):
        super().__init__(*args, **kwargs)
        choices = list(NEW_FILE_CONTACT_ROLES)
        if current_role and current_role not in {value for value, _ in choices}:
            legacy_label = dict(FileContact.ROLE_CHOICES).get(current_role, current_role)
            choices.append((current_role, f'Legacy — {legacy_label}'))
        self.fields['role'].choices = choices
    scope = forms.ChoiceField(
        label='Apply changes to',
        choices=[
            ('this_file', 'This file only (preserves history on other files)'),
            ('address_book', 'Reusable contact and this file'),
        ],
        widget=forms.RadioSelect,
        initial='this_file',
    )
