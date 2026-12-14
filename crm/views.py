"""Private CRM views.

Every lead and activity query is filtered by the signed-in agent's profile.
Administrator access is limited to :func:`admin_summary`, which reads aggregate
counts only. Hidden buttons are never the authorization boundary.
"""
from datetime import date

from django.contrib import messages
from django.db import models, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.models import AuditLog
from crm.forms import CrmActivityForm, CrmContactForm, LeadForm
from crm.models import (
    CrmActivity, CrmContact, CrmImportBatch, CrmImportRow, Lead,
    ROLE_TAG_CHOICES,
)
from crm.services import (
    admin_lead_summary, overdue_activities, pipeline_counts, pipeline_value,
    upcoming_activities,
)
from integrations import google_api, services as google_services


def _agent_profile(request):
    if not request.user.is_authenticated:
        return None
    if request.user.role != 'agent':
        return None
    return getattr(request.user, 'agent_profile', None)


def _agent_redirect(request):
    if not request.user.is_authenticated:
        return redirect('agent_login')
    if request.user.role != 'agent':
        return redirect('home')
    return None


def crm_home(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    leads = Lead.objects.filter(agent=agent).select_related(
        'crm_contact', 'contact', 'file',
    )
    context = {
        'agent': agent,
        'counts': pipeline_counts(agent),
        'pipeline_value': pipeline_value(agent),
        'overdue': overdue_activities(agent)[:8],
        'upcoming': upcoming_activities(agent)[:8],
        'recent_leads': leads[:8],
        'contact_count': CrmContact.objects.filter(agent=agent).count(),
        'recent_imports': CrmImportBatch.objects.filter(agent=agent)[:3],
        'today': timezone.localdate(),
    }
    return render(request, 'crm/home.html', context)


def lead_list(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    q = (request.GET.get('q') or '').strip()
    status = request.GET.get('status', '')
    leads = Lead.objects.filter(agent=agent).select_related(
        'crm_contact', 'contact', 'file',
    )
    if q:
        leads = leads.filter(
            models.Q(name__icontains=q) | models.Q(company__icontains=q)
            | models.Q(email__icontains=q) | models.Q(phone__icontains=q)
        )
    if status in dict(Lead.STATUS_CHOICES):
        leads = leads.filter(status=status)
    leads = leads.distinct().order_by('-updated_at', '-pk')
    return render(request, 'crm/lead_list.html', {
        'leads': leads,
        'q': q,
        'status': status,
        'status_choices': Lead.STATUS_CHOICES,
        'counts': pipeline_counts(agent),
    })


def lead_create(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    form = LeadForm(request.POST or None, agent=agent)
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            lead = form.save()
        AuditLog.record(
            request.user, 'CRM lead created', 'CRMLead', lead.pk,
            'Private CRM lead created; lead details are not recorded in the audit log.',
        )
        messages.success(request, 'Lead added to your private pipeline.')
        return redirect('crm_lead_detail', pk=lead.pk)
    return render(request, 'crm/lead_form.html', {
        'form': form, 'title': 'Add Lead', 'agent': agent,
    })


def _owned_lead(request, pk):
    agent = _agent_profile(request)
    return get_object_or_404(
        Lead.objects.select_related('crm_contact', 'contact', 'file'),
        pk=pk, agent=agent,
    )


def lead_detail(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    lead = _owned_lead(request, pk)
    activities = lead.activities.select_related(
        'crm_contact', 'contact', 'file',
    ).order_by('completed_on', 'due_date', '-created_at', '-pk')
    return render(request, 'crm/lead_detail.html', {
        'lead': lead,
        'activities': activities,
        'open_activities': activities.filter(completed_on__isnull=True),
        'done_activities': activities.exclude(completed_on__isnull=True),
    })


def lead_edit(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    lead = _owned_lead(request, pk)
    previous_status = lead.status
    form = LeadForm(request.POST or None, instance=lead, agent=lead.agent)
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            saved = form.save()
        if previous_status != saved.status:
            AuditLog.record(
                request.user, 'CRM lead status changed', 'CRMLead', saved.pk,
                f'Status changed from {previous_status} to {saved.status}; '
                'private lead content is not recorded.',
            )
        else:
            AuditLog.record(
                request.user, 'CRM lead updated', 'CRMLead', saved.pk,
                'Private lead details updated; content is not recorded in the audit log.',
            )
        messages.success(request, 'Lead updated.')
        return redirect('crm_lead_detail', pk=saved.pk)
    return render(request, 'crm/lead_form.html', {
        'form': form,
        'title': 'Edit Lead',
        'lead': lead,
        'agent': lead.agent,
    })


def _touch_contact(activity):
    """Update the private CRM contact's last-contacted date for a completed communication."""
    if (
        activity.crm_contact_id and activity.completed_on
        and activity.kind in {'call', 'email', 'meeting'}
    ):
        contact = activity.crm_contact
        if contact.last_contacted_at is None or contact.last_contacted_at < activity.completed_on:
            contact.last_contacted_at = activity.completed_on
            contact.save(update_fields=['last_contacted_at', 'updated_at'])


def activity_create(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    initial = {}
    lead_id = request.GET.get('lead') or request.POST.get('lead')
    if lead_id:
        lead = Lead.objects.filter(pk=lead_id, agent=agent).first()
        if lead is not None:
            initial['lead'] = lead
    contact_id = request.GET.get('crm_contact') or request.POST.get('crm_contact')
    if contact_id:
        contact = CrmContact.objects.filter(pk=contact_id, agent=agent).first()
        if contact is not None:
            initial['crm_contact'] = contact
    form = CrmActivityForm(
        request.POST or None, agent=agent, initial=initial,
    )
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            activity = form.save()
            _touch_contact(activity)
        AuditLog.record(
            request.user, 'CRM activity created', 'CRMActivity', activity.pk,
            'Private CRM activity recorded; subject and notes are not audited.',
        )
        messages.success(request, 'Activity recorded.')
        if activity.lead_id:
            return redirect('crm_lead_detail', pk=activity.lead_id)
        return redirect('crm_home')
    return render(request, 'crm/activity_form.html', {
        'form': form, 'title': 'Add Activity', 'agent': agent,
    })


def _owned_activity(request, pk):
    agent = _agent_profile(request)
    return get_object_or_404(
        CrmActivity.objects.select_related('lead', 'crm_contact', 'contact', 'file'),
        pk=pk, agent=agent,
    )


def activity_edit(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    activity = _owned_activity(request, pk)
    form = CrmActivityForm(
        request.POST or None, instance=activity, agent=activity.agent,
    )
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            saved = form.save()
            _touch_contact(saved)
        AuditLog.record(
            request.user, 'CRM activity updated', 'CRMActivity', saved.pk,
            'Private CRM activity updated; subject and notes are not audited.',
        )
        messages.success(request, 'Activity updated.')
        if saved.lead_id:
            return redirect('crm_lead_detail', pk=saved.lead_id)
        return redirect('crm_home')
    return render(request, 'crm/activity_form.html', {
        'form': form,
        'title': 'Edit Activity',
        'activity': activity,
        'agent': activity.agent,
    })


@require_POST
def activity_complete(request, pk):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login' if not request.user.is_authenticated else 'home')
    activity = _owned_activity(request, pk)
    if activity.completed_on is None:
        activity.completed_on = timezone.localdate()
        activity.save(update_fields=['completed_on', 'updated_at'])
        _touch_contact(activity)
        AuditLog.record(
            request.user, 'CRM activity completed', 'CRMActivity', activity.pk,
            'Private CRM activity marked complete; content is not recorded.',
        )
        messages.success(request, 'Activity marked complete.')
    return redirect(
        'crm_lead_detail', pk=activity.lead_id,
    ) if activity.lead_id else redirect('crm_home')


@require_POST
def activity_reopen(request, pk):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login' if not request.user.is_authenticated else 'home')
    activity = _owned_activity(request, pk)
    if activity.completed_on is not None:
        activity.completed_on = None
        activity.save(update_fields=['completed_on', 'updated_at'])
        AuditLog.record(
            request.user, 'CRM activity reopened', 'CRMActivity', activity.pk,
            'Private CRM activity reopened; content is not recorded.',
        )
        messages.success(request, 'Activity reopened.')
    return redirect(
        'crm_lead_detail', pk=activity.lead_id,
    ) if activity.lead_id else redirect('crm_home')


# -- private CRM contacts -------------------------------------------------

def _owned_contact(request, pk):
    agent = _agent_profile(request)
    return get_object_or_404(
        CrmContact.objects.select_related('agent'), pk=pk, agent=agent,
    )


def contact_list(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    q = (request.GET.get('q') or '').strip()
    classification = request.GET.get('classification', '')
    level = request.GET.get('level', '')
    tag = request.GET.get('tag', '')
    contacts = CrmContact.objects.filter(agent=agent)
    if q:
        contacts = contacts.filter(
            models.Q(name__icontains=q) | models.Q(email__icontains=q)
            | models.Q(phone__icontains=q) | models.Q(address__icontains=q)
        )
    if classification in dict(CrmContact._meta.get_field('classification').choices):
        contacts = contacts.filter(classification=classification)
    if level in {'A', 'B', 'C', 'D'}:
        contacts = contacts.filter(database_level=level)
    contacts = contacts.order_by('name', 'pk')
    if tag:
        # SQLite in this pilot does not support JSONField contains, so filter
        # the small per-agent list in Python while keeping the database filter
        # for all normal fields.
        contacts = [
            contact for contact in contacts if tag in (contact.role_tags or [])
        ]
    return render(request, 'crm/contact_list.html', {
        'contacts': contacts,
        'q': q,
        'classification': classification,
        'level': level,
        'tag': tag,
        'classification_choices': CrmContact._meta.get_field('classification').choices,
        'level_choices': CrmContact._meta.get_field('database_level').choices,
        'tag_choices': ROLE_TAG_CHOICES,
        'import_batches': CrmImportBatch.objects.filter(agent=agent)[:3],
        'google_connection': getattr(request.user, 'calendar_connection', None),
    })


def contact_create(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    form = CrmContactForm(request.POST or None, agent=agent)
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            contact = form.save()
        AuditLog.record(
            request.user, 'CRM contact created', 'CRMContact', contact.pk,
            'Private CRM contact created; contact details and notes are not audited.',
        )
        messages.success(request, 'Contact added to your private CRM.')
        return redirect('crm_contact_detail', pk=contact.pk)
    return render(request, 'crm/contact_form.html', {
        'form': form, 'title': 'Add CRM Contact', 'agent': agent,
    })


def contact_detail(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    return render(request, 'crm/contact_detail.html', {
        'contact': contact,
        'leads': contact.leads.select_related('file').order_by('-updated_at', '-pk'),
        'activities': contact.activities.select_related('lead', 'file').order_by(
            'completed_on', 'due_date', '-created_at', '-pk',
        ),
        'files': contact.primary_files.filter(review_status='approved').order_by('-updated_at')[:10],
    })


def contact_edit(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    form = CrmContactForm(request.POST or None, instance=contact, agent=contact.agent)
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            saved = form.save()
        AuditLog.record(
            request.user, 'CRM contact updated', 'CRMContact', saved.pk,
            'Private CRM contact updated; contact details and notes are not audited.',
        )
        messages.success(request, 'Contact updated.')
        return redirect('crm_contact_detail', pk=saved.pk)
    return render(request, 'crm/contact_form.html', {
        'form': form, 'title': 'Edit CRM Contact', 'contact': contact,
        'agent': contact.agent,
    })


@require_POST
def google_contacts_import_start(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    connection = getattr(request.user, 'calendar_connection', None)
    if connection is None or not connection.is_connected:
        messages.error(request, 'Connect Google before importing contacts.')
        return redirect('crm_contact_list')
    if not connection.has_contacts_scope:
        messages.error(request, 'Reconnect Google to grant read-only Contacts access.')
        return redirect('google_status')
    try:
        people = google_services.fetch_google_people(connection)
        batch = google_services.create_import_batch(
            connection, people, actor=request.user,
        )
    except Exception:
        AuditLog.record(
            request.user, 'Google Contacts import failed', 'CRMImportBatch', '',
            'Google Contacts fetch failed; no contact details or tokens were recorded.',
        )
        messages.error(
            request,
            'Google Contacts could not be loaded right now. Reconnect Google or try again later.',
        )
        return redirect('crm_contact_list')
    AuditLog.record(
        request.user, 'Google Contacts import staged', 'CRMImportBatch', batch.pk,
        f'{batch.rows.count()} Google contact(s) staged for review; no details recorded.',
    )
    messages.success(
        request,
        f'{batch.rows.count()} Google contact(s) loaded for review. Choose how to handle each one before importing.',
    )
    return redirect('crm_google_import_review', pk=batch.pk)


def google_contacts_import_review(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    batch = get_object_or_404(
        CrmImportBatch.objects.prefetch_related('rows__duplicate_of'), pk=pk, agent=agent,
    )
    if request.method == 'POST':
        if batch.status != 'review':
            messages.info(request, 'This import has already been processed.')
            return redirect('crm_contact_list')
        action_map = {}
        for row in batch.rows.all():
            value = request.POST.get(f'action_{row.pk}')
            if value:
                action_map[row.pk] = value
        counts = google_services.apply_import_batch(
            batch, action_map=action_map, actor=request.user,
        )
        AuditLog.record(
            request.user, 'Google Contacts import completed', 'CRMImportBatch', batch.pk,
            f"{counts['created']} new contact(s), {counts['merged']} merged and "
            f"{counts['skipped']} skipped; no contact details recorded.",
        )
        messages.success(
            request,
            f"Import complete: {counts['created']} new, {counts['merged']} updated, "
            f"{counts['skipped']} skipped.",
        )
        return redirect('crm_contact_list')
    return render(request, 'crm/contact_import_review.html', {
        'batch': batch,
        'rows': batch.rows.select_related('duplicate_of'),
        'action_choices': CrmImportRow.ACTION_CHOICES,
    })


def _parse_date(value, fallback):
    if not value:
        return fallback, ''
    try:
        return date.fromisoformat(value), ''
    except (TypeError, ValueError):
        return fallback, 'Enter dates as YYYY-MM-DD.'


def admin_summary(request):
    """Administrator-only aggregate report. No lead or contact detail is read."""
    if not request.user.is_authenticated or request.user.role != 'admin':
        return redirect('home')
    today = timezone.localdate()
    start, start_error = _parse_date(request.GET.get('start'), date(today.year, 1, 1))
    end, end_error = _parse_date(request.GET.get('end'), today)
    date_error = start_error or end_error
    if not date_error and start > end:
        date_error = 'The start date must be on or before the end date.'
    context = {
        'start': start,
        'end': end,
        'start_value': request.GET.get('start') or start.isoformat(),
        'end_value': request.GET.get('end') or end.isoformat(),
        'date_error': date_error,
    }
    if not date_error:
        context.update(admin_lead_summary(start, end))
    else:
        context.update({
            'rows': [], 'totals': {value: 0 for value, _ in Lead.STATUS_CHOICES},
            'grand_total': 0, 'statuses': Lead.STATUS_CHOICES,
        })
    return render(request, 'crm/summary.html', context)
