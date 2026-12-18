from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from contacts.forms import (
    ContactFieldsForm, FileContactEditForm, RoleChoiceForm, SavedContactForm,
)
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from crm.models import CrmContact
from crm.services import find_crm_duplicates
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

    Admins use the full shared office contact book. Agents can match shared
    contacts already on their assigned files, select one of their own private
    CRM contacts, or create a new contact from entered details. A newly entered
    person is added to that agent's private CRM with duplicate review; private
    CRM notes are never copied into the shared office contact.
    """
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return denied
    is_agent = request.user.role == 'agent'
    agent = getattr(request.user, 'agent_profile', None) if is_agent else None
    saved_contacts = list(
        _contacts_visible_to(request, file).order_by(
            'company', 'last_name', 'first_name', 'pk',
        )
    )
    crm_contacts = list(
        CrmContact.objects.filter(
            agent=agent, voided_at__isnull=True, archived_at__isnull=True,
        ).order_by('name', 'pk')
    ) if agent is not None else []
    role_form = RoleChoiceForm(request.POST or None)
    contact_form = ContactFieldsForm(request.POST or None)
    saved_contact_form = SavedContactForm(
        request.POST or None,
        contacts=Contact.objects.filter(pk__in=[contact.pk for contact in saved_contacts]),
        crm_contacts=CrmContact.objects.filter(
            pk__in=[contact.pk for contact in crm_contacts],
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
    saved_contact_form.fields['crm_source_contact'].widget.contact_details = {
        str(contact.pk): {
            'first_name': '',
            'last_name': contact.name[:100],
            'company': '',
            'address': contact.address or '',
            'city': '',
            'country': '',
            'province': '',
            'postal_code': '',
            'phone': contact.phone or '',
            'mobile': '',
            'email': contact.email or '',
            'dob': contact.birthday.isoformat() if contact.birthday else '',
        }
        for contact in crm_contacts
    }

    role_value = request.POST.get('role', '') if request.method == 'POST' else ''
    opposite_brokerage = role_value == 'opposite_brokerage'
    _configure_opposite_brokerage(contact_form, opposite_brokerage)
    link_mode = (request.POST.get('link_mode') or 'new') if request.method == 'POST' else 'new'

    role_valid = request.method == 'POST' and role_form.is_valid()
    saved_valid = request.method == 'POST' and saved_contact_form.is_valid()
    source = saved_contact_form.cleaned_data.get('source_contact') if saved_valid else None
    source_crm = (
        saved_contact_form.cleaned_data.get('crm_source_contact') if saved_valid else None
    )
    if source_crm is not None and (agent is None or source_crm.agent_id != agent.pk):
        saved_valid = False
        saved_contact_form.add_error('crm_source_contact', 'That CRM contact is not available.')
    linking_existing = link_mode == 'link' and source is not None
    linking_crm = link_mode == 'link_crm' and source_crm is not None
    contact_valid = (linking_existing or linking_crm) or (
        request.method == 'POST' and contact_form.is_valid()
    )
    forms_valid = role_valid and saved_valid and contact_valid
    if forms_valid and not linking_existing and not linking_crm and opposite_brokerage \
            and not (contact_form.cleaned_data.get('company') or '').strip():
        contact_form.add_error('company', 'Enter the brokerage name for an Opposite Brokerage contact.')
        forms_valid = False

    crm_duplicate_matches = []
    if forms_valid and agent is not None and not linking_existing and not linking_crm:
        full_name = (
            f"{contact_form.cleaned_data.get('first_name', '')} "
            f"{contact_form.cleaned_data.get('last_name', '')}"
        ).strip() or contact_form.cleaned_data.get('company', '')
        crm_duplicate_matches = find_crm_duplicates(
            agent,
            name=full_name,
            email=contact_form.cleaned_data.get('email', ''),
            phone=(
                contact_form.cleaned_data.get('phone', '')
                or contact_form.cleaned_data.get('mobile', '')
            ),
        )
        if crm_duplicate_matches and request.POST.get('confirm_duplicate_crm_contact') != '1':
            contact_form.add_error(
                None,
                'A similar private CRM contact already exists. Review the match below, '
                'select that CRM contact to link instead, or confirm you want a new contact.',
            )
            forms_valid = False

    if forms_valid:
        role = role_form.cleaned_data['role']
        with transaction.atomic():
            if linking_existing:
                contact = source
            elif linking_crm:
                # Link to an existing shared contact when this CRM contact was
                # already mapped, otherwise create a public shared copy with no
                # private notes copied.
                contact = source_crm.linked_contact
                if contact is None:
                    contact = Contact.objects.create(
                        first_name='',
                        last_name=source_crm.name[:100],
                        email=source_crm.email,
                        phone=source_crm.phone,
                        address=source_crm.address,
                        dob=source_crm.birthday,
                    )
                    source_crm.linked_contact = contact
                    source_crm.save(update_fields=['linked_contact', 'updated_at'])
            else:
                contact = contact_form.save()
                if agent is not None:
                    # Add the newly entered person to the agent's private CRM
                    # as a linked public record; no file role/notes leak into CRM.
                    new_crm = CrmContact.objects.create(
                        agent=agent,
                        name=contact.display_name[:150],
                        email=contact.email,
                        phone=contact.phone or contact.mobile,
                        address=contact.address,
                        birthday=contact.dob,
                        classification='lead',
                        source='personal',
                        linked_contact=contact,
                        created_by=request.user,
                    )
                    from core.models import AuditLog as _Audit
                    _Audit.record(
                        request.user, 'CRM contact created from file', 'CRMContact',
                        new_crm.pk,
                        'Private CRM contact created from a file contact; details are not audited.',
                    )

            link = FileContact(file=file, contact=contact, role=role)
            link.apply_snapshot()
            link.save()
            changed_sides = ensure_billing_sides(file)
            detail = f'{link.get_role_display()} — {link.snapshot_display_name}'
            if linking_existing:
                detail += f' (linked existing contact #{contact.pk})'
            elif linking_crm:
                detail += f' (linked private CRM contact #{source_crm.pk})'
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
        'agent_view': is_agent,
        'crm_duplicate_matches': crm_duplicate_matches,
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
