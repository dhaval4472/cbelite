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
    file_messages = []
    notification_count = 0
    pending_agent_review_count = 0
    payment_notifications = []
    if user and user.is_authenticated and role == 'agent' and profile is not None:
        from core.money import format_cad_cents
        from transactions.models import AgentPayoutNotification, FileReviewComment
        from transactions.services import commission_received_status, files_for_user, resale_settlement

        records = list(
            AgentPayoutNotification.objects.filter(
                agent=profile,
                dismissed_at__isnull=True,
                notification_type__in=['payout_recorded', 'commission_received'],
            ).select_related('file', 'payout__file').prefetch_related(
                'payout__adjustments',
            ).order_by('-created_at', '-pk')
        )
        notification_rows = []
        commission_status_cache = {}
        today = timezone.localdate()
        assigned = files_for_user(user).filter(review_status='approved', status__in=['active', 'sold'])
        issues = FileReviewComment.objects.filter(
            file__in=assigned, is_correction_request=True, is_resolved=False,
        ).select_related('file')
        for issue in issues:
            if not resale_settlement(issue.file):
                continue
            due = timezone.localdate(issue.created_at)
            notification_rows.append({
                'kind_label': 'Payout pending', 'title': 'Check Docket',
                'detail': f'{issue.file.address} — {issue.body}',
                'url': reverse('agent_file_detail', kwargs={'pk': issue.file_id}) + '?tab=details#review-conversation',
                'due_date': due, 'overdue': due < today, 'unread': True,
                'created_at': issue.created_at, '_sort_pk': issue.pk,
            })
        for notification in records:
            if notification.notification_type == 'payout_recorded':
                payout = notification.payout
                if payout is None or payout.kind != 'payout':
                    continue
                file = payout.file
                if file.status not in {'active', 'sold'}:
                    continue
                net_paid = (payout.net_payout_cents or 0) + sum(
                    adjustment.net_payout_cents or 0
                    for adjustment in payout.adjustments.all()
                )
                if net_paid <= 0:
                    continue
                notification_rows.append({
                    'kind_label': 'Payment',
                    'title': 'Commission payment recorded',
                    'detail': (
                        f'Your commission payment of '
                        f'{format_cad_cents(notification.amount_cents)} for '
                        f'{notification.address or file.address} has been recorded.'
                    ),
                    'url': reverse(
                        'agent_payout_notification_open',
                        kwargs={'pk': notification.pk},
                    ),
                    'dismiss_url': reverse(
                        'agent_payout_notification_dismiss',
                        kwargs={'pk': notification.pk},
                    ),
                    'due_date': None,
                    'overdue': False,
                    'unread': notification.read_at is None,
                    'is_payment_notification': True,
                    'created_at': notification.created_at,
                    '_sort_pk': notification.pk,
                })
                continue
            file = notification.file or (
                notification.payout.file if notification.payout_id else None
            )
            if file is None or file.status not in {'active', 'sold'}:
                continue
            if file.pk not in commission_status_cache:
                commission_status_cache[file.pk] = commission_received_status(file)
            status = commission_status_cache[file.pk]
            if not status['received'] or status.get('issue'):
                continue
            due = status.get('due_date')
            if due and (not assigned.filter(pk=file.pk).exists()
                        or file.agent_payouts.filter(agent=profile, kind='payout').exists()):
                continue
            address = notification.address or file.address
            notification_rows.append({
                'kind_label': 'Commission',
                'title': 'Commission received',
                'detail': (
                    f'The brokerage has received your commission for {address}.\n\n'
                    + (f'Expected payout by {due:%b %d, %Y}.' if due else 'Your payout is expected soon.')
                ),
                'url': reverse(
                    'agent_payout_notification_open',
                    kwargs={'pk': notification.pk},
                ),
                'dismiss_url': reverse(
                    'agent_payout_notification_dismiss',
                    kwargs={'pk': notification.pk},
                ),
                'due_date': due,
                'overdue': bool(due and due < today),
                'unread': notification.read_at is None,
                'is_payment_notification': True,
                'created_at': notification.created_at,
                '_sort_pk': notification.pk,
            })
        notification_rows.sort(
            key=lambda item: (item['created_at'], item['_sort_pk']),
            reverse=True,
        )
        for item in notification_rows:
            item.pop('_sort_pk', None)
        notifications.extend(notification_rows)
        notification_count = sum(
            1 for item in notification_rows if item['unread']
        )
    if user and user.is_authenticated:
        from transactions.services import unread_file_messages

        file_messages = list(unread_file_messages(user))
        if role == 'agent' and profile is not None:
            # Reuse the real Today's Actions/reminder engine for the sidebar
            # notification drawer; only this agent's own items are returned.
            from agents.reminders import agent_action_items

            today = timezone.localdate()
            items = agent_action_items(profile, today=today, horizon_days=0)
            due = [item for item in items if item['due_date'] <= today]
            notification_count += len(due)
            notifications.extend({
                'kind_label': item['kind_label'],
                'title': item['title'],
                'detail': item['detail'],
                'url': item['url'],
                'due_date': item['due_date'],
                'overdue': item['overdue'],
            } for item in due[:12])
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
        'unread_file_messages': file_messages,
        'other_notification_count': notification_count,
        'sidebar_notification_count': notification_count + len(file_messages),
        'pending_agent_review_count': pending_agent_review_count,
        'can_add_agents': role == 'admin',
        'can_manage_administrators': can_manage_admins,
        'can_manage_deal_types': can_manage_deal_type_options,
        'is_broker_user': is_broker_account,
        'is_office_user': is_office_account,
    }
