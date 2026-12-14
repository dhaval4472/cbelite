"""CRM read helpers and privacy-safe aggregate reporting."""
from datetime import timedelta

from django.db.models import Count, Sum
from django.utils import timezone

from agents.models import AgentProfile
from crm.models import CrmActivity, Lead


def lead_queryset(agent):
    return Lead.objects.filter(agent=agent)


def activity_queryset(agent):
    return CrmActivity.objects.filter(agent=agent)


def pipeline_counts(agent):
    counts = {value: 0 for value, _ in Lead.STATUS_CHOICES}
    rows = lead_queryset(agent).values('status').annotate(total=Count('pk'))
    for row in rows:
        counts[row['status']] = row['total']
    return counts


def pipeline_value(agent):
    return lead_queryset(agent).filter(
        status__in=['active', 'pending'],
    ).aggregate(total=Sum('value_cents'))['total'] or 0


def overdue_activities(agent, today=None):
    today = today or timezone.localdate()
    return activity_queryset(agent).filter(
        completed_on__isnull=True, due_date__lt=today,
    ).select_related('lead', 'contact', 'file').order_by('due_date', 'pk')


def upcoming_activities(agent, days=7, today=None):
    today = today or timezone.localdate()
    end = today + timedelta(days=days)
    return activity_queryset(agent).filter(
        completed_on__isnull=True, due_date__gte=today, due_date__lte=end,
    ).select_related('lead', 'contact', 'file').order_by('due_date', 'pk')


def admin_lead_summary(start, end):
    """Aggregate lead counts by agent/status for one date range.

    Only counts and agent names are selected. Lead names, contacts, notes,
    activities and values never enter this result.
    """
    rows = Lead.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end,
    ).values(
        'agent_id', 'status',
    ).annotate(total=Count('pk')).order_by('agent_id', 'status')
    agents = AgentProfile.objects.filter(
        pk__in={row['agent_id'] for row in rows},
    ).select_related('user')
    agent_names = {agent.pk: agent.full_name for agent in agents}
    by_agent = {}
    for row in rows:
        bucket = by_agent.setdefault(row['agent_id'], {
            'agent_id': row['agent_id'],
            'agent_name': agent_names.get(row['agent_id'], 'Unknown agent'),
            'statuses': {value: 0 for value, _ in Lead.STATUS_CHOICES},
            'total': 0,
        })
        bucket['statuses'][row['status']] = row['total']
        bucket['total'] += row['total']
    totals = {value: 0 for value, _ in Lead.STATUS_CHOICES}
    for bucket in by_agent.values():
        for value in totals:
            totals[value] += bucket['statuses'][value]
    return {
        'rows': sorted(by_agent.values(), key=lambda row: row['agent_name'].lower()),
        'totals': totals,
        'grand_total': sum(totals.values()),
        'statuses': Lead.STATUS_CHOICES,
    }
