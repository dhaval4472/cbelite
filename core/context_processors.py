from django.conf import settings
from django.urls import reverse
from django.utils import timezone


def portal(request):
    user = getattr(request, 'user', None)
    role = getattr(user, 'role', '') if user and user.is_authenticated else ''
    profile = getattr(user, 'agent_profile', None) if role == 'agent' else None

    now = timezone.localtime()
    if now.hour < 12:
        greeting = 'Good morning'
    elif now.hour < 17:
        greeting = 'Good afternoon'
    else:
        greeting = 'Good evening'

    greeting_name = ''
    if user and user.is_authenticated:
        if role == 'agent' and profile is not None:
            greeting_name = (
                (profile.first_name or '').strip()
                or (user.first_name or '').strip()
                or (user.username or '').strip()
                or (user.get_short_name() or '').strip()
                or 'there'
            )
        else:
            greeting_name = (
                (user.first_name or '').strip()
                or (user.get_short_name() or '').strip()
                or 'there'
            )

    from company.permissions import (
        can_manage_administrators, can_manage_deal_types, is_broker, is_office_user,
    )
    can_manage_admins = bool(user and user.is_authenticated and can_manage_administrators(user))
    can_manage_deal_type_options = bool(user and user.is_authenticated and can_manage_deal_types(user))
    is_broker_account = bool(user and user.is_authenticated and is_broker(user))
    is_office_account = bool(user and user.is_authenticated and is_office_user(user))

    notifications = []
    notification_count = 0
    pending_agent_review_count = 0
    agent_payout_toasts = []
    if user and user.is_authenticated and role == 'agent' and profile is not None:
        # One-time bottom-right toast per posted agent payout. Existing toast
        # rendering, dismissal and deduplication are reused unchanged.
        from transactions.models import AgentPayout

        seen = request.session.get('seen_agent_payout_notifications', [])
        try:
            seen_ids = {int(value) for value in seen}
        except (TypeError, ValueError):
            seen_ids = set()
        unseen = list(
            AgentPayout.objects.filter(
                agent=profile, kind='payout',
            ).exclude(
                file__status__in=['void', 'cancelled'],
            ).select_related('file').order_by('created_at', 'pk')[:20]
        )
        unseen = [payout for payout in unseen if payout.pk not in seen_ids]
        if unseen:
            seen_ids.update(payout.pk for payout in unseen)
            request.session['seen_agent_payout_notifications'] = sorted(seen_ids)[-200:]
            for payout in unseen:
                agent_payout_toasts.append({
                    'kind': 'success',
                    'message': (
                        f'Agent payout recorded for {payout.file.address}.'
                    ),
                    'url': reverse('agent_file_detail', kwargs={'pk': payout.file_id}),
                    'label': 'View file',
                })
    if user and user.is_authenticated:
        if role == 'agent' and profile is not None:
            # Reuse the real Today's Actions/reminder engine for the sidebar
            # notification drawer; only this agent's own items are returned.
            from agents.reminders import agent_action_items

            today = timezone.localdate()
            items = agent_action_items(profile, today=today, horizon_days=0)
            due = [item for item in items if item['due_date'] <= today]
            notification_count = len(due)
            notifications = [{
                'kind_label': item['kind_label'],
                'title': item['title'],
                'detail': item['detail'],
                'url': item['url'],
                'due_date': item['due_date'],
                'overdue': item['overdue'],
            } for item in due[:12]]
        elif role == 'admin':
            # Badge, dashboard list and notification panel all use the same
            # central submission-review queryset.
            from transactions.services import pending_agent_review_count

            review_count = pending_agent_review_count()
            pending_agent_review_count = review_count
            notification_count = review_count
            if review_count:
                notifications = [{
                    'kind_label': 'Review queue',
                    'title': (
                        f'{review_count} agent-created file'
                        f'{"s" if review_count != 1 else ""} need review'
                    ),
                    'detail': 'Open Agent-Created Files to approve or request corrections.',
                    'url': reverse('agent_created_files') + '?review=under_review',
                    'due_date': None,
                    'overdue': False,
                }]

    return {
        'portal_role': role,
        'is_admin_user': role == 'admin',
        'is_agent_user': role == 'agent',
        'agent_profile_visible': bool(profile and profile.profile_visible_to_agent),
        'show_workspace_tabs': settings.PORTAL_SHOW_WORKSPACE_TABS,
        'show_company_settings': settings.PORTAL_SHOW_COMPANY_SETTINGS,
        'show_task_templates': settings.PORTAL_SHOW_TASK_TEMPLATES,
        'portal_greeting': greeting,
        'portal_greeting_name': greeting_name,
        'sidebar_notifications': notifications,
        'sidebar_notification_count': notification_count,
        'agent_payout_toasts': agent_payout_toasts,
        'pending_agent_review_count': pending_agent_review_count,
        'can_add_agents': role == 'admin',
        'can_manage_administrators': can_manage_admins,
        'can_manage_deal_types': can_manage_deal_type_options,
        'is_broker_user': is_broker_account,
        'is_office_user': is_office_account,
    }
