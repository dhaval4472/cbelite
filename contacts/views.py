from django.contrib import messages
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from contacts.forms import (
    ContactFieldsForm, FileContactEditForm, RoleChoiceForm, SavedContactForm,
)
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from core.mixins import AdminRequiredMixin
from core.models import AuditLog
from transactions.models import TransactionFile
from transactions.services import files_for_user


def _require_admin(request):
    return request.user.is_authenticated and request.user.role == 'admin'


def _file_for_contact_management(request, pk):
    """Admins manage any file; agents only their assigned files."""
    if not request.user.is_authenticated:
        return None, redirect('admin_login')
    role = getattr(request.user, 'role', None)
    if role == 'admin':
        file = get_object_or_404(TransactionFile, pk=pk)
        if file.status == 'void':
            messages.error(request, 'Voided files cannot be changed.')
            return None, redirect('file_list')
        return file, None
    if role == 'agent':
        file = get_object_or_404(files_for_user(request.user), pk=pk)
        return file, None
    return None, redirect('admin_login')


def _contacts_visible_to(request, file):
    """Shared contacts visible for matching: all for admins, assigned-file contacts for agents."""
    if request.user.role == 'admin':
        return Contact.objects.all()
    file_ids = files_for_user(request.user).values_list('pk', flat=True)
    return Contact.objects.filter(file_links__file_id__in=file_ids).distinct()


def _configure_opposite_brokerage(contact_form, is_opposite):
    """Make the brokerage name the first, required field for this role."""
    if not is_opposite:
        return
    contact_form.fields['company'].label = 'Brokerage Name'
    contact_form.fields['company'].required = True
    contact_form.fields['company'].error_messages['required'] = (
        'Enter the brokerage name for an Opposite Brokerage contact.'
    )


def contact_picker(request, pk):
    """HTMX / JSON-fragment picker: search contacts this user may match."""
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return denied
    q = request.GET.get('q', '').strip()
    contacts = _contacts_visible_to(request, file)
    if q:
        contacts = contacts.filter(
            Q(first_name__icontains=q) | Q(last_name__icontains=q)
            | Q(company__icontains=q) | Q(email__icontains=q)
            | Q(phone__icontains=q) | Q(mobile__icontains=q)
        )
    return render(request, 'contacts/partials/contact_picker.html', {
        'file': file, 'contacts': contacts.order_by(
            'company', 'last_name', 'first_name', 'pk',
        )[:20], 'q': q,
    })


def file_contact_add(request, pk):
    """Add a contact to an assigned file.

    Admins can search the full contact book; agents can match against contacts
    already attached to their assigned files. A selected saved contact can be
    attached directly, or used as prefill for a new shared contact.
    """
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return denied
    saved_contacts = list(
        _contacts_visible_to(request, file).order_by(
            'company', 'last_name', 'first_name', 'pk',
        )
    )
    role_form = RoleChoiceForm(request.POST or None)
    contact_form = ContactFieldsForm(request.POST or None)
    saved_contact_form = SavedContactForm(
        request.POST or None, contacts=Contact.objects.filter(
            pk__in=[contact.pk for contact in saved_contacts],
        ),
    )
    saved_contact_form.fields['source_contact'].widget.contact_details = {
        str(contact.pk): {
            field: (
                getattr(contact, field).isoformat()
                if field == 'dob' and getattr(contact, field) else getattr(contact, field)
            )
            for field in ContactFieldsForm.Meta.fields
        }
        for contact in saved_contacts
    }

    role_value = request.POST.get('role', '') if request.method == 'POST' else ''
    opposite_brokerage = role_value == 'opposite_brokerage'
    _configure_opposite_brokerage(contact_form, opposite_brokerage)
    link_mode = (request.POST.get('link_mode') or 'new') if request.method == 'POST' else 'new'

    role_valid = request.method == 'POST' and role_form.is_valid()
    saved_valid = request.method == 'POST' and saved_contact_form.is_valid()
    source = (
        saved_contact_form.cleaned_data.get('source_contact')
        if saved_valid else None
    )
    linking_existing = link_mode == 'link' and source is not None
    contact_valid = linking_existing or (
        request.method == 'POST' and contact_form.is_valid()
    )
    forms_valid = role_valid and saved_valid and contact_valid
    if forms_valid and not linking_existing and opposite_brokerage \
            and not (contact_form.cleaned_data.get('company') or '').strip():
        contact_form.add_error('company', 'Enter the brokerage name for an Opposite Brokerage contact.')
        forms_valid = False

    if forms_valid:
        role = role_form.cleaned_data['role']
        if linking_existing:
            contact = source
        else:
            # A saved contact is only a prefill source in create mode. Saving
            # creates a new reusable contact from the submitted fields.
            contact = contact_form.save()

        link = FileContact(file=file, contact=contact, role=role)
        link.apply_snapshot()
        link.save()
        changed_sides = ensure_billing_sides(file)
        detail = f'{link.get_role_display()} — {link.snapshot_display_name}'
        if linking_existing:
            detail += f' (linked existing contact #{contact.pk})'
        elif source:
            detail += f' (prefilled from contact #{source.pk})'
        AuditLog.record(request.user, 'Contact added to file', 'TransactionFile', file.pk, detail)
        if changed_sides:
            AuditLog.record(request.user, 'Billing side assignment updated', 'TransactionFile', file.pk,
                            f'{file.file_number} — refreshed {", ".join(changed_sides)} side assignment')
        messages.success(request, 'Contact added to this file.')
        if request.POST.get('add_another'):
            return redirect('file_contact_add', pk=file.pk)
        if request.user.role == 'agent':
            return redirect(f"/my-files/{file.pk}/?tab=contacts")
        return redirect(f"{file.get_absolute_url()}?tab=contacts")

    return render(request, 'contacts/contact_form.html', {
        'file': file,
        'role_form': role_form,
        'contact_form': contact_form,
        'saved_contact_form': saved_contact_form,
        'opposite_brokerage': opposite_brokerage,
        'agent_view': request.user.role == 'agent',
    })


def file_contact_edit(request, pk, fc_pk):
    if not _require_admin(request):
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status == 'void':
        messages.error(request, 'Voided files cannot be changed.')
        return redirect('file_list')
    link = get_object_or_404(FileContact, pk=fc_pk, file=file)

    edit_form = FileContactEditForm(request.POST or None, initial={
        'role': link.role, 'scope': 'this_file',
    })
    initial = {field: getattr(link, f'snapshot_{field}') for field in ContactFieldsForm.Meta.fields}
    contact_form = ContactFieldsForm(request.POST or None, initial=initial)

    role_value = request.POST.get('role', '') if request.method == 'POST' else edit_form.initial['role']
    opposite_brokerage = role_value == 'opposite_brokerage'
    _configure_opposite_brokerage(contact_form, opposite_brokerage)

    forms_valid = (
        request.method == 'POST' and edit_form.is_valid() and contact_form.is_valid()
    )
    if forms_valid and opposite_brokerage \
            and not (contact_form.cleaned_data.get('company') or '').strip():
        contact_form.add_error('company', 'Enter the brokerage name for an Opposite Brokerage contact.')
        forms_valid = False

    if forms_valid:
        scope = edit_form.cleaned_data['scope']
        link.role = edit_form.cleaned_data['role']
        for field in ContactFieldsForm.Meta.fields:
            setattr(link, f'snapshot_{field}', contact_form.cleaned_data[field])
        link.save()
        if scope == 'address_book':
            old_dob = link.contact.dob
            for field in ContactFieldsForm.Meta.fields:
                setattr(link.contact, field, contact_form.cleaned_data[field])
            if link.contact.dob and link.contact.dob != old_dob:
                link.contact.dob_year_known = True
            link.contact.save()
            explanation = 'Updated this file and the reusable address-book contact. Other file snapshots were left unchanged.'
        else:
            explanation = 'Updated this file only. Other files and the address-book contact were left unchanged.'
        changed_sides = ensure_billing_sides(file)
        AuditLog.record(request.user, 'File contact updated', 'FileContact', link.pk, explanation)
        if changed_sides:
            AuditLog.record(request.user, 'Billing side assignment updated', 'TransactionFile', file.pk,
                            f'{file.file_number} — refreshed {", ".join(changed_sides)} side assignment')
        messages.success(request, explanation)
        return redirect(f"{file.get_absolute_url()}?tab=contacts")

    return render(request, 'contacts/contact_form.html', {
        'file': file, 'link': link, 'editing': True,
        'edit_form': edit_form, 'contact_form': contact_form,
        'opposite_brokerage': opposite_brokerage,
    })
