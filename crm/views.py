"""Private CRM views.

Every lead, contact, recurrence, open-house log and activity query is filtered
by the signed-in agent's profile. Administrator access is limited to aggregate
counts only. Hidden buttons are never the authorization boundary.
"""
from calendar import month_abbr
from datetime import date, timedelta

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, models, transaction
from django.db.models.functions import ExtractMonth
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.models import AuditLog
from crm.forms import (
    ContactNoteForm, ContactRecurrenceForm, ContactStatusForm, CrmActivityForm,
    CrmContactActivityForm, CrmContactFollowupForm, CrmContactForm,
    CrmLevelCalendarForm, EventForm, LeadForm, OpenHouseLogForm, OpenHouseSearchForm, VisitorForm,
)
from crm.models import (
    ContactRecurrenceRule, CrmActivity, CrmContact, CrmImportBatch, CrmImportRow,
    ContactFileLink, Lead, OpenHouseEvent, OpenHouseLog, ROLE_TAG_CHOICES,
)
from crm.services import (
    active_contacts, admin_contact_lifecycle_summary, admin_lead_summary,
    attach_next_follow_ups, contact_dashboard_counts, contact_level_counts,
    contact_next_follow_up, contact_reminder_box,
    contact_timeline_activities, delete_crm_contact,
    find_crm_duplicates, next_follow_up_map, overdue_activities,
    pipeline_counts, process_recurrence_action, update_contact_quick_fields,
    unfinished_contact_files, upcoming_activities,
)
from integrations import google_api, services as google_services
from integrations.calendar_actions import (
    CalendarActionError, build_ics, google_write_available, prepare_calendar_actions,
)
from transactions.models import TransactionFile
from transactions.services import files_for_user

_FOLLOWUP_UNSET = object()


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


def _safe_next(request, fallback):
    target = request.POST.get('next') or request.GET.get('next') or ''
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        return target
    return fallback


def crm_home(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    leads = Lead.objects.filter(agent=agent).select_related(
        'crm_contact', 'contact', 'file',
    )
    contacts = active_contacts(agent).select_related('referred_by')
    dashboard_counts = contact_dashboard_counts(agent)
    year = timezone.localdate().year
    closed = dict(files_for_user(request.user).filter(
        review_status='approved', status__in=['active', 'sold'], billing_pushed_on__year=year,
    ).order_by().values(month=ExtractMonth('billing_pushed_on')).annotate(
        total=models.Count('pk', distinct=True),
    ).values_list('month', 'total'))
    context = {
        'agent': agent,
        'overdue': overdue_activities(agent)[:8],
        'upcoming': upcoming_activities(agent)[:8],
        'recent_leads': leads[:8],
        'contact_count': dashboard_counts['total'],
        'contact_total_count': dashboard_counts['total'],
        # Internal legacy compatibility counts; not rendered in the CRM UI.
        'active_contact_count': dashboard_counts['pipeline']['active'],
        'pipeline_counts': dashboard_counts['pipeline'],
        'classification_choices': [('lead', 'Lead'), ('customer', 'Customer')],
        'closed_year': year,
        'closed_year_count': sum(closed.values()),
        'closed_months': [(month_abbr[m], closed.get(m, 0)) for m in range(1, 13)],
        'closed_peak': max(closed.values(), default=1),
        'later_followups': contacts.filter(
            next_follow_up_date__gt=timezone.localdate() + timedelta(days=7),
        ).order_by('next_follow_up_date', 'name'),
        'recent_contacts': attach_next_follow_ups(
            contacts.order_by('-updated_at', '-pk')[:6],
        ),
        'lifecycle_counts': dashboard_counts['classification'],
        'level_counts': dashboard_counts['levels'],
        'reminder_box': contact_reminder_box(agent),
        'recent_imports': CrmImportBatch.objects.filter(agent=agent)[:3],
        'voided_contact_count': CrmContact.objects.filter(
            agent=agent, voided_at__isnull=False, archived_at__isnull=True,
        ).count(),
        'today': timezone.localdate(),
    }
    return render(request, 'crm/home.html', context)


# -- legacy lead pipeline (preserved for existing records) ----------------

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
        messages.success(request, 'Historical lead added to your private CRM.')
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
        'crm_contact', 'lead__crm_contact', 'contact', 'file',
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
    """Update last-contacted date for a completed interaction."""
    if (
        activity.crm_contact_id and activity.completed_on
        and activity.kind in {'call', 'text', 'email', 'meeting', 'referral'}
    ):
        contact = activity.crm_contact
        if contact.last_contacted_at is None or contact.last_contacted_at < activity.completed_on:
            contact.last_contacted_at = activity.completed_on
            contact.save(update_fields=['last_contacted_at', 'updated_at'])


def _activity_tab(contact):
    return reverse('crm_contact_detail', args=[contact.pk]) + '?tab=activity'


def _contact_return(request, contact, *, anchor=''):
    url = reverse('crm_contact_detail', args=[contact.pk])
    if request.POST.get('return_to') == 'activity':
        url = _activity_tab(contact)
    return redirect(url + anchor)


def _contact_followup_view(request, contact):
    """Shared contact-specific future follow-up scheduler."""
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = CrmContactFollowupForm(
        request.POST or None, contact=contact, actor=request.user,
        auto_id='id_followup_%s' if request.POST.get('return_to') == 'activity' else 'id_%s',
    )
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            activity = form.save()
        AuditLog.record(
            request.user, 'CRM activity created', 'CRMActivity', activity.pk,
            'Private CRM follow-up scheduled; subject and notes are not audited.',
        )
        messages.success(
            request,
            f'Follow-up scheduled for {contact.name} on '
            f'{activity.due_date:%b} {activity.due_date.day}, {activity.due_date.year}.',
        )
        return _contact_return(request, contact)
    if request.POST.get('return_to') == 'activity':
        context = _contact_detail_context(request, contact)
        context['followup_form'] = form
        return render(request, 'crm/contact_detail.html', context)
    return render(request, 'crm/contact_followup_form.html', {
        'form': form,
        'contact': contact,
        'title': f'Schedule follow-up — {contact.name}',
        'cancel_url': reverse('crm_contact_detail', kwargs={'pk': contact.pk}),
    })


def contact_followup_create(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    return _contact_followup_view(request, contact)


def activity_create(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    # Existing contact-first scheduling links use ?crm_contact=<id>; route them
    # through the simplified contact-specific form instead of the general form.
    contact_query = (request.GET.get('crm_contact') or '').strip()
    if contact_query:
        if not contact_query.isdigit():
            messages.error(request, 'That CRM contact is not available.')
            return redirect('crm_contact_list')
        contact = get_object_or_404(
            CrmContact.objects.select_related(
                'agent', 'referred_by', 'linked_contact',
            ),
            pk=int(contact_query), agent=agent,
        )
        return _contact_followup_view(request, contact)
    initial = {}
    lead_id = request.GET.get('lead') or request.POST.get('lead')
    if lead_id:
        lead = Lead.objects.filter(pk=lead_id, agent=agent).first()
        if lead is not None:
            initial['lead'] = lead
    contact_id = request.POST.get('crm_contact')
    if contact_id:
        contact = CrmContact.objects.filter(
            pk=contact_id, agent=agent,
            voided_at__isnull=True, archived_at__isnull=True,
        ).first()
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
        if activity.crm_contact_id:
            return redirect('crm_contact_detail', pk=activity.crm_contact_id)
        return redirect('crm_home')
    return render(request, 'crm/activity_form.html', {
        'form': form, 'title': 'Add Activity', 'agent': agent,
    })


def _owned_activity(request, pk):
    agent = _agent_profile(request)
    return get_object_or_404(
        CrmActivity.objects.select_related(
            'lead', 'lead__crm_contact', 'crm_contact', 'contact', 'file',
        ),
        pk=pk, agent=agent,
    )


def _read_only_activity_redirect(request, activity, action_label):
    """Block mutations to activity history linked to an inactive Contact."""
    contact = activity.read_only_contact
    if contact is None:
        return None
    state = 'deleted' if contact.archived_at is not None else 'voided'
    messages.error(
        request,
        f'This activity belongs to the read-only history of a {state} Contact '
        f'and cannot be {action_label}. No changes were saved.',
    )
    return redirect('crm_contact_detail', pk=contact.pk)


def activity_edit(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    activity = _owned_activity(request, pk)
    blocked = _read_only_activity_redirect(request, activity, 'edited')
    if blocked:
        return blocked
    contact = None
    if request.POST.get('return_to') == 'activity':
        contact = activity.crm_contact or (activity.lead and activity.lead.crm_contact)
        if not contact or contact.agent_id != activity.agent_id:
            raise Http404
    form = CrmActivityForm(
        request.POST or None, instance=activity, agent=activity.agent,
        auto_id='id_edit_%s' if contact else 'id_%s',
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
        if contact:
            return redirect(_activity_tab(contact))
        if saved.lead_id:
            return redirect('crm_lead_detail', pk=saved.lead_id)
        if saved.crm_contact_id:
            return redirect('crm_contact_detail', pk=saved.crm_contact_id)
        return redirect('crm_home')
    if contact:
        context = _contact_detail_context(request, contact)
        context['edit_form'] = form
        return render(request, 'crm/contact_detail.html', context)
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
    blocked = _read_only_activity_redirect(request, activity, 'completed')
    if blocked:
        return blocked
    if activity.completed_on is None:
        activity.completed_on = timezone.localdate()
        activity.completed_by = request.user
        activity.completed_at = timezone.now()
        activity.save(update_fields=[
            'completed_on', 'completed_by', 'completed_at', 'updated_at',
        ])
        _touch_contact(activity)
        AuditLog.record(
            request.user, 'CRM activity completed', 'CRMActivity', activity.pk,
            'Private CRM activity marked complete; content is not recorded.',
        )
        messages.success(request, 'Activity marked complete.')
    fallback = (
        reverse('crm_lead_detail', kwargs={'pk': activity.lead_id})
        if activity.lead_id else reverse('crm_home')
    )
    return redirect(_safe_next(request, fallback))


@require_POST
def activity_reopen(request, pk):
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login' if not request.user.is_authenticated else 'home')
    activity = _owned_activity(request, pk)
    blocked = _read_only_activity_redirect(request, activity, 'reopened')
    if blocked:
        return blocked
    if activity.completed_on is not None:
        activity.completed_on = None
        activity.completed_by = None
        activity.completed_at = None
        activity.save(update_fields=[
            'completed_on', 'completed_by', 'completed_at', 'updated_at',
        ])
        AuditLog.record(
            request.user, 'CRM activity reopened', 'CRMActivity', activity.pk,
            'Private CRM activity reopened; content is not recorded.',
        )
        messages.success(request, 'Activity reopened.')
    fallback = (
        reverse('crm_lead_detail', kwargs={'pk': activity.lead_id})
        if activity.lead_id else reverse('crm_home')
    )
    return redirect(_safe_next(request, fallback))


@require_POST
def activity_postpone(request, pk):
    """Postpone an open scheduled follow-up activity without touching history."""
    if not request.user.is_authenticated or request.user.role != 'agent':
        return redirect('agent_login' if not request.user.is_authenticated else 'home')
    activity = _owned_activity(request, pk)
    blocked = _read_only_activity_redirect(request, activity, 'postponed')
    if blocked:
        return blocked
    fallback = (
        reverse('crm_lead_detail', kwargs={'pk': activity.lead_id})
        if activity.lead_id
        else reverse('crm_contact_detail', kwargs={'pk': activity.crm_contact_id})
        if activity.crm_contact_id else reverse('crm_home')
    )
    if activity.completed_on is not None:
        messages.error(request, 'Completed activities cannot be postponed.')
        return redirect(_safe_next(request, fallback))
    raw_due = (request.POST.get('due_date') or '').strip()
    due = parse_date(raw_due) if raw_due else None
    if due is None:
        messages.error(request, 'Choose a valid follow-up date.')
        return redirect(_safe_next(request, fallback))
    if due < timezone.localdate():
        messages.error(request, 'Choose today or a future date.')
        return redirect(_safe_next(request, fallback))
    activity.due_date = due
    activity.save(update_fields=['due_date', 'updated_at'])
    AuditLog.record(
        request.user, 'CRM activity postponed', 'CRMActivity', activity.pk,
        'Follow-up due date changed; private activity content is not recorded.',
    )
    messages.success(request, 'Follow-up date updated.')
    return redirect(_safe_next(request, fallback))


# -- private CRM contacts -------------------------------------------------

def _owned_contact(request, pk):
    agent = _agent_profile(request)
    return get_object_or_404(
        CrmContact.objects.select_related('agent', 'referred_by', 'linked_contact'),
        pk=pk, agent=agent,
    )


def _inactive_contact_redirect(request, contact):
    """Archived/voided CRM records are read-only for history retention."""
    if contact.archived_at is not None:
        messages.error(
            request,
            'This deleted contact is retained for history and cannot be changed.',
        )
        return redirect('crm_contact_detail', pk=contact.pk)
    if contact.voided_at is not None:
        messages.error(
            request,
            'This voided Contact is read-only and can only be deleted from its profile.',
        )
        return redirect('crm_contact_detail', pk=contact.pk)
    return None


def _contact_list_url(request, **updates):
    """Build a contact-list URL preserving current filters and sort."""
    params = request.GET.copy()
    params.pop('page', None)
    if 'classification' in updates:
        params.pop('status', None)
    for key, value in updates.items():
        if value in (None, ''):
            params.pop(key, None)
        else:
            params[key] = str(value)
    query = params.urlencode()
    base = reverse('crm_contact_list')
    return f'{base}?{query}' if query else base


def contact_list(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    q = (request.GET.get('q') or '').strip()
    raw_classification = (
        request.GET.get('classification') or request.GET.get('status', '')
    )
    status_choices = CrmContact._meta.get_field('classification').choices
    status_values = dict(status_choices)
    classification = (
        raw_classification if raw_classification in status_values else ''
    )
    raw_level = request.GET.get('level', '')
    level_choices = CrmContact._meta.get_field('database_level').choices
    level_values = [value for value, _ in level_choices if value]
    level = raw_level if raw_level in set(level_values) else ''
    raw_tag = (request.GET.get('tag') or '').strip()
    tag_values = dict(ROLE_TAG_CHOICES)
    tag = raw_tag if raw_tag in tag_values else ''
    sort_options = [
        ('name', 'Name A–Z'),
        ('recent', 'Recently updated'),
        ('follow_up', 'Next follow-up'),
        ('stage', 'CRM Status'),
    ]
    sort = (request.GET.get('sort') or 'name').strip()
    if sort not in dict(sort_options):
        sort = 'name'
    base = active_contacts(agent).select_related('referred_by')
    if q:
        base = base.filter(
            models.Q(name__icontains=q) | models.Q(email__icontains=q)
            | models.Q(phone__icontains=q) | models.Q(address__icontains=q)
        )

    def _sort_contact_items(items, dates=None):
        if sort == 'recent':
            return sorted(
                items, key=lambda c: (c.updated_at, c.pk), reverse=True,
            )
        if sort == 'follow_up':
            if dates is None:
                dates = next_follow_up_map(items)
            return sorted(
                items,
                key=lambda c: (
                    dates.get(c.pk) is None,
                    dates.get(c.pk) or date.max,
                    c.name,
                    c.pk,
                ),
            )
        if sort == 'stage':
            return sorted(
                items, key=lambda c: (c.classification, c.name, c.pk),
            )
        return sorted(items, key=lambda c: (c.name, c.pk))

    followup_dates = None
    if tag:
        # Role tags live in a JSON field; filter/count in memory for SQLite
        # compatibility. Counts still respect every other active filter.
        tagged = [
            contact for contact in base
            if tag in (contact.role_tags or [])
        ]
        status_scope = [
            contact for contact in tagged
            if not level or contact.database_level == level
        ]
        lifecycle_counts = {
            value: sum(
                1 for contact in status_scope
                if contact.classification == value
            )
            for value in status_values
        }
        contact_total_count = len(status_scope)
        level_scope = [
            contact for contact in tagged
            if not classification or contact.classification == classification
        ]
        level_counts = {
            value: sum(
                1 for contact in level_scope
                if contact.database_level == value
            )
            for value in level_values
        }
        all_labels_count = len(level_scope)
        filtered_items = [
            contact for contact in tagged
            if (not classification or contact.classification == classification)
            and (not level or contact.database_level == level)
        ]
        if sort == 'follow_up':
            followup_dates = next_follow_up_map(filtered_items)
            for contact in filtered_items:
                contact.next_follow_up_display = followup_dates.get(contact.pk)
            filtered_items = _sort_contact_items(filtered_items, followup_dates)
        else:
            filtered_items = _sort_contact_items(filtered_items)
            followup_dates = next_follow_up_map(filtered_items)
            for contact in filtered_items:
                contact.next_follow_up_display = followup_dates.get(contact.pk)
        contacts = filtered_items
        paginator = Paginator(contacts, 25)
        page_obj = paginator.get_page(request.GET.get('page'))
        page_contacts = list(page_obj.object_list)
    else:
        # Contextual filter counts: each count matches the result of clicking
        # that filter link while keeping the other active filters.
        level_q = models.Q(database_level=level) if level else models.Q()
        classification_q = (
            models.Q(classification=classification) if classification else models.Q()
        )
        aggregates = {
            'status_total': models.Count('pk', filter=level_q),
            'level_total': models.Count('pk', filter=classification_q),
        }
        for value in status_values:
            aggregates[f'status_{value}'] = models.Count(
                'pk', filter=level_q & models.Q(classification=value),
            )
        for value in level_values:
            aggregates[f'level_{value}'] = models.Count(
                'pk', filter=classification_q & models.Q(database_level=value),
            )
        count_row = base.aggregate(**aggregates)
        lifecycle_counts = {
            value: count_row[f'status_{value}'] or 0 for value in status_values
        }
        level_counts = {
            value: count_row[f'level_{value}'] or 0 for value in level_values
        }
        contact_total_count = count_row['status_total'] or 0
        all_labels_count = count_row['level_total'] or 0
        contacts = base
        if classification:
            contacts = contacts.filter(classification=classification)
        if level:
            contacts = contacts.filter(database_level=level)
        if sort == 'follow_up':
            followup_list = list(contacts)
            followup_dates = next_follow_up_map(followup_list)
            for contact in followup_list:
                contact.next_follow_up_display = followup_dates.get(contact.pk)
            contacts = _sort_contact_items(followup_list, followup_dates)
            paginator = Paginator(contacts, 25)
            page_obj = paginator.get_page(request.GET.get('page'))
            page_contacts = list(page_obj.object_list)
        else:
            if sort == 'recent':
                contacts = contacts.order_by('-updated_at', '-pk')
            elif sort == 'stage':
                contacts = contacts.order_by('classification', 'name', 'pk')
            else:
                contacts = contacts.order_by('name', 'pk')
            paginator = Paginator(contacts, 25)
            page_obj = paginator.get_page(request.GET.get('page'))
            page_contacts = list(page_obj.object_list)
            followup_dates = next_follow_up_map(page_contacts)
            for contact in page_contacts:
                contact.next_follow_up_display = followup_dates.get(contact.pk)
    write_available, write_reason = google_write_available(request.user)
    dashboard_counts = contact_dashboard_counts(agent)
    classification_filter_links = [
        {
            'value': value,
            'label': label,
            'count': lifecycle_counts.get(value, 0),
            'selected': classification == value,
            'url': _contact_list_url(request, classification=value),
        }
        for value, label in status_choices
    ]
    level_filter_links = [
        {
            'value': value,
            'label': f'Label {value}',
            'count': level_counts.get(value, 0),
            'selected': level == value,
            'url': _contact_list_url(request, level=value),
        }
        for value, _ in level_choices
    ]
    voided_contacts = list(
        CrmContact.objects.filter(
            agent=agent, voided_at__isnull=False, archived_at__isnull=True,
        ).select_related('voided_by').order_by('-voided_at', 'name', 'pk')
    )
    return render(request, 'crm/contact_list.html', {
        'contacts': contacts,
        'page_obj': page_obj,
        'filtered_contact_count': paginator.count,
        'voided_contacts': voided_contacts,
        'voided_contact_count': len(voided_contacts),
        'q': q,
        'classification': classification,
        'status': classification,
        'classification_label': status_values.get(classification, ''),
        'level': level,
        'tag': tag,
        'tag_label': tag_values.get(tag, ''),
        'sort': sort,
        'sort_options': sort_options,
        'classification_choices': status_choices,
        'level_choices': level_choices,
        'tag_choices': ROLE_TAG_CHOICES,
        'lifecycle_counts': lifecycle_counts,
        'contact_total_count': contact_total_count,
        'all_labels_count': all_labels_count,
        # Internal legacy compatibility counts; not rendered in the CRM UI.
        'pipeline_counts': dashboard_counts['pipeline'],
        'active_contact_count': dashboard_counts['pipeline']['active'],
        'level_counts': level_counts,
        'classification_filter_links': classification_filter_links,
        'level_filter_links': level_filter_links,
        'all_classification_url': _contact_list_url(request, classification=''),
        'all_level_url': _contact_list_url(request, level=''),
        'clear_q_url': _contact_list_url(request, q=''),
        'clear_tag_url': _contact_list_url(request, tag=''),
        'active_filter_count': sum(
            bool(value) for value in (q, classification, level, tag)
        ),
        'clear_filters_url': reverse('crm_contact_list'),
        'status_form': ContactStatusForm(),
        'google_connection': getattr(request.user, 'calendar_connection', None),
        'calendar_write_available': write_available,
        'calendar_write_reason': write_reason,
        'import_batches': CrmImportBatch.objects.filter(agent=agent)[:3],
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
        if contact.classification in {'lead', 'customer', 'closed'}:
            return _file_prompt(contact)
        return redirect('crm_contact_detail', pk=contact.pk)
    return render(request, 'crm/contact_form.html', {
        'form': form, 'title': 'Add CRM Contact', 'agent': agent,
    })


@require_POST
@transaction.atomic
def contact_from_draft(request):
    """Save a new name immediately. File links still go through the draft form."""
    agent = _agent_profile(request)
    if not agent:
        return JsonResponse({'error': 'Sign in as an agent to add a contact.'}, status=403)
    name = ' '.join(request.POST.get('name', '').split())
    if (len(name) > 150 or not any(c.isalpha() for c in name)
            or any(c in '@<>/\\' or not c.isprintable() for c in name)):
        return JsonResponse({'error': 'Enter a name, up to 150 characters.'}, status=400)

    # A retry or another tab can beat the browser's local search. Check within
    # the same write transaction, including Unicode names on SQLite.
    active = CrmContact.objects.filter(agent=agent, archived_at=None, voided_at=None)
    matches = [pk for pk, existing in active.values_list('pk', 'name')
               if ' '.join(existing.split()).casefold() == name.casefold()]
    if matches:
        return JsonResponse({'contacts': list(active.filter(pk__in=matches).values(
            'id', 'name', 'email', 'phone',
        ))})
    person = CrmContact.objects.create(agent=agent, name=name, classification='customer')
    AuditLog.record(request.user, 'CRM contact created', 'CrmContact', person.pk,
                    'Added from an agent draft.')
    return JsonResponse({'contacts': [{'id': person.pk, 'name': name, 'email': '', 'phone': ''}]},
                        status=201)


def _contact_authorized_files(user, contact, limit=None):
    linked = dict(contact.file_links.values_list('file_id', 'role'))
    accessible = files_for_user(user).values('pk')
    qs = TransactionFile.objects.filter(
        models.Q(pk__in=accessible) | models.Q(created_by=user, status='void'),
    ).filter(
        models.Q(primary_crm_contact=contact) | models.Q(pk__in=linked)
    ).order_by('-updated_at', '-pk')
    rows = list(qs[:limit])
    for file in rows:
        file.contact_role = linked.get(file.pk, file.primary_crm_contact_role)
    return rows


def _file_prompt(contact):
    return redirect(reverse('crm_contact_detail', args=[contact.pk]) + '?link=1')


@require_POST
def contact_link_file(request, pk):
    denied = _agent_redirect(request)
    if denied:
        return denied
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    with transaction.atomic():
        file_id = request.POST.get('file', '')
        if not file_id.isdecimal() or len(file_id) > 18:
            messages.error(request, 'Select a file.')
            return _file_prompt(contact)
        file = get_object_or_404(files_for_user(request.user), pk=file_id)
        role = file.representation if file.representation != 'dual' else request.POST.get('role')
        if role not in {'buyer', 'seller'}:
            messages.error(request, 'Choose Buyer or Seller for this Dual file.')
            return _file_prompt(contact)
        if file.primary_crm_contact_id == contact.pk or contact.file_links.filter(file=file).exists():
            messages.info(request, 'Already linked. Create a new file for a new transaction.')
            return _file_prompt(contact)
        ContactFileLink.objects.create(contact=contact, file=file, role=role)
        AuditLog.record(request.user, 'CRM file linked', 'CRMContact', contact.pk,
                        'Private contact linked to an assigned file.')
    messages.success(request, 'File linked.')
    return redirect('crm_contact_detail', pk=pk)


def _contact_detail_context(
    request, contact, activity_form=None, recurrence_form=None,
    next_follow_up=_FOLLOWUP_UNSET,
):
    activities = contact_timeline_activities(contact)
    if next_follow_up is _FOLLOWUP_UNSET:
        next_follow_up = contact_next_follow_up(contact)
    return {
        'contact': contact,
        'note_form': ContactNoteForm(),
        'today': timezone.localdate(),
        'activity_tab': request.GET.get('tab') == 'activity' or request.POST.get('return_to') == 'activity',
        'followup_form': CrmContactFollowupForm(
            contact=contact, actor=request.user, auto_id='id_followup_%s',
        ),
        'status_form': ContactStatusForm(initial={
            'classification': contact.classification,
        }),
        'next_follow_up_date': next_follow_up,
        'manual_next_follow_up_date': contact.next_follow_up_date,
        'can_create_file': True,
        'file_choices': files_for_user(request.user).only(
            'id', 'address', 'representation', 'status', 'file_number',
        ).order_by('address', '-pk') if request.GET.get('link') else None,
        'recurrence_form': recurrence_form or ContactRecurrenceForm(
            initial={
                'interval_value': getattr(contact.recurrence_rule, 'interval_value', 1)
                if hasattr(contact, 'recurrence_rule') and contact.recurrence_rule else 1,
                'interval_unit': getattr(contact.recurrence_rule, 'interval_unit', 'weeks')
                if hasattr(contact, 'recurrence_rule') and contact.recurrence_rule else 'weeks',
                'next_due_date': (
                    contact.recurrence_rule.next_due_date
                    if hasattr(contact, 'recurrence_rule') and contact.recurrence_rule
                    else next_follow_up
                ),
            }
        ),
        'recurrence_rule': getattr(contact, 'recurrence_rule', None),
        'recurrence_actions': contact.recurrence_actions.select_related('actor')[:10],
        'activity_form': activity_form or CrmContactActivityForm(),
        'leads': contact.leads.select_related('file').order_by('-updated_at', '-pk'),
        'activities': activities,
        'referrals': contact.referrals.all().order_by('name', 'pk'),
        'files': _contact_authorized_files(request.user, contact),
        'open_house_entries': contact.open_house_entries.select_related('file')[:5],
        'calendar_write_available': google_write_available(request.user)[0],
        'calendar_write_reason': google_write_available(request.user)[1],
    }


def contact_detail(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    try:
        rule = contact.recurrence_rule
    except ContactRecurrenceRule.DoesNotExist:
        rule = None
    next_follow_up = contact_next_follow_up(contact)
    recurrence_form = ContactRecurrenceForm(initial={
        'interval_value': rule.interval_value if rule else 1,
        'interval_unit': rule.interval_unit if rule else 'weeks',
        'next_due_date': rule.next_due_date if rule else next_follow_up,
    })
    context = _contact_detail_context(
        request, contact, recurrence_form=recurrence_form,
        next_follow_up=next_follow_up,
    )
    context['recurrence_rule'] = rule
    if context['activity_tab'] and request.GET.get('edit'):
        key = request.GET['edit']
        if not (key.isascii() and key.isdecimal() and len(key) <= 18):
            raise Http404
        activity = get_object_or_404(context['activities'], pk=key)
        if not activity.is_read_only_history:
            context['edit_form'] = CrmActivityForm(
                instance=activity, agent=contact.agent, auto_id='id_edit_%s',
            )
    if request.GET.get('link'):
        linked_roles = {row.pk: row.contact_role for row in context['files']}
        for row in context['file_choices']:
            row.linked_role = linked_roles.get(row.pk)
    return render(request, 'crm/contact_detail.html', context)


def contact_edit(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = CrmContactForm(request.POST or None, instance=contact, agent=contact.agent)
    form.actor = request.user
    next_url = _safe_next(
        request, reverse('crm_contact_detail', kwargs={'pk': contact.pk}),
    )
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            saved = form.save()
        AuditLog.record(
            request.user, 'CRM contact updated', 'CRMContact', saved.pk,
            'Private CRM contact updated; contact details and notes are not audited.',
        )
        messages.success(request, 'Contact updated.')
        if 'classification' in form.changed_data and saved.classification in {'lead', 'customer', 'closed'}:
            return _file_prompt(saved)
        return redirect(next_url)
    return render(request, 'crm/contact_form.html', {
        'form': form, 'title': 'Edit CRM Contact', 'contact': contact,
        'agent': contact.agent, 'next': next_url,
    })


@require_POST
def contact_status_update(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = ContactStatusForm(request.POST)
    if form.is_valid():
        quick_kwargs = {
            'classification': form.cleaned_data.get('classification') or None,
            'reason': 'changed from contact list/profile',
        }
        if 'database_level' in request.POST:
            quick_kwargs['database_level'] = form.cleaned_data.get('database_level') or ''
        try:
            result = update_contact_quick_fields(
                contact, request.user, **quick_kwargs,
            )
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            if result['changed']:
                parts = []
                if result['status_changed']:
                    parts.append(
                        f"CRM Status: {contact.get_classification_display()}",
                    )
                if result['label_changed']:
                    parts.append(
                        f"A–D label: {contact.database_level or 'No Label'}",
                    )
                messages.success(request, 'Contact updated. ' + ' | '.join(parts))
                if result['status_changed'] and contact.classification in {'lead', 'customer', 'closed'}:
                    return _file_prompt(contact)
            else:
                messages.info(request, 'No changes were saved.')
    else:
        messages.error(
            request,
            'Choose a valid CRM Status or A–D label.',
        )
    if request.POST.get('return_to') == 'list':
        return redirect(_safe_next(request, reverse('crm_contact_list')))
    return redirect('crm_contact_detail', pk=contact.pk)


def contact_delete(request, pk):
    denied = _agent_redirect(request)
    if denied:
        return denied
    contact = _owned_contact(request, pk)
    if contact.archived_at:
        return redirect('crm_contact_list')
    if request.method == 'POST' and request.POST.get('confirm') == 'delete':
        try:
            delete_crm_contact(contact, request.user)
        except (ValueError, PermissionError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Contact deleted from CRM. File contacts were kept.')
            return redirect('crm_contact_list')
    blocked = unfinished_contact_files(contact)
    return render(request, 'crm/contact_delete.html', {
        'contact': contact,
        'blocked': blocked.exists(),
        'linked_files': files_for_user(request.user).filter(pk__in=blocked.values('pk')),
    })


@require_POST
def contact_note_add(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = ContactNoteForm(request.POST)
    if not form.is_valid():
        context = _contact_detail_context(request, contact)
        context['note_form'] = form
        return render(request, 'crm/contact_detail.html', context)
    with transaction.atomic():
        contact.private_notes.create(body=form.cleaned_data['body'])
        AuditLog.record(request.user, 'CRM note added', 'CRMContact', contact.pk,
                        'Private note added.')
    messages.success(request, 'Private note added.')
    return _contact_return(request, contact, anchor='#private-notes')


@require_POST
@transaction.atomic
def contact_note_delete(request, pk, note_pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    # Older contacts stored one note directly on the private contact.
    if note_pk == 0:
        if not contact.notes:
            raise Http404
        contact.notes = ''
        contact.save(update_fields=['notes', 'updated_at'])
    else:
        get_object_or_404(contact.private_notes, pk=note_pk).delete()
    AuditLog.record(request.user, 'CRM note deleted', 'CRMContact', pk, 'Private note deleted.')
    messages.success(request, 'Private note deleted.')
    return _contact_return(request, contact, anchor='#private-notes')


def contact_activity_create(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = CrmContactActivityForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            activity = form.save(commit=False)
            activity.agent = contact.agent
            activity.crm_contact = contact
            activity.created_by = request.user
            activity.completed_by = request.user
            activity.completed_at = timezone.now()
            if activity.completed_on is None:
                activity.completed_on = timezone.localdate()
            activity.save()
            _touch_contact(activity)
        AuditLog.record(
            request.user, 'CRM contact activity logged', 'CRMActivity', activity.pk,
            'Completed contact activity logged; subject and notes are not audited.',
        )
        messages.success(request, 'Completed activity logged for this contact.')
        if request.POST.get('return_to') == 'list':
            return redirect(_safe_next(request, reverse('crm_contact_list')))
        return _contact_return(request, contact)
    if request.method == 'GET':
        return render(request, 'crm/contact_activity_form.html', {
            'contact': contact,
            'form': form,
            'title': f'Log activity — {contact.name}',
            'next': _safe_next(request, reverse('crm_contact_list')),
            'today': timezone.localdate(),
        })
    context = _contact_detail_context(request, contact, activity_form=form)
    return render(request, 'crm/contact_detail.html', context)


@require_POST
def contact_recurrence_set(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    form = ContactRecurrenceForm(request.POST)
    if contact.classification != 'lead':
        messages.error(
            request,
            'Recurring lead reminders can only be set while the contact status is Lead.',
        )
        return _contact_return(request, contact)
    if form.is_valid():
        with transaction.atomic():
            rule, created = ContactRecurrenceRule.objects.update_or_create(
                contact=contact,
                defaults={
                    'agent': contact.agent,
                    'interval_value': form.cleaned_data['interval_value'],
                    'interval_unit': form.cleaned_data['interval_unit'],
                    'next_due_date': form.cleaned_data['next_due_date'],
                    'active': True,
                    'created_by': request.user,
                },
            )
        AuditLog.record(
            request.user,
            'CRM recurring reminder scheduled' if created else 'CRM recurring reminder updated',
            'CRMContact', contact.pk,
            'Recurring lead reminder schedule changed; private contact content is not recorded.',
        )
        messages.success(
            request,
            f'Recurring reminder set for every {rule.interval_value} '
            f'{rule.get_interval_unit_display().lower()}.',
        )
        return _contact_return(request, contact)
    context = _contact_detail_context(request, contact, recurrence_form=form)
    return render(request, 'crm/contact_detail.html', context)


@require_POST
def contact_recurrence_action(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    rule = ContactRecurrenceRule.objects.filter(
        contact=contact, agent=contact.agent,
    ).first()
    if rule is None:
        messages.error(request, 'This contact has no recurring lead reminder.')
        return _contact_return(request, contact)
    action = (request.POST.get('action') or '').strip()
    raw_due = (request.POST.get('due_date') or '').strip()
    due = parse_date(raw_due) if raw_due else None
    if raw_due and due is None:
        messages.error(request, 'Enter a valid reminder date.')
        return _contact_return(request, contact)
    try:
        result = process_recurrence_action(
            rule, action, request.user, due_date=due,
            note=(request.POST.get('note') or '').strip(),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        if result['already_processed']:
            messages.info(request, 'That reminder occurrence was already processed.')
        elif action == 'completed':
            messages.success(
                request,
                'Completed follow-up logged and the next reminder is scheduled.',
            )
        elif action == 'passed':
            messages.success(
                request,
                'Reminder renewed for later. No customer interaction was logged.',
            )
        else:
            messages.success(
                request,
                'Recurring reminder stopped and the contact status changed from Lead to Contact.',
            )
    if request.POST.get('return_to') == 'activity':
        return redirect(_activity_tab(contact))
    return redirect(_safe_next(request, reverse('crm_contact_detail', kwargs={'pk': contact.pk})))


# -- open house log -------------------------------------------------------

def open_house_list(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    events = OpenHouseEvent.objects.filter(agent=agent)
    form = EventForm(request.POST if request.method == 'POST' else None,
                     initial={'event_date': timezone.localdate(), 'start_time': '13:00', 'end_time': '15:00'})
    if request.method == 'POST' and form.is_valid():
        event = form.save(commit=False)
        event.agent = agent
        event.save()
        AuditLog.record(request.user, 'Open house scheduled', 'OpenHouseEvent', event.pk, 'Private event created.')
        return redirect(reverse('crm_visitor_sign_in', args=[event.pk]) + '?setup=1')
    search = OpenHouseSearchForm(request.GET)
    logs = OpenHouseLog.objects.filter(agent=agent, event=None).select_related(
        'file', 'crm_contact',
    ).order_by('-event_date', '-pk')
    if search.is_valid():
        filters = {}
        for key, lookup in (('address', 'property_address__icontains'),
                            ('date_from', 'event_date__gte'), ('date_to', 'event_date__lte')):
            if search.cleaned_data[key]:
                filters[lookup] = search.cleaned_data[key]
        events = events.filter(**filters)
        logs = logs.filter(**filters)
    else:
        events, logs = events.none(), logs.none()
    return render(request, 'crm/open_house_list.html', {
        'logs': logs, 'events': events, 'search': search, 'form': form,
        'today': timezone.localdate(),
        'agent': agent,
    })


def open_house_event(request, pk):
    denied = _agent_redirect(request)
    if denied:
        return denied
    event = get_object_or_404(OpenHouseEvent, pk=pk, agent=_agent_profile(request))
    visitors = event.visitors.filter(agent=event.agent).order_by('created_at', 'pk')
    return render(request, 'crm/event.html', {
        'event': event,
        'groups': [('Potential Leads', visitors.filter(represented=False, wants_listings=True)),
                   ('Other Visitors', visitors.exclude(represented=False, wants_listings=True))],
    })


def visitor_sign_in(request, pk):
    denied = _agent_redirect(request)
    if denied:
        return denied
    agent = _agent_profile(request)
    event = get_object_or_404(OpenHouseEvent, pk=pk, agent=agent)
    form = VisitorForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        represented = data['represented'] == 'yes'
        wants = None if represented else data['listings'] == 'yes'
        with transaction.atomic():
            contact = None
            if wants:
                # SQLite's case-insensitive lookup misses accented names. Compare
                # the full name as on a draft, only within this host's exact matches.
                candidates = active_contacts(agent).filter(email__iexact=data['email'], phone=data['phone'])
                matches = [person for person in candidates
                           if ' '.join(person.name.split()).casefold() == data['name'].casefold()]
                if len(matches) == 1:
                    contact = matches[0]
                else:
                    contact = CrmContact.objects.create(
                        agent=agent, name=data['name'], email=data['email'], phone=data['phone'],
                        classification='database', source='open_house', created_by=request.user,
                    )
                    AuditLog.record(request.user, 'Open house contact created', 'CRMContact',
                                    contact.pk, 'Private CRM contact created.')
            entry = OpenHouseLog.objects.create(
                event=event, agent=agent, event_date=event.event_date,
                property_address=event.property_address, visitor_name=data['name'],
                email=data['email'], phone=data['phone'], represented=represented,
                wants_listings=wants, crm_contact=contact, created_by=request.user,
            )
            AuditLog.record(request.user, 'Open house visitor logged', 'OpenHouseLog',
                            entry.pk, 'Private visitor recorded.')
            if wants:
                from crm.services import send_visitor_thanks
                transaction.on_commit(lambda: send_visitor_thanks(entry))
        return redirect(request.path + '?done=1')
    response = render(request, 'crm/sign_in.html', {
        'event': event, 'form': form, 'done': request.method == 'GET' and request.GET.get('done'),
    })
    response['Cache-Control'] = 'private, no-store'
    return response


def open_house_create(request):
    response = _agent_redirect(request)
    if response:
        return response
    agent = _agent_profile(request)
    form = OpenHouseLogForm(request.POST or None, agent=agent)
    form.actor = request.user
    duplicate_matches = []
    if request.method == 'POST' and form.is_valid():
        existing_contact = form.cleaned_data.get('existing_contact')
        log = form.save(commit=False)
        log.agent = agent
        log.created_by = request.user
        log.crm_contact = existing_contact
        visitor_name = (form.cleaned_data.get('visitor_name') or '').strip()
        email = (form.cleaned_data.get('email') or '').strip().lower()
        phone = (form.cleaned_data.get('phone') or '').strip()
        if existing_contact is None:
            duplicate_matches = find_crm_duplicates(
                agent, name=visitor_name, email=email, phone=phone,
            )
            if duplicate_matches and request.POST.get('confirm_duplicate_contact') != '1':
                # Re-render with explicit duplicate review; nothing is saved yet.
                pass
            else:
                with transaction.atomic():
                    contact = CrmContact.objects.create(
                        agent=agent,
                        name=(visitor_name or email or phone or 'Open house visitor')[:150],
                        email=email,
                        phone=phone,
                        source=form.cleaned_data.get('source') or 'open_house',
                        classification='lead',
                        database_level='',
                        created_by=request.user,
                    )
                    log.visitor_name = visitor_name or contact.name
                    log.crm_contact = contact
                    log.save()
                    AuditLog.record(
                        request.user, 'Open house contact created', 'CRMContact', contact.pk,
                        'Private open house contact created; visitor details are not audited.',
                    )
                    AuditLog.record(
                        request.user, 'Open house log entry created', 'OpenHouseLog', log.pk,
                        'Private open house log created; visitor details are not audited.',
                    )
                messages.success(
                    request,
                    'Open house visitor logged and added to your private CRM as a Lead. '
                    'No A–D label was assigned automatically.',
                )
                return redirect('crm_open_house_list')
        else:
            with transaction.atomic():
                log.save()
                AuditLog.record(
                    request.user, 'Open house log entry created', 'OpenHouseLog', log.pk,
                    'Private open house log created and linked to an existing private CRM contact; visitor details are not audited.',
                )
            messages.success(request, 'Open house visitor logged and linked to your CRM contact.')
            return redirect('crm_open_house_list')
    return render(request, 'crm/open_house_form.html', {
        'form': form,
        'title': 'Add Open House Log Entry',
        'duplicate_matches': duplicate_matches,
        'agent': agent,
    })


# -- explicit calendar actions --------------------------------------------

def _return_ics(actions, filename):
    response = HttpResponse(
        build_ics(actions), content_type='text/calendar; charset=utf-8',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def level_calendar(request, level):
    """Single button inside a level folder to prepare an optional event."""
    response = _agent_redirect(request)
    if response:
        return response
    level = (level or '').upper()
    if level not in {'A', 'B', 'C', 'D'}:
        messages.error(request, 'Choose a valid contact level.')
        return redirect('crm_contact_list')
    agent = _agent_profile(request)
    if request.method == 'POST' and request.POST.get('confirmed') == '1':
        form = CrmLevelCalendarForm(request.POST, level=level)
        if form.is_valid():
            data = form.cleaned_data
            start_time = data.get('start_time')
            title = data['title'].strip()
            source_key = (
                f'level:{level}:{title}:{data["event_date"].isoformat()}:'
                f'{start_time.isoformat() if start_time else "all-day"}'
            )
            event = {
                'source_type': 'level_event',
                'source_key': source_key,
                'title': title,
                'event_date': data['event_date'],
                'start_time': start_time,
                'description': (data.get('description') or '').strip(),
                'location': f'Level {level} contacts',
            }
            mode = request.POST.get('action') or 'ics'
            try:
                result = prepare_calendar_actions(
                    request.user, [event], mode=mode, actor=request.user,
                )
            except CalendarActionError as exc:
                messages.error(request, str(exc))
                return render(request, 'crm/level_calendar_form.html', {
                    'form': form, 'level': level, 'agent': agent,
                    'write_available': google_write_available(request.user)[0],
                    'write_reason': google_write_available(request.user)[1],
                })
            if mode == 'ics':
                return _return_ics(result['all'], f'level-{level}-calendar.ics')
            messages.success(
                request,
                f'Calendar event prepared for {title} on '
                f'{data["event_date"]:%b {data["event_date"].day}, %Y}. '
                'No invitations or emails were sent.',
            )
            return redirect('crm_contact_list')
    form = CrmLevelCalendarForm(request.POST or None, level=level)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        write_available, write_reason = google_write_available(request.user)
        return render(request, 'crm/calendar_confirm.html', {
            'form': form,
            'level': level,
            'event_title': data['title'].strip(),
            'event_date': data['event_date'],
            'start_time': data.get('start_time'),
            'event_description': (data.get('description') or '').strip(),
            'event_location': f'Level {level} contacts',
            'source_label': f'Level {level} folder event',
            'write_available': write_available,
            'write_reason': write_reason,
            'cancel_url': reverse('crm_contact_list') + f'?level={level}',
        })
    write_available, write_reason = google_write_available(request.user)
    return render(request, 'crm/level_calendar_form.html', {
        'form': form, 'level': level, 'agent': agent,
        'write_available': write_available, 'write_reason': write_reason,
    })


def contact_reminder_calendar(request, pk):
    """Confirm and optionally prepare a calendar reminder for one contact."""
    response = _agent_redirect(request)
    if response:
        return response
    contact = _owned_contact(request, pk)
    blocked = _inactive_contact_redirect(request, contact)
    if blocked:
        return blocked
    raw_date = request.GET.get('date') or request.POST.get('event_date') or ''
    parsed = parse_date(raw_date) if raw_date else None
    if parsed is None:
        parsed = contact_next_follow_up(contact) or timezone.localdate()
    kind = (request.GET.get('kind') or request.POST.get('kind') or '').strip()
    reminder_copy = {
        'birthday': (
            f'{contact.name} — birthday',
            f'Private CRM birthday reminder for {contact.name}.',
        ),
        'marriage_anniversary': (
            f'{contact.name} — marriage anniversary',
            f'Private CRM marriage anniversary reminder for {contact.name}.',
        ),
        'house_anniversary': (
            f'{contact.name} — house anniversary',
            f'Private CRM house anniversary reminder for {contact.name}.',
        ),
        'lead_recurrence': (
            f'Recurring follow-up — {contact.name}',
            f'Private CRM recurring follow-up reminder for {contact.name}.',
        ),
        'contact_followup': (
            f'Follow up with {contact.name}',
            f'Private CRM reminder for {contact.name}.',
        ),
    }
    default_title, default_description = reminder_copy.get(
        kind,
        (f'Follow up with {contact.name}', f'Private CRM reminder for {contact.name}.'),
    )
    if request.method == 'POST' and request.POST.get('confirmed') == '1':
        title = (request.POST.get('title') or default_title).strip()[:150]
        event_date = parse_date(request.POST.get('event_date') or '') or parsed
        raw_time = (request.POST.get('start_time') or '').strip()
        start_time = None
        if raw_time:
            try:
                from datetime import time as time_cls
                parts = [int(part) for part in raw_time.split(':')[:2]]
                start_time = time_cls(parts[0], parts[1])
            except (ValueError, IndexError):
                messages.error(request, 'Enter a valid time or leave it blank.')
                return redirect(f"{reverse('crm_contact_reminder_calendar', kwargs={'pk': contact.pk})}?date={parsed.isoformat()}")
        source_key = (
            f'contact_reminder:{contact.pk}:{kind or "followup"}:'
            f'{event_date.isoformat()}:'
            f'{start_time.isoformat() if start_time else "all-day"}'
        )
        event = {
            'source_type': 'contact_reminder',
            'source_key': source_key,
            'title': title,
            'event_date': event_date,
            'start_time': start_time,
            'description': default_description,
            'location': '',
        }
        mode = request.POST.get('action') or 'ics'
        try:
            result = prepare_calendar_actions(
                request.user, [event], mode=mode, actor=request.user,
            )
        except CalendarActionError as exc:
            messages.error(request, str(exc))
            return redirect('crm_contact_detail', pk=contact.pk)
        if mode == 'ics':
            return _return_ics(result['all'], f'contact-{contact.pk}-reminder.ics')
        messages.success(
            request,
            f'Calendar reminder for {contact.name} added. No message was sent to the contact.',
        )
        return redirect('crm_contact_detail', pk=contact.pk)
    if request.method == 'POST':
        title = (request.POST.get('title') or default_title).strip()[:150]
        event_date = parse_date(request.POST.get('event_date') or '') or parsed
        raw_time = (request.POST.get('start_time') or '').strip()
        start_time = None
        if raw_time:
            try:
                from datetime import time as time_cls
                parts = [int(part) for part in raw_time.split(':')[:2]]
                start_time = time_cls(parts[0], parts[1])
            except (ValueError, IndexError):
                messages.error(request, 'Enter a valid time or leave it blank.')
                return redirect('crm_contact_detail', pk=contact.pk)
    else:
        title = default_title
        event_date = parsed
        start_time = None
    write_available, write_reason = google_write_available(request.user)
    return render(request, 'crm/calendar_confirm.html', {
        'contact': contact,
        'event_title': title,
        'event_date': event_date,
        'start_time': start_time,
        'event_description': default_description,
        'event_location': '',
        'source_label': 'Contact reminder',
        'kind': kind,
        'write_available': write_available,
        'write_reason': write_reason,
        'cancel_url': reverse('crm_contact_detail', kwargs={'pk': contact.pk}),
        'confirm_title': 'Prepare this contact reminder for your calendar?',
        'is_contact_reminder': True,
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
        contact_summary = admin_contact_lifecycle_summary(start, end)
        context.update({
            'contact_rows': contact_summary['rows'],
            'contact_totals': contact_summary['totals'],
            'contact_grand_total': contact_summary['grand_total'],
            'contact_statuses': contact_summary['statuses'],
        })
    else:
        context.update({
            'rows': [], 'totals': {value: 0 for value, _ in Lead.STATUS_CHOICES},
            'grand_total': 0, 'statuses': Lead.STATUS_CHOICES,
            'flagged_total': 0,
            'contact_rows': [],
            'contact_totals': {value: 0 for value, _ in CrmContact._meta.get_field('classification').choices},
            'contact_grand_total': 0,
            'contact_statuses': CrmContact._meta.get_field('classification').choices,
        })
    return render(request, 'crm/summary.html', context)
