from django.contrib import messages
from django.db import transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.http import Http404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.shortcuts import get_object_or_404, redirect, render

from contacts.forms import (
    ContactFieldsForm, FileContactEditForm, RoleChoiceForm, SavedContactForm,
)
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from contacts.services import can_add_file_contacts, crm_file_fields, office_payer_names, shared_crm_contact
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
        if not can_add_file_contacts(request.user, file):
            raise Http404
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


LAWYER_ROLES = {'lawyer_buyer', 'lawyer_seller', 'lawyer_dual', 'lawyer_builder'}
CONTACT_ROLE_GROUPS = {
    'buyer': {'buyer'},
    'seller': {'seller'},
    'lawyer_buyer': LAWYER_ROLES,
    'lawyer_seller': LAWYER_ROLES,
    'lawyer_dual': LAWYER_ROLES,
    'lawyer_builder': LAWYER_ROLES,
    'opposite_brokerage': {'opposite_brokerage'},
    'builder': {'builder'},
}


def _contacts_for_role(queryset, role):
    """Narrow saved-contact suggestions to the selected professional role.

    Buyer/seller roles stay open to all visible people so the same person can
    be attached on both sides with separate role links (C09). Professional
    roles show contacts with matching file role history plus reusable contacts
    that have no role history yet; a buyer-only contact is not suggested as a
    lawyer or opposite brokerage. Suggestions are UI guidance only — every
    attachment still obeys visibility and duplicate checks on the server.
    """
    roles = CONTACT_ROLE_GROUPS.get(role or '')
    if not roles:
        return queryset
    if role in {'buyer', 'seller'}:
        return queryset
    # A professional's history role lives on FileContact; preserve files' own
    # snapshots while reusing the professional record for future attachments.
    return queryset.filter(
        Q(file_links__isnull=True) | Q(file_links__role__in=roles),
    ).distinct()


def _duplicate_contact_matches(queryset, *, name, email, phone, company, exclude_pk=None):
    name = (name or '').strip()
    email = (email or '').strip()
    phone = (phone or '').strip()
    company = (company or '').strip()
    q = Q()
    if email:
        q |= Q(email__iexact=email)
    if phone:
        q |= Q(phone__iexact=phone) | Q(mobile__iexact=phone)
    if name:
        # Compare the display name using the submitted tokens.
        for token in [part for part in name.split() if part]:
            q &= (Q(first_name__icontains=token) | Q(last_name__icontains=token) | Q(company__icontains=token))
        if company:
            q |= Q(company__icontains=company) & (
                Q(first_name__icontains=name.split()[0]) if name.split() else Q(pk__in=[])
            )
    if q:
        matches = queryset.filter(q)
    else:
        matches = queryset.none()
    if exclude_pk:
        matches = matches.exclude(pk=exclude_pk)
    return list(matches.order_by('company', 'last_name', 'first_name', 'pk')[:8])


def _snapshot_form_from_contact(form, contact):
    """Use server-side Contact values for prefilled saved contacts."""
    return contact


def build_contact_add_modal_context(request, pk, role_value=''):
    """Context for the small Add Contact popup on the file Contacts tab."""
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return None
    is_agent = request.user.role == 'agent'
    agent = getattr(request.user, 'agent_profile', None) if is_agent else None
    saved_contacts = list(
        _contacts_for_role(
            _contacts_visible_to(request, file), role_value or 'buyer',
        ).order_by(
            'company', 'last_name', 'first_name', 'pk',
        )
    )
    crm_contacts = list(
        CrmContact.objects.filter(
            agent=agent, voided_at__isnull=True, archived_at__isnull=True,
        ).order_by('name', 'pk')
    ) if agent is not None else []
    role_form = RoleChoiceForm(initial={'role': role_value or 'buyer'})
    contact_form = ContactFieldsForm()
    saved_contact_form = SavedContactForm(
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
        str(person.pk): crm_file_fields(person) for person in crm_contacts
    }
    return {
        'file': file,
        'role_form': role_form,
        'contact_form': contact_form,
        'saved_contact_form': saved_contact_form,
        'opposite_brokerage': role_value == 'opposite_brokerage',
        'agent_view': is_agent,
        'crm_duplicate_matches': [],
        'contact_duplicate_matches': [],
        'contact_modal_mode': 'add',
        'role_value': role_value or 'buyer',
        'suggest_url': '/address-suggestions/',
    }


def build_contact_edit_modal_context(request, pk, fc_pk):
    """Context for the prefilled Edit Contact popup on Contacts tab."""
    if not _require_admin(request):
        return None
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status == 'void':
        return None
    link = get_object_or_404(FileContact, pk=fc_pk, file=file)
    edit_form = FileContactEditForm(
        request.POST or None, current_role=link.role, initial={
            'role': link.role, 'scope': 'this_file',
        },
    )
    initial = {field: getattr(link, f'snapshot_{field}') for field in ContactFieldsForm.Meta.fields}
    contact_form = ContactFieldsForm(request.POST or None, initial=initial)
    role_value = request.POST.get('role', '') if request.method == 'POST' else link.role
    opposite_brokerage = role_value == 'opposite_brokerage'
    _configure_opposite_brokerage(contact_form, opposite_brokerage)
    return {
        'file': file,
        'link': link,
        'editing': True,
        'edit_form': edit_form,
        'contact_form': contact_form,
        'opposite_brokerage': opposite_brokerage,
        'contact_modal_mode': 'edit',
        'role_value': role_value,
        'suggest_url': '/address-suggestions/',
    }


@never_cache
@require_GET
def contact_picker(request, pk):
    """HTMX / JSON-fragment picker: search contacts this user may match."""
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return denied
    q = ' '.join(request.GET.get('q', '').split())[:200]
    role = (request.GET.get('role') or '').strip()
    contacts = _contacts_for_role(_contacts_visible_to(request, file), role)
    people = []
    if request.user.role == 'agent':
        owned = CrmContact.objects.filter(agent=request.user.agent_profile,
                                          voided_at=None, archived_at=None)
        if q:
            owned = owned.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q))
            contacts = contacts.exclude(pk__in=owned.filter(linked_contact__isnull=False)
                                        .values('linked_contact_id'))
        else:
            contacts = contacts.none()
        people = list(owned.order_by('name', 'pk')[:20])
    if q:
        contacts = contacts.annotate(full_name=Concat('first_name', Value(' '), 'last_name')).filter(
            Q(full_name__icontains=q)
            | Q(company__icontains=q) | Q(email__icontains=q)
            | Q(phone__icontains=q) | Q(mobile__icontains=q)
        )
    contacts = list(contacts.order_by('company', 'last_name', 'first_name', 'pk')[:20])
    payers = []
    if _require_admin(request) and q and role in {'buyer', 'seller'}:
        # An office user can choose a recorded name and fill in the details.
        # A cheque alone never makes a person a buyer or a seller.
        seen = {f'{c.first_name} {c.last_name}'.strip().casefold() for c in contacts}
        seen.update(c.company.casefold() for c in contacts)
        for name in office_payer_names(request.user, q):
            if name.casefold() in seen:
                continue
            first, *last = name.rsplit(None, 1)
            if len(first) <= 100 and (not last or len(last[0]) <= 100):
                payers.append({'name': name, 'first': first, 'last': last[0] if last else ''})
                seen.add(name.casefold())
    return render(request, 'contacts/partials/contact_picker.html', {
        'file': file, 'crm_matches': people, 'contacts': contacts, 'payer_matches': payers[:10], 'q': q,
    })


@transaction.atomic
def file_contact_add(request, pk):
    """Add a contact to an assigned file.

    Admins use the full shared office contact book. Agents can match shared
    contacts already on their assigned files, select one of their own private
    CRM contacts, or create a new contact from entered details. A newly entered
    buyer or seller can also be saved to the agent’s CRM with duplicate review. Private
    CRM notes are never copied into the shared office contact.
    """
    file, denied = _file_for_contact_management(request, pk)
    if denied:
        return denied
    is_agent = request.user.role == 'agent'
    agent = getattr(request.user, 'agent_profile', None) if is_agent else None
    role_value = request.POST.get('role', '') if request.method == 'POST' else request.GET.get('role', '')
    saved_contacts = list(
        _contacts_for_role(_contacts_visible_to(request, file), role_value).order_by(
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
        str(person.pk): crm_file_fields(person) for person in crm_contacts
    }

    opposite_brokerage = role_value == 'opposite_brokerage'
    _configure_opposite_brokerage(contact_form, opposite_brokerage)
    link_mode = (request.POST.get('link_mode') or 'link') if request.method == 'POST' else 'link'

    role_valid = request.method == 'POST' and role_form.is_valid()
    saved_valid = request.method == 'POST' and saved_contact_form.is_valid()
    source = saved_contact_form.cleaned_data.get('source_contact') if saved_valid else None
    source_crm = (
        saved_contact_form.cleaned_data.get('crm_source_contact') if saved_valid else None
    )
    if source_crm is not None and (agent is None or source_crm.agent_id != agent.pk):
        saved_valid = False
        saved_contact_form.add_error('crm_source_contact', 'That CRM contact is not available.')
    # C03: a chosen saved person prefills and attaches on Save in one step.
    linking_existing = source is not None and (not is_agent or link_mode != 'new')
    linking_crm = source is None and source_crm is not None and link_mode != 'new'
    # A direct CRM link can be posted without the browser's prefill. When
    # details are present, validate the edited snapshot before attaching.
    edited_crm = False
    if linking_crm and any(request.POST.get(field) for field in ContactFieldsForm.Meta.fields):
        values = crm_file_fields(source_crm)
        values.update({field: request.POST[field] for field in values if field in request.POST})
        contact_form = ContactFieldsForm(values)
        _configure_opposite_brokerage(contact_form, opposite_brokerage)
        edited_crm = True
    contact_valid = (linking_existing or (linking_crm and not edited_crm)) or (
        request.method == 'POST' and contact_form.is_valid()
    )
    forms_valid = role_valid and saved_valid and contact_valid
    if forms_valid and not linking_existing and not linking_crm and opposite_brokerage \
            and not (contact_form.cleaned_data.get('company') or '').strip():
        contact_form.add_error('company', 'Enter the brokerage name for an Opposite Brokerage contact.')
        forms_valid = False

    save_to_crm = role_valid and agent is not None and (
        role_form.cleaned_data.get('role') not in {'buyer', 'seller'}
        or request.POST.get('save_to_crm') == '1'
    )
    crm_duplicate_matches = []
    if forms_valid and save_to_crm and not linking_existing and not linking_crm:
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

    contact_duplicate_matches = []
    if forms_valid and not linking_existing and not linking_crm:
        full_name = (
            f"{contact_form.cleaned_data.get('first_name', '')} "
            f"{contact_form.cleaned_data.get('last_name', '')}"
        ).strip() or contact_form.cleaned_data.get('company', '')
        contact_duplicate_matches = _duplicate_contact_matches(
            _contacts_visible_to(request, file),
            name=full_name,
            email=contact_form.cleaned_data.get('email', ''),
            phone=contact_form.cleaned_data.get('phone', ''),
            company=contact_form.cleaned_data.get('company', ''),
        )
        if contact_duplicate_matches and request.POST.get('confirm_duplicate_contact') != '1':
            names = ', '.join(match.display_name for match in contact_duplicate_matches[:3])
            contact_form.add_error(
                None,
                'A possible duplicate contact already exists: ' + names
                + '. Select that saved contact to reuse it, or confirm you want to create a separate person.',
            )
            forms_valid = False

    if forms_valid:
        role = role_form.cleaned_data['role']
        if linking_existing and FileContact.objects.filter(
            file=file, contact=source, role=role,
        ).exists():
            form_error = f'{source.display_name} is already attached to this file as {dict(FileContact.ROLE_CHOICES).get(role, role)}.'
            saved_contact_form.add_error('source_contact', form_error)
            messages.error(request, form_error)
            forms_valid = False
        elif linking_crm:
            target_contact = source_crm.linked_contact
            if target_contact is not None and FileContact.objects.filter(
                file=file, contact=target_contact, role=role,
            ).exists():
                form_error = f'{source_crm.name} is already attached to this file with that role.'
                saved_contact_form.add_error('crm_source_contact', form_error)
                messages.error(request, form_error)
                forms_valid = False

    if forms_valid:
        role = role_form.cleaned_data['role']
        with transaction.atomic():
            if linking_existing:
                contact = source
            elif linking_crm:
                fields = contact_form.cleaned_data if edited_crm else crm_file_fields(source_crm)
                contact = shared_crm_contact(source_crm, fields)
            else:
                contact = contact_form.save()
                if save_to_crm:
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
            link.apply_snapshot(Contact(**fields) if linking_crm else contact)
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

    if request.POST.get('from_detail') == '1' or request.GET.get('from') == 'detail':
        from transactions.views import _detail_context
        context = _detail_context(request, file, is_agent)
        context.update({
            'tab': 'contacts',
            'role_form': role_form,
            'contact_form': contact_form,
            'saved_contact_form': saved_contact_form,
            'opposite_brokerage': opposite_brokerage,
            'agent_view': is_agent,
            'crm_duplicate_matches': crm_duplicate_matches,
            'contact_duplicate_matches': contact_duplicate_matches,
            'contact_modal_mode': 'add',
            'role_value': role_value,
            'suggest_url': '/address-suggestions/',
        })
        return render(request, 'transactions/file_detail.html', context)
    return render(request, 'contacts/contact_form.html', {
        'file': file,
        'role_form': role_form,
        'contact_form': contact_form,
        'saved_contact_form': saved_contact_form,
        'opposite_brokerage': opposite_brokerage,
        'agent_view': is_agent,
        'crm_duplicate_matches': crm_duplicate_matches,
        'contact_duplicate_matches': contact_duplicate_matches,
        'role_value': role_value,
        'suggest_url': '/address-suggestions/',
    })

@require_POST
@transaction.atomic
def file_contact_remove(request, pk, fc_pk):
    if not _require_admin(request):
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    link = get_object_or_404(FileContact, pk=fc_pk, file=file, source='manual')
    target = f"{file.get_absolute_url()}?tab=contacts"
    if file.is_completed or file.status in {'void', 'cancelled'}:
        messages.error(request, 'Contacts on a closed file cannot be removed.')
        return redirect(target)
    if link.role == 'opposite_brokerage' and link.contact_id:
        sides = file.billing_sides.filter(brokerage_contact=link.contact)
        if sides.filter(entered_value__isnull=False).exists():
            messages.error(request, 'Change the brokerage in Billing before removing this contact.')
            return redirect(target)
        sides.update(brokerage_contact=None, brokerage_contact_manual=False)
    AuditLog.record(request.user, 'Contact removed from file', 'TransactionFile', file.pk,
                    f'{link.role}: file contact #{link.pk}, shared contact #{link.contact_id}')
    link.delete()
    ensure_billing_sides(file)
    messages.success(request, 'Removed from this file. The saved contact is unchanged.')
    return redirect(target)


def file_contact_edit(request, pk, fc_pk):
    if not _require_admin(request):
        return redirect('admin_login')
    file = get_object_or_404(TransactionFile, pk=pk)
    if file.status == 'void':
        messages.error(request, 'Voided files cannot be changed.')
        return redirect('file_list')
    link = get_object_or_404(FileContact, pk=fc_pk, file=file)

    edit_form = FileContactEditForm(
        request.POST or None, current_role=link.role, initial={
            'role': link.role, 'scope': 'this_file',
        },
    )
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

    if request.GET.get('from') == 'detail' or request.POST.get('from_detail') == '1':
        from transactions.views import _detail_context
        context = _detail_context(request, file, False)
        context.update({
            'tab': 'contacts', 'link': link, 'editing': True,
            'edit_form': edit_form, 'contact_form': contact_form,
            'opposite_brokerage': opposite_brokerage,
            'contact_modal_mode': 'edit',
            'role_value': role_value,
            'suggest_url': '/address-suggestions/',
        })
        return render(request, 'transactions/file_detail.html', context)
    return render(request, 'contacts/contact_form.html', {
        'file': file, 'link': link, 'editing': True,
        'edit_form': edit_form, 'contact_form': contact_form,
        'opposite_brokerage': opposite_brokerage,
        'role_value': role_value,
        'suggest_url': '/address-suggestions/',
    })
