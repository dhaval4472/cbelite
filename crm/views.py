"""Private CRM views.

Every lead and activity query is filtered by the signed-in agent's profile.
Administrator access is limited to :func:`admin_summary`, which reads aggregate
counts only. Hidden buttons are never the authorization boundary.
"""
from datetime import date

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.models import AuditLog
from crm.forms import CrmActivityForm, LeadForm
from crm.models import CrmActivity, Lead
from crm.services import (
    admin_lead_summary, overdue_activities, pipeline_counts, pipeline_value,
    upcoming_activities,
)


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
    leads = Lead.objects.filter(agent=agent).select_related('contact', 'file')
    context = {
        'agent': agent,
        'counts': pipeline_counts(agent),
        'pipeline_value': pipeline_value(agent),
        'overdue': overdue_activities(agent)[:8],
        'upcoming': upcoming_activities(agent)[:8],
        'recent_leads': leads[:8],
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
    leads = Lead.objects.filter(agent=agent).select_related('contact', 'file')
    if q:
        leads = leads.filter(name__icontains=q) | leads.filter(company__icontains=q)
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
        Lead.objects.select_related('contact', 'file'), pk=pk, agent=agent,
    )


def lead_detail(request, pk):
    response = _agent_redirect(request)
    if response:
        return response
    lead = _owned_lead(request, pk)
    activities = lead.activities.select_related('contact', 'file').order_by(
        'completed_on', 'due_date', '-created_at', '-pk',
    )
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
    form = CrmActivityForm(
        request.POST or None, agent=agent, initial=initial,
    )
    form.actor = request.user
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            activity = form.save()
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
        CrmActivity.objects.select_related('lead', 'contact', 'file'),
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
