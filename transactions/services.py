import logging
import re
from calendar import monthrange
from datetime import date, timedelta

from django.db import transaction
from django.db.models import F, Q, Sum
from django.urls import reverse
from django.utils import timezone

from core.addresses import street_key
from core.models import AuditLog, FileNumberSequence


def pending_agent_review_queryset():
    """Single source of truth for agent submissions awaiting office review.

    Drafts and already-reviewed/corrections files are excluded, as are Void
    records. Reading an alert does not remove the submission from this queue.
    """
    from transactions.models import TransactionFile

    return (
        TransactionFile.objects
        .filter(created_by__role='agent', review_status='under_review')
        .exclude(status='void')
    )


def current_lawyer_receipts():
    from transactions.models import TrustBalancePayment

    return TrustBalancePayment.objects.filter(
        source_type='lawyer', amount_cents__gt=0, date_deposited__isnull=False,
        is_void=False, reversal_payout__isnull=True, reverses_payout__isnull=True,
        offer_number=F('file__offer_number'),
    )


def file_notices(user):
    from transactions.models import FileNoticeRead, TransactionFile
    today = timezone.localdate()
    rows = []
    if user.role == 'admin':
        for file in pending_agent_review_queryset().select_related('agent').order_by('-submitted_at'):
            rows.append({
                'notice': file.office_notice_key, 'queue': 'review',
                'kind_label': 'Review queue', 'title': file.agent.full_name,
                'detail': '1 agent-created file needs review.',
                'url': reverse('file_detail', args=[file.pk]),
            })
        drafts = TransactionFile.objects.filter(
            created_by__role='agent', review_status='draft', status='pending',
            agent_actions__action='created',
        ).select_related('agent', 'trust_profile').distinct().order_by('-created_at')
        for file in drafts:
            notice = file.office_notice_key
            if not notice:
                continue
            accepted = file.listing_status == 'Offer accepted'
            label = 'New listing' if file.is_new_listing else 'New draft'
            rows.append({
                'notice': notice, 'queue': 'draft',
                'kind_label': 'Offer accepted' if accepted else label,
                'title': f'{file.address} · {file.agent.full_name}' if file.representation != 'buyer' else file.agent.full_name,
                'detail': ('Open Trust to review the deposit.' if accepted
                           else f'File created · {timezone.localtime(file.created_at):%b %d}.'),
                'url': reverse('file_detail', args=[file.pk]) + ('?tab=trust' if accepted else ''),
            })
        for file in TransactionFile.objects.filter(status='pending', offer_number__gt=1, offer_date=None):
            if previous_offer_unsettled(file):
                rows.insert(0, {
                    'notice': f'refund-{file.pk}-{file.offer_number}', 'kind_label': 'Priority · return deposit',
                    'title': file.address, 'detail': 'Cancelled offer. Review the return and bank clearance.',
                    'url': reverse('file_detail', args=[file.pk]) + '?tab=trust', 'overdue': True,
                })
    elif user.role == 'agent':
        # The normal commission/payout alert takes over when money reaches chequing.
        waiting = files_for_user(user).filter(
            pk__in=current_lawyer_receipts().values('file_id'), status__in=['active', 'sold'],
            review_status='approved', completed_at__isnull=True,
        ).exclude(commission_notifications__agent=user.agent_profile)
        for file in waiting:
            if resale_settlement(file):
                rows.append({
                    'notice': f'lawyer-{file.pk}-{file.offer_number}', 'title': file.address,
                    'kind_label': 'Money received from the lawyer',
                    'detail': 'Open the file for the latest payment status.',
                    'url': reverse('agent_file_detail', args=[file.pk]),
                })
        for event in expired_listing_actions().filter(
            file__created_by=user, file__in=files_for_agent(user.agent_profile),
        ).select_related('file'):
            rows.append({
                'notice': f'listing-void-{event.pk}', 'title': event.file.address,
                'kind_label': 'Listing expired',
                'detail': 'Automatically voided on expiry. Open the file to extend the listing.',
                'due_date': event.file.listing_expiry, 'overdue': True,
                'url': reverse('agent_file_detail', args=[event.file_id]),
            })
        for file in files_for_user(user).filter(
                created_by=user, review_status__in=['draft', 'corrections_requested'], status='pending',
                representation__in=['seller', 'dual'], offer_date=None, listing_withdrawn=False,
                listing_expiry__lte=today + timedelta(days=7)):
            expired = file.listing_expiry <= today
            rows.append({
                'notice': f'expiry-{file.pk}-{file.listing_expiry}-{expired}', 'title': file.address,
                'kind_label': 'Listing expired' if expired else 'Listing expires soon',
                'detail': 'Open the listing to extend it.', 'due_date': file.listing_expiry,
                'overdue': expired, 'url': reverse('agent_file_detail', args=[file.pk]),
            })
    if not rows:
        return []
    seen = set(FileNoticeRead.objects.filter(
        user=user, notice__in=[row['notice'] for row in rows],
    ).values_list('notice', flat=True))
    for row in rows:
        row['unread'] = row['notice'] not in seen
    return rows


def pending_agent_review_count() -> int:
    return pending_agent_review_queryset().count()


def notify_file_message(comment, request):
    """Record the recipients at send time, without copying the conversation."""
    from accounts.models import User
    from accounts.tokens import absolute_url

    active = User.objects.filter(is_active=True)
    if comment.author.role == 'agent':
        comment.unread_by.add(*active.filter(role='admin').values_list('pk', flat=True))
        return

    agents = active.filter(
        role='agent', agent_profile__status='active',
        pk__in=[agent.user_id for agent in comment.file.assigned_agent_list],
    )
    comment.unread_by.add(*agents.values_list('pk', flat=True))
    link = absolute_url(request, reverse('agent_login') + f'?conversation={comment.file_id}')
    transaction.on_commit(lambda: _email_file_message(comment, link))


def _email_file_message(comment, link):
    """Only send a sign-in link. Keep addresses and message text inside the portal."""
    from django.conf import settings

    from accounts.emails import send_message

    # An unconfigured installation defaults to Gmail. Avoid waiting for its
    # SMTP timeout on chat posts, while still supporting local mail relays.
    if (settings.EMAIL_BACKEND == 'django.core.mail.backends.smtp.EmailBackend'
            and settings.EMAIL_HOST == 'smtp.gmail.com'
            and not (settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD)):
        return

    recipients = comment.unread_by.filter(
        is_active=True, role='agent', agent_profile__status='active',
        email_verified_at__isnull=False,
    )
    for user in recipients:
        if not user.email_verified or not files_for_user(user).filter(pk=comment.file_id).exists():
            continue
        try:
            send_message(
                subject='New file message from your CB Elite office',
                template_base='file_message', to=user.email, context={'link': link},
            )
        except Exception:
            # Delivery failures must not invite a duplicate chat post or log private data.
            logging.getLogger(__name__).warning('File message email delivery failed.')


def unread_file_messages(user):
    """Recheck access so a previous assignment cannot keep exposing previews."""
    unread = user.unread_file_messages.exclude(file__status__in=['void', 'cancelled'])
    if user.role == 'agent':
        unread = unread.filter(file__in=files_for_user(user))
    return unread.select_related('file', 'author__agent_profile').only(
        'body', 'is_correction_request', 'created_at', 'file__address',
        'author__role', 'author__first_name', 'author__last_name',
        'author__agent_profile__first_name', 'author__agent_profile__last_name',
    ).order_by('-pk')


def create_agent_payout_notification(payout):
    """Create one persistent successful-payment notification for the agent."""
    from transactions.models import AgentPayoutNotification

    if payout is None or payout.kind != 'payout':
        return None
    if payout.file.status not in {'active', 'sold'}:
        return None
    if (payout.net_payout_cents or 0) <= 0:
        return None
    notification, _ = AgentPayoutNotification.objects.get_or_create(
        payout_reference=f'agent-payout:{payout.pk}',
        defaults={
            'agent': payout.agent,
            'payout': payout,
            'file': payout.file,
            'notification_type': 'payout_recorded',
            'amount_cents': payout.net_payout_cents,
            'address': payout.file.address,
        },
    )
    return notification


def resale_settlement(file):
    return transaction_workflow(file) in {WORKFLOW_SELLER_RESALE, WORKFLOW_DUAL_RESALE}


def pending_payout_issue(file):
    if not resale_settlement(file) or file.review_status != 'approved':
        return None
    return file.review_comments.filter(is_resolved=False, is_correction_request=True).first()


def commission_received_status(transaction_file) -> dict:
    """Whether the brokerage has received the agent commission for this file."""
    workflow_kind = transaction_workflow(transaction_file)
    if workflow_kind == WORKFLOW_BUYER_RESALE:
        collection = buyer_commission_collection_summary(transaction_file)
        received = bool(
            collection.get('collection_complete')
            and (collection.get('eligible_received_cents') or 0) > 0
        )
        return {
            'received': received,
            'partial': bool(
                (collection.get('eligible_received_cents') or 0) > 0
                and not received
            ),
            'amount_cents': collection.get('expected_cents') or 0,
        }
    if workflow_kind == WORKFLOW_BUYER_NEW_HOME:
        from billing.services import billing_sides_summary, billing_totals_summary
        sides = billing_sides_summary(transaction_file)
        totals = billing_totals_summary(transaction_file, sides)
        expected_cents = totals.get('total_cents') or 0
        outside_required_cents = outside_brokerage_required_cents(transaction_file)
        required_transfer = max(0, expected_cents - outside_required_cents)
        transferred = sum(row.amount_cents for row in collected_brokerage_transfers(transaction_file))
        received = bool(required_transfer > 0 and transferred >= required_transfer)
        return {
            'received': received,
            'partial': bool(transferred > 0 and not received),
            'amount_cents': expected_cents,
        }
    if resale_settlement(transaction_file):
        summary = commission_payout_summary(transaction_file)
        transfers = collected_brokerage_transfers(transaction_file)
        transferred = sum(row.amount_cents for row in transfers)
        received = bool(
            summary['workflow'] == 'completed' and not summary['current_cents']
            and transferred > 0 and not summary['waiting_cheque']
            and not summary['trust_hold_blocked']
        )
        return {
            'received': received, 'partial': transferred > 0 and not received,
            'amount_cents': transferred,
            'waiting_outside': bool(
                summary['outside_remaining_cents']
                or (summary['waiting_cheque'] and summary['waiting_cheque'].payment_type == 'outside_brokerage')
            ),
            'issue': pending_payout_issue(transaction_file),
            'due_date': transaction_file.payout_date or (
                max(row.ledger_date for row in transfers) + timedelta(days=5)
                if received else None
            ),
        }
    return {'received': False, 'partial': False, 'amount_cents': 0}


def notify_brokerage_commission_received(transaction_file, *, event_reference,
                                          amount_cents=None):
    """Create one persistent commission-received notification per assigned agent.

    Duplicate events are prevented by the unique event reference and
    by only creating the notification when the approved commission-receipt
    condition is currently satisfied.
    """
    from transactions.models import AgentPayoutNotification

    if transaction_file.status not in {'active', 'sold'}:
        return []
    status = commission_received_status(transaction_file)
    if not status['received']:
        return []
    created = []
    for agent in assigned_agents(transaction_file):
        existing = AgentPayoutNotification.objects.filter(
            agent=agent,
            file=transaction_file,
            notification_type='commission_received',
        ).exists()
        if existing:
            continue
        notification, was_created = AgentPayoutNotification.objects.get_or_create(
            payout_reference=f'{event_reference}:agent:{agent.pk}',
            defaults={
                'agent': agent,
                'file': transaction_file,
                'notification_type': 'commission_received',
                'amount_cents': amount_cents or status['amount_cents'],
                'address': transaction_file.address,
            },
        )
        if was_created:
            created.append(notification)
    return created


EDITABLE_FILE_STATUS_KEYS = {'active', 'pending', 'sold'}


def editable_file_status_choices():
    """Statuses an office user may choose through the existing manual editor."""
    from transactions.models import TransactionFile

    return [
        choice for choice in TransactionFile.STATUS_CHOICES
        if choice[0] in EDITABLE_FILE_STATUS_KEYS
    ]


def file_status_change_summary(transaction_file, previous_label):
    return (
        f'{transaction_file.file_label} — {transaction_file.address}. '
        f'Previous status: {previous_label} → {transaction_file.get_status_display()}.'
    )


def file_status_change_blocker(transaction_file, actor):
    """Existing safeguards shared by manual status changes and the quick popup."""
    if (
        actor is None or getattr(actor, 'role', None) != 'admin'
        or not getattr(actor, 'is_active', False)
    ):
        return 'Only an active Broker or Administrator can change a file status.'
    if transaction_file.review_status != 'approved':
        return 'Only approved files can have their status changed here.'
    if transaction_file.status in {'void', 'cancelled'}:
        return (
            'Voided or cancelled files must use the Reactivate File workflow '
            'and cannot be changed here.'
        )
    if pending_payout_issue(transaction_file):
        return 'Resolve the outstanding file issue before changing the Finalized status.'
    if transaction_file.is_completed:
        return (
            'Completed / 100% files are locked. Reopen completion with a reason '
            'before changing status.'
        )
    return ''


def unresolved_file_conditions(transaction_file):
    """Conditions without removal or with removal after the effective deadline."""
    return transaction_file.conditions.filter(
        Q(actual_removal_date__isnull=True)
        | Q(extended_to__isnull=True, actual_removal_date__gt=F('deadline'))
        | Q(actual_removal_date__gt=F('extended_to'))
    )


def file_finalization_blockers(transaction_file):
    """Existing finalization safeguards plus actual condition-removal rule."""
    blockers = []
    if transaction_file.review_status != 'approved':
        blockers.append('Approve this file review before finalizing it for billing.')
    if transaction_file.status != 'pending':
        blockers.append('Only Pending files can be finalized for billing.')
    if transaction_file.completed_at is not None:
        blockers.append('Completed / 100% files are locked against status changes until reopened.')
    if previous_offer_unsettled(transaction_file):
        blockers.append('Finish the previous offer refund and bank clearance before finalizing.')
    unresolved = unresolved_file_conditions(transaction_file)
    if unresolved.exists():
        names = ', '.join(item.display_name for item in unresolved[:4])
        more = '…' if unresolved.count() > 4 else ''
        blockers.append(
            'Record the actual removal date for every condition before finalizing for billing '
            f'({names}{more}). A scheduled deadline alone is not actual removal.'
        )
    return blockers


def change_file_status(transaction_file, new_status, *, actor):
    """Apply one authorized manual status transition and record it once.

    This changes only the transaction workflow status and its audit metadata.
    It never creates, reverses or recalculates billing, commission, GST, cap,
    trust, payment or other posted financial records.
    """
    from transactions.models import TransactionFile

    blocker = file_status_change_blocker(transaction_file, actor)
    if blocker:
        raise ValueError(blocker)
    allowed = dict(editable_file_status_choices())
    if new_status not in allowed:
        raise ValueError('Select an authorized status: Finalized, Pending or Sold.')
    if new_status in {'active', 'sold'} and previous_offer_unsettled(transaction_file):
        raise ValueError('Finish the previous offer refund and bank clearance before finalizing.')
    if new_status in {'active', 'sold'} and unresolved_file_conditions(transaction_file).exists():
        raise ValueError(
            'Record the actual removal date for every condition before marking this file '
            f'{"Finalized" if new_status == "active" else "Sold"}.'
        )
    previous_status = transaction_file.status
    previous_label = transaction_file.get_status_display()
    if new_status == previous_status:
        return {
            'changed': False,
            'file': transaction_file,
            'previous_status': previous_status,
            'previous_label': previous_label,
            'status': transaction_file.status,
            'status_label': previous_label,
        }
    now = timezone.now()
    with transaction.atomic():
        update_values = {
            'status': new_status,
            'status_changed_at': now,
            'status_changed_by': actor,
            'updated_at': now,
        }
        if new_status == 'active' and transaction_file.billing_pushed_on is None:
            update_values['billing_pushed_on'] = timezone.localdate()
        if new_status == 'pending' and transaction_file.pending_date is None:
            update_values['pending_date'] = timezone.localdate()
        updated = TransactionFile.objects.filter(
            pk=transaction_file.pk, status=previous_status,
        ).update(**update_values)
        if updated != 1:
            raise ValueError(
                'This file changed before it could be updated. Refresh and try again.'
            )
        transaction_file.status = new_status
        if 'billing_pushed_on' in update_values:
            transaction_file.billing_pushed_on = update_values['billing_pushed_on']
        if 'pending_date' in update_values:
            transaction_file.pending_date = update_values['pending_date']
        transaction_file.status_changed_at = now
        transaction_file.status_changed_by = actor
        transaction_file.updated_at = now
        AuditLog.record(
            actor, 'File status changed', 'TransactionFile', transaction_file.pk,
            file_status_change_summary(transaction_file, previous_label),
        )
    return {
        'changed': True,
        'file': transaction_file,
        'previous_status': previous_status,
        'previous_label': previous_label,
        'status': transaction_file.status,
        'status_label': transaction_file.get_status_display(),
    }


def validate_file_number(raw, exclude_pk=None) -> str:
    """Normalise an official number and enforce uniqueness (case-insensitive).

    Preserves leading zeros and any existing format. Blank stays blank so the
    caller can decide whether to allocate or leave an agent file unnumbered.
    """
    from django.core.exceptions import ValidationError
    from transactions.models import TransactionFile

    value = (raw or '').strip().upper()
    if not value:
        return ''
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._/-]{0,19}', value):
        raise ValidationError(
            'Use up to 20 letters, numbers, hyphens, dots, underscores or '
            'slashes, starting with a letter or number.'
        )
    existing = TransactionFile.objects.filter(file_number__iexact=value)
    if exclude_pk is not None:
        existing = existing.exclude(pk=exclude_pk)
    if existing.exists():
        raise ValidationError('That file number is already in use.')
    return value


def price_comparison(list_price_cents, sale_price_cents):
    """Return the list-vs-sale comparison using exact Decimal cents.

    Missing prices or a zero list price yield ``available=False`` so the UI
    never shows a misleading 0% comparison. All displays are formatted here;
    templates and JavaScript never calculate authoritative money.
    """
    from decimal import Decimal, ROUND_HALF_UP

    if not list_price_cents or sale_price_cents is None:
        return {
            'available': False,
            'reason': (
                'Enter both list price and sale price to compare.'
                if list_price_cents is None or sale_price_cents is None
                else 'List price must be greater than zero to calculate a percentage.'
            ),
        }
    difference_cents = int(sale_price_cents) - int(list_price_cents)
    percentage = (
        Decimal(difference_cents) / Decimal(int(list_price_cents)) * Decimal('100')
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    from decimal import Decimal as _Decimal
    magnitude = (abs(_Decimal(difference_cents)) / _Decimal('100')).quantize(
        _Decimal('0.01'), rounding=ROUND_HALF_UP,
    )
    if difference_cents > 0:
        difference_display = f'+${magnitude:,.2f} CAD'
        percentage_display = f'+{percentage.normalize():f}%'
        direction = 'above'
        direction_label = 'above list price'
    elif difference_cents < 0:
        difference_display = f'-${magnitude:,.2f} CAD'
        percentage_display = f'-{abs(percentage).normalize():f}%'
        direction = 'below'
        direction_label = 'below list price'
    else:
        difference_display = '$0.00 CAD'
        percentage_display = '0%'
        direction = 'equal'
        direction_label = 'at list price'
    return {
        'available': True,
        'list_price_cents': int(list_price_cents),
        'sale_price_cents': int(sale_price_cents),
        'difference_cents': difference_cents,
        'difference_display': difference_display,
        'percentage': percentage,
        'percentage_display': percentage_display,
        'direction': direction,
        'direction_label': direction_label,
    }


def allocate_file_number() -> str:
    """Concurrency-safe immutable file number, e.g. CBE-000001.

    An administrator may enter a number manually, including one in the CBE
    format. The sequence's next candidate must therefore skip numbers that are
    already in use instead of colliding on the unique constraint.
    """
    from transactions.models import TransactionFile

    while True:
        candidate = FileNumberSequence.allocate()
        if not TransactionFile.objects.filter(file_number__iexact=candidate).exists():
            return candidate


def _address_part(value):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', (value or '').casefold()).split())


def _postal_part(value):
    return re.sub(r'[^a-z0-9]', '', (value or '').casefold())


def duplicate_address_matches(address, city='', postal_code='', exclude_pk=None):
    """Portal files whose normalised property address matches.

    Case, punctuation and extra whitespace are ignored. City and postal code
    are compared only when both records have them, so missing parts in older
    files do not hide a genuine duplicate. All portal files, including drafts,
    are checked; docket integration is separate.
    """
    from transactions.models import TransactionFile

    address_key = street_key(address)
    if not address_key:
        return []
    city_key = _address_part(city)
    postal_key = _postal_part(postal_code)
    matches = []
    queryset = TransactionFile.objects.select_related(
        'agent__user', 'buyer_agent__user', 'seller_agent__user',
    ).exclude(status='void').order_by('file_number')
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    for transaction_file in queryset:
        if street_key(transaction_file.address) != address_key:
            continue
        existing_city = _address_part(transaction_file.city)
        existing_postal = _postal_part(transaction_file.postal_code)
        if city_key and existing_city and city_key != existing_city:
            continue
        if postal_key and existing_postal and postal_key != existing_postal:
            continue
        matches.append(transaction_file)
    return matches


def _legacy_side_agent_map(transaction_file) -> dict:
    fallback = transaction_file.buyer_agent or transaction_file.seller_agent or transaction_file.agent
    if transaction_file.representation == 'dual':
        if transaction_file.dual_agent_mode == 'different':
            return {
                'buyer': transaction_file.buyer_agent,
                'seller': transaction_file.seller_agent,
            }
        agent = transaction_file.agent or transaction_file.buyer_agent or transaction_file.seller_agent
        return {'buyer': agent, 'seller': agent}
    if transaction_file.representation in {'buyer', 'seller'}:
        specific = transaction_file.buyer_agent if transaction_file.representation == 'buyer' else transaction_file.seller_agent
        return {transaction_file.representation: specific or fallback}
    return {}


def side_agent_lists(transaction_file) -> dict:
    """All assigned agents per represented side, buyer first.

    New ``FileAgentAssignment`` rows are authoritative when present; legacy
    single-agent fields are the safe fallback for old rows/tests.
    """
    assignments = list(transaction_file.agent_assignments.select_related('agent').all()) \
        if getattr(transaction_file, 'pk', None) else []
    by_side = {'buyer': [], 'seller': []}
    if assignments:
        for assignment in assignments:
            if assignment.side in by_side and assignment.agent not in by_side[assignment.side]:
                by_side[assignment.side].append(assignment.agent)
        # Keep only represented sides populated and prefer the primary/legacy
        # agent first so existing billing calculations remain deterministic.
        if transaction_file.representation == 'buyer':
            by_side['seller'] = []
        elif transaction_file.representation == 'seller':
            by_side['buyer'] = []
        preferences = {
            'buyer': transaction_file.buyer_agent or transaction_file.agent,
            'seller': transaction_file.seller_agent or transaction_file.agent,
        }
        for side_name, preferred in preferences.items():
            agents = by_side[side_name]
            if preferred is not None and preferred in agents:
                agents.remove(preferred)
                agents.insert(0, preferred)
        return by_side
    legacy = _legacy_side_agent_map(transaction_file)
    for side_name, agent in legacy.items():
        if agent is not None and side_name in by_side:
            by_side[side_name].append(agent)
    return by_side


def side_agents(transaction_file) -> dict:
    """Primary CB Elite agent earning each represented side.

    Backwards-compatible single-agent map used by legacy billing totals. Use
    ``side_agent_lists`` for co-assigned agents and allocations.
    """
    side_lists = side_agent_lists(transaction_file)
    return {
        side_name: agents[0]
        for side_name, agents in side_lists.items()
        if agents
    }


def file_accessible_by(transaction_file, user) -> bool:
    """Object-level access: admins see all; agents only assigned files.

    Co-assignment grants access to the assigned file only, never to another
    agent's private CRM. Works without extra queries for direct legacy rows.
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    role = getattr(user, 'role', None)
    if role == 'admin':
        return True
    if role != 'agent':
        return False
    if transaction_file.agent.user_id == user.pk:
        return True
    if transaction_file.buyer_agent is not None and transaction_file.buyer_agent.user_id == user.pk:
        return True
    if transaction_file.seller_agent is not None and transaction_file.seller_agent.user_id == user.pk:
        return True
    if getattr(transaction_file, 'pk', None):
        return transaction_file.agent_assignments.filter(agent__user=user).exists()
    return False


def assigned_agents(transaction_file) -> list:
    """Ordered unique agents assigned to the file (buyer side first)."""
    ordered = []
    for agents in side_agent_lists(transaction_file).values():
        for agent in agents:
            if agent is not None and agent not in ordered:
                ordered.append(agent)
    return ordered


def files_for_agent(agent):
    from transactions.models import TransactionFile

    return TransactionFile.objects.filter(
        Q(agent=agent) | Q(buyer_agent=agent) | Q(seller_agent=agent)
        | Q(agent_assignments__agent=agent)
    ).distinct()


def files_for_user(user):
    from transactions.models import TransactionFile

    return TransactionFile.objects.filter(
        Q(agent__user=user) | Q(buyer_agent__user=user) | Q(seller_agent__user=user)
        | Q(agent_assignments__agent__user=user)
    ).exclude(status='void').distinct()


def last_day_of_previous_month(today=None) -> date:
    """Default report date: the last day of the month before ``today``."""
    today = today or timezone.localdate()
    return today.replace(day=1) - timedelta(days=1)


def shift_month(value: date, months: int) -> date:
    """Move a date by whole months, preserving month-end and clamping the day."""
    month_index = value.year * 12 + (value.month - 1) + months
    year, month = divmod(month_index, 12)
    month += 1
    last_day = monthrange(year, month)[1]
    was_month_end = value.day == monthrange(value.year, value.month)[1]
    day = last_day if was_month_end else min(value.day, last_day)
    return date(year, month, day)


def parse_as_of(value, today=None):
    """Parse the ``as_of`` query value, falling back to the previous month-end.

    Returns ``(date, error_message)``. An invalid value is not silently
    trusted: the default is used and the administrator sees why.
    """
    fallback = last_day_of_previous_month(today)
    if not value:
        return fallback, ''
    try:
        return date.fromisoformat(value), ''
    except (TypeError, ValueError):
        return fallback, 'Enter the as-of date as YYYY-MM-DD. Showing the default date instead.'


def _legacy_trust_entry(transaction_file, as_of=None):
    """The original single-record trust credit, if it still applies.

    It is read only when the file has no trust deposit rows, so an imported or
    newly recorded deposit is never counted twice. Test-created files and
    untouched records keep working exactly as before.
    """
    credit_cents = transaction_file.trust_balance_cents or 0
    if credit_cents <= 0 or not transaction_file.date_cheque_deposited:
        return None
    if as_of is not None and transaction_file.date_cheque_deposited > as_of:
        return None
    return {
        'date': transaction_file.date_cheque_deposited,
        'particulars': 'Trust cheque deposited',
        'debit_cents': None,
        'credit_cents': credit_cents,
    }


def _payout_particulars(payout, transaction_file=None) -> str:
    """Ledger wording for one outgoing trust payment, by workflow stage."""
    payee = payout.paid_to or 'payee'
    source_file = (
        transaction_file if transaction_file is not None
        else getattr(payout, 'file', None)
    )
    is_buyer_resale_deposit_transfer = bool(
        source_file is not None
        and transaction_workflow(source_file) == WORKFLOW_BUYER_RESALE
        and payout.payment_type in {'listing_brokerage', 'seller_lawyer'}
    )
    if payout.payment_type == 'outside_brokerage':
        particulars = f'Outside brokerage payment to {payee}'
    elif payout.payment_type == 'seller_lawyer':
        if is_buyer_resale_deposit_transfer:
            particulars = f"Deposit transferred to Seller's Lawyer — {payee}"
        else:
            particulars = f"Seller's lawyer payment to {payee}"
    elif payout.payment_type == 'brokerage_account':
        if (source_file is not None
                and transaction_workflow(source_file) == WORKFLOW_BUYER_NEW_HOME):
            particulars = f'Transfer to Chequing — {payee}'
        else:
            particulars = f'Transfer to brokerage account — {payee}'
    elif payout.payment_type == 'agent_payout':
        particulars = f'Agent payout to {payee}'
    elif payout.payment_type == 'trust_return':
        particulars = f'Trust return to {payee}'
    elif payout.payment_type == 'deposit_refund':
        particulars = f'Deposit refund to {payee}'
    elif payout.payment_type == 'listing_brokerage':
        if is_buyer_resale_deposit_transfer:
            particulars = f'Deposit transferred to Listing Brokerage — {payee}'
        else:
            particulars = f'Deposit to listing brokerage — {payee}'
    elif payout.payment_type == 'nsf_reversal':
        particulars = f'NSF / returned cheque reversal — {payee}'
    elif payout.payment_type == 'correction_reversal':
        particulars = f'Documented correction reversal — {payee}'
    else:
        particulars = f'Payout to {payee}'
    if payout.reference:
        particulars += f' ({payout.reference})'
    return particulars


RECEIVING_BROKERAGE_NAME = 'Coldwell Banker Elite Realty'


def trust_entry_payer_display(entry) -> str:
    """The payer shown for a trust entry on the ledger, receipts and exports.

    A balance payment's "Received from" is the primary value. Payouts show their
    payee. When the two payer fields disagree, or the receiving brokerage is
    recorded as the payer, both values are shown with an office-review flag
    instead of guessing which one is right. Refund matching does not use this.
    """
    if not hasattr(entry, 'payer') and not hasattr(entry, 'received_from'):
        return (getattr(entry, 'paid_to', '') or '').strip()
    received = (getattr(entry, 'received_from', '') or '').strip()
    payer = (getattr(entry, 'payer', '') or '').strip()
    if received and payer and received.casefold() != payer.casefold():
        return f'{received} (payer field: {payer}) — office review required'
    value = received or payer
    if value.casefold() == RECEIVING_BROKERAGE_NAME.casefold():
        return f'{value} — office review required'
    return value


def _trust_particulars(entry, label, source=None) -> str:
    """Ledger wording for one trust entry.

    A negative entry is an adjustment, so it is worded differently and its
    reason is shown: the trust history has to explain the entry.
    """
    if entry.is_adjustment:
        particulars = 'Trust adjustment' if label == 'Trust deposit' else 'Balance adjustment'
        reason = (entry.notes or '').strip()
        if reason:
            particulars += f' — {reason}'
        if entry.reference:
            particulars += f' ({entry.reference})'
        return particulars
    particulars = label
    if source:
        particulars += f' from {source}'
    if entry.reference:
        particulars += f' ({entry.reference})'
    return particulars


def trust_transactions(transaction_file, as_of=None, *, reserve_issued=False) -> list:
    """Running trust rows for one file, in transaction-date order.

    Dated entries are the source of truth: a date and a non-zero amount are
    both required before an entry counts. The amount may be negative, so an
    administrator-recorded adjustment reduces the balance and shows as a debit.
    A confirmed payout is always a debit. The original single trust record is
    used only while a file has no deposit rows, so migrating it cannot double
    count it. When ``as_of`` is supplied, a transaction dated after it is
    excluded, so a past report never includes later activity.
    """
    deposits = list(transaction_file.trust_deposits.all())
    entries = []
    for deposit in deposits:
        if deposit.is_void or not deposit.is_posted:
            continue
        if as_of is not None and deposit.date_deposited > as_of:
            continue
        amount = deposit.amount_cents
        entries.append({
            'date': deposit.date_deposited,
            'particulars': _trust_particulars(
                deposit, 'Trust deposit', trust_entry_payer_display(deposit) or None,
            ),
            'debit_cents': abs(amount) if amount < 0 else None,
            'credit_cents': amount if amount > 0 else None,
            'entry': deposit,
            'kind': 'deposit',
            'type_label': deposit.entry_type,
            'description': deposit.notes,
        })

    for payment in transaction_file.trust_balance_payments.all():
        if payment.is_void or not payment.is_posted:
            continue
        if as_of is not None and payment.date_deposited > as_of:
            continue
        amount = payment.amount_cents
        entries.append({
            'date': payment.date_deposited,
            'particulars': _trust_particulars(
                payment, 'Balance payment received',
                trust_entry_payer_display(payment) or None,
            ),
            'debit_cents': abs(amount) if amount < 0 else None,
            'credit_cents': amount if amount > 0 else None,
            'entry': payment,
            'kind': 'balance',
            'type_label': payment.entry_type,
            'description': payment.notes,
        })

    for payout in transaction_file.trust_payouts.all():
        if payout.is_void or not payout.is_posted:
            continue
        effective_date = payout.date_paid if reserve_issued else payout.ledger_date
        if not effective_date or (as_of is not None and effective_date > as_of):
            continue
        particulars = _payout_particulars(payout, transaction_file)
        particulars_kind = ''
        if (
            transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE
            and payout.payment_type in {'listing_brokerage', 'seller_lawyer'}
        ):
            particulars_kind = payout.payment_type
        entries.append({
            'date': effective_date,
            'particulars': particulars,
            'particulars_kind': particulars_kind,
            'debit_cents': abs(payout.amount_cents),
            'credit_cents': None,
            'entry': payout,
            'kind': 'payout',
            'type_label': payout.entry_type,
            'description': payout.notes,
        })

    if not deposits:
        legacy = _legacy_trust_entry(transaction_file, as_of)
        if legacy is not None:
            entries.append(legacy)

    entries.sort(key=lambda entry: (
        entry['date'],
        0 if entry.get('debit_cents') is None else 1,
        entry['entry'].pk if entry.get('entry') is not None else 0,
        entry.get('type_label') or '',
    ))
    balance_cents = 0
    for entry in entries:
        balance_cents += (entry['credit_cents'] or 0) - (entry['debit_cents'] or 0)
        entry['balance_cents'] = balance_cents
    return entries


def trust_history_rows(transaction_file) -> list:
    """Every trust entry for a file, counted or not, with a running balance.

    An entry with a date and a non-zero amount is counted and changes the
    running balance. An entry without a date stays visible and is listed as not
    counted yet, so a recorded cheque is never hidden. ``signed_cents`` is the
    effect on the balance: a payout is always negative.
    """
    rows = []
    for deposit in transaction_file.trust_deposits.all():
        rows.append({
            'kind': 'deposit',
            'entry': deposit,
            'type_label': deposit.entry_type,
            'date_received': deposit.date_received,
            'date_deposited': deposit.date_deposited,
            'cheque_date': deposit.cheque_date,
            'date_paid': None,
            'description': (deposit.notes or '').strip(),
            'payer_display': trust_entry_payer_display(deposit),
            'reference': deposit.reference,
            'amount_cents': deposit.amount_cents,
            'signed_cents': deposit.amount_cents,
            'posted': deposit.is_posted,
            'is_void': deposit.is_void,
            'voided_at': deposit.voided_at,
            'void_reason': deposit.void_reason,
            'recorded_by': (
                (deposit.created_by.get_full_name() or deposit.created_by.username)
                if deposit.created_by else ''
            ),
            'created_at': deposit.created_at,
            'sort_date': deposit.date_deposited or deposit.date_received,
        })
    for payment in transaction_file.trust_balance_payments.all():
        rows.append({
            'kind': 'balance',
            'entry': payment,
            'type_label': payment.entry_type,
            'date_received': payment.date_received,
            'date_deposited': payment.date_deposited,
            'cheque_date': payment.cheque_date,
            'date_paid': None,
            'description': (payment.notes or '').strip(),
            'payer_display': trust_entry_payer_display(payment),
            'reference': payment.reference,
            'amount_cents': payment.amount_cents,
            'signed_cents': payment.amount_cents,
            'posted': payment.is_posted,
            'is_void': payment.is_void,
            'voided_at': payment.voided_at,
            'void_reason': payment.void_reason,
            'recorded_by': (
                (payment.created_by.get_full_name() or payment.created_by.username)
                if payment.created_by else ''
            ),
            'created_at': payment.created_at,
            'sort_date': payment.date_deposited or payment.date_received,
        })
    is_buyer_resale = transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE
    for payout in transaction_file.trust_payouts.all():
        ledger_date = payout.ledger_date
        if payout.is_posted and not payout.is_void and not ledger_date:
            continue  # Shown separately in Pending cheques.
        rows.append({
            'kind': 'payout',
            'particulars_kind': (
                payout.payment_type
                if is_buyer_resale
                and payout.payment_type in {'listing_brokerage', 'seller_lawyer'}
                else ''
            ),
            'entry': payout,
            'type_label': payout.entry_type,
            'date_received': None,
            'date_deposited': None,
            'date_paid': ledger_date,
            'cheque_date': payout.cheque_date,
            'description': (payout.notes or '').strip(),
            'ledger_description': _payout_particulars(payout, transaction_file),
            'reference': payout.reference,
            'amount_cents': payout.amount_cents,
            'signed_cents': -abs(payout.amount_cents) if payout.amount_cents else None,
            'posted': payout.is_posted,
            'is_void': payout.is_void,
            'voided_at': payout.voided_at,
            'void_reason': payout.void_reason,
            'recorded_by': (
                (payout.created_by.get_full_name() or payout.created_by.username)
                if payout.created_by else ''
            ),
            'created_at': payout.created_at,
            'sort_date': ledger_date,
        })

    # Entries with no date at all sort last so they never displace a dated one.
    rows.sort(key=lambda row: (
        row['sort_date'] or date.max, row['kind'], row['entry'].pk,
    ))
    balance_cents = 0
    for row in rows:
        if row['posted']:
            balance_cents += row['signed_cents']
            row['balance_cents'] = balance_cents
        else:
            row['balance_cents'] = None
    return rows


def trust_current_balance_cents(transaction_file) -> int:
    """Funds left for settlement, after reserving all issued payments."""
    rows = trust_transactions(transaction_file, reserve_issued=True)
    return rows[-1]['balance_cents'] if rows else 0


def previous_offer_unsettled(file):
    if file.offer_number <= 1 or file.offer_date:
        return False
    from transactions.operations import pending_bank_clearance
    return bool(trust_current_balance_cents(file) or pending_bank_clearance(file)
                or pending_trust_amount_cents(file))


def _posted_commission_or_cap(transaction_file):
    from agents.models import (
        AgentCommissionRecord, CapContribution, CapLedgerEntry, CapPayoutReceipt,
        FileCapPosting,
    )

    return (
        AgentCommissionRecord.objects.filter(transaction=transaction_file).exists()
        or FileCapPosting.objects.filter(file=transaction_file).exists()
        or CapContribution.objects.filter(transaction=transaction_file).exists()
        or CapLedgerEntry.objects.filter(deal=transaction_file).exists()
        or CapPayoutReceipt.objects.filter(file=transaction_file).exists()
        or transaction_file.cap_posting_done
    )


def expired_listing_actions():
    """Only the current automatic void can be reopened by the listing agent."""
    from transactions.models import AgentFileAction
    return AgentFileAction.objects.filter(
        action='expired', actor__isnull=True, file__status='void',
        file__status_changed_by__isnull=True, created_at__gte=F('file__status_changed_at'),
        file__review_status='draft', file__submitted_at__isnull=True, file__completed_at__isnull=True,
        file__representation__in=('seller', 'dual'), file__offer_date__isnull=True,
    )


def due_listings():
    from transactions.models import TransactionFile
    return TransactionFile.objects.filter(
        status='pending', review_status='draft', completed_at__isnull=True, submitted_at__isnull=True,
        created_by__role='agent', representation__in=('seller', 'dual'),
        listing_withdrawn=False, listing_expiry__lte=timezone.localdate(),
        offer_date__isnull=True, trust_profile__acceptance_date__isnull=True,
        billing_pushed_on__isnull=True,
    ).exclude(trust_profile__status='on_hold')


@transaction.atomic
def expire_listing(pk):
    """Recheck eligibility inside the write transaction, including on retries."""
    from transactions.models import AgentFileAction, TransactionFile
    file = due_listings().select_for_update().select_related('agent').filter(pk=pk).first()
    if (not file or void_file_blocker(file) or hasattr(file, 'payout_state')
            or file.agent_payouts.exists() or file.non_trust_receipts.exists()
            or file.billing_sides.filter(entered_value__isnull=False).exists()
            or file.cheque_amount_cents not in (None, 0)
            or file.trust_deposits.filter(is_void=False).exists()
            or file.trust_balance_payments.filter(is_void=False).exists()
            or file.trust_payouts.filter(is_void=False).exists()):
        return False
    reason = f'Listing expired on {file.listing_expiry:%b %d, %Y}. Automatically voided.'
    now = timezone.now()
    changed = TransactionFile.objects.filter(
        pk=file.pk, status='pending', review_status='draft', listing_expiry=file.listing_expiry,
        offer_date__isnull=True, listing_withdrawn=False,
    ).update(status='void', status_reason=reason, status_changed_at=now,
             status_changed_by=None, updated_at=now)
    if not changed:
        return False
    AgentFileAction.record(file, 'expired', detail=reason)
    AuditLog.record(None, 'Listing automatically voided', 'TransactionFile', file.pk, reason)
    return True


def may_manage_listing(file, user):
    if (file.representation not in ('seller', 'dual') or file.status != 'pending'
            or file.completed_at or file.billing_pushed_on or _posted_commission_or_cap(file)
            or hasattr(file, 'payout_state') or file.agent_payouts.exists()):
        return False
    if user.role == 'admin':
        return True
    return (user.role == 'agent' and file.created_by_id == user.pk
            and file.review_status in ('draft', 'corrections_requested')
            and files_for_user(user).filter(pk=file.pk).exists())


def archive_listing_offer(file, user, reason):
    """Called atomically, only before financial finalization. Keep every trust entry."""
    from transactions.models import CancelledOffer
    from transactions.deal_sheet import set_acceptance_date
    from django.core.serializers.json import DjangoJSONEncoder
    import json

    fields = ('sale_price_cents', 'offer_date', 'possession_date', 'multiple_offers',
              'condition_removal_date', 'mortgage_condition_date', 'inspection_condition_date',
              'lawyer_condition_date', 'other_condition_date', 'other_condition_text', 'conditions_status')
    details = {key: getattr(file, key) for key in fields}
    details['acceptance_date'] = getattr(getattr(file, 'trust_profile', None), 'acceptance_date', None)
    details['conditions'] = list(file.conditions.values())
    CancelledOffer.objects.create(
        file=file, number=file.offer_number, cancelled_by=user, reason=reason,
        details=json.loads(json.dumps(details, cls=DjangoJSONEncoder)), trade_reference=file.trade_reference,
    )
    file.conditions.all().delete()
    set_acceptance_date(file, None, actor=user)
    for field in fields:
        setattr(file, field, '' if field in ('multiple_offers', 'other_condition_text', 'conditions_status') else None)
    file.offer_number += 1
    file.trade_reference = ''
    if file.is_agent_created:
        file.review_status = 'draft'
        file.submitted_at = file.reviewed_at = file.reviewed_by = None
        file.corrections_requested_at = None
    file.save()


def void_file_blocker(transaction_file) -> str:
    """Explain why a file cannot be voided, or return '' when it is safe.

    Posted trust/commission/cap history cannot disappear into a void because
    reports and audit totals must stay honest. Cancelled files keep their
    trust records available for return instead.
    """
    if trust_transactions(transaction_file) or trust_current_balance_cents(transaction_file):
        return (
            'This file has posted trust activity and cannot be voided. '
            'Cancel the file instead so its trust can be returned and reported.'
        )
    if (
        transaction_file.trust_balance_cents not in (None, 0)
        or transaction_file.balance_cents not in (None, 0)
        or transaction_file.date_cheque_received
        or transaction_file.date_cheque_deposited
        or transaction_file.balance_received_date
        or transaction_file.balance_deposited_date
    ):
        return (
            'This file has a recorded trust deposit or balance and cannot be voided. '
            'Cancel the file instead so its trust can be managed.'
        )
    if _posted_commission_or_cap(transaction_file):
        return (
            'This file has saved commission or posted cap history and cannot be '
            'voided. Review the financial records before using another status.'
        )
    return ''


PAYOUT_APPLIES_TO = {'seller', 'dual'}

WORKFLOW_BUYER_RESALE = 'buyer_resale'
WORKFLOW_BUYER_NEW_HOME = 'buyer_new_home'
WORKFLOW_SELLER_RESALE = 'seller_resale'
WORKFLOW_DUAL_RESALE = 'dual_resale'
WORKFLOW_SELLER_NEW_HOME = 'seller_new_home'
WORKFLOW_DUAL_NEW_HOME = 'dual_new_home'
WORKFLOW_SHAY_SELLER = 'shay_seller'
WORKFLOW_SHAY_DUAL = 'shay_dual'
WORKFLOW_BUYER_SHAY_RESTRICTED = 'buyer_shay_restricted'
WORKFLOW_UNSUPPORTED = 'unsupported'

WORKFLOW_PAYOUT_APPLIES = {
    WORKFLOW_SELLER_RESALE,
    WORKFLOW_DUAL_RESALE,
    WORKFLOW_BUYER_NEW_HOME,
    WORKFLOW_SELLER_NEW_HOME,
    WORKFLOW_DUAL_NEW_HOME,
    WORKFLOW_SHAY_SELLER,
    WORKFLOW_SHAY_DUAL,
}
WORKFLOW_LISTING_TRANSFER_APPLIES = {WORKFLOW_BUYER_RESALE}
NEW_HOME_WORKFLOWS = {
    WORKFLOW_BUYER_NEW_HOME,
    WORKFLOW_SELLER_NEW_HOME,
    WORKFLOW_DUAL_NEW_HOME,
}


def transaction_workflow(transaction_file) -> str:
    """Single centralized financial workflow selector.

    Uses both representation and deal type. Do not infer a workflow from
    representation alone.
    """
    representation = (transaction_file.representation or '').strip()
    deal_type = (transaction_file.deal_type or 'resale').strip()
    if representation == 'buyer':
        if deal_type == 'new_home':
            return WORKFLOW_BUYER_NEW_HOME
        if deal_type == 'shay_homes':
            return WORKFLOW_BUYER_SHAY_RESTRICTED
        if deal_type == 'resale':
            return WORKFLOW_BUYER_RESALE
        return WORKFLOW_UNSUPPORTED
    if representation == 'seller':
        if deal_type == 'new_home':
            return WORKFLOW_SELLER_NEW_HOME
        if deal_type == 'shay_homes':
            return WORKFLOW_SHAY_SELLER
        if deal_type == 'resale':
            return WORKFLOW_SELLER_RESALE
        return WORKFLOW_UNSUPPORTED
    if representation == 'dual':
        if deal_type == 'new_home':
            return WORKFLOW_DUAL_NEW_HOME
        if deal_type == 'shay_homes':
            return WORKFLOW_SHAY_DUAL
        if deal_type == 'resale':
            return WORKFLOW_DUAL_RESALE
        return WORKFLOW_UNSUPPORTED
    return WORKFLOW_UNSUPPORTED


def payout_applies(transaction_file) -> bool:
    """Whether the trust commission-settlement workflow applies."""
    return transaction_workflow(transaction_file) in WORKFLOW_PAYOUT_APPLIES


def listing_brokerage_transfer_applies(transaction_file) -> bool:
    """Only authorized Buyer Resale files use the listing-transfer workflow."""
    return transaction_workflow(transaction_file) in WORKFLOW_LISTING_TRANSFER_APPLIES


def outside_brokerage_summary(transaction_file, sides=None) -> list:
    """The opposite brokerage's commission total incl. GST, from Billing.

    The amount payable is always the saved Billing side total, never the
    manually recorded cheque amount. An explicitly entered zero is a confirmed
    "no payment required"; a side with no calculated amount is "not entered".
    """
    from billing.services import billing_sides_summary, represented_sides

    if sides is None:
        sides = billing_sides_summary(transaction_file)
    represented = represented_sides(transaction_file)
    rows = []
    for side_name in ('buyer', 'seller'):
        if side_name in represented:
            continue
        data = sides.get(side_name, {})
        values = data.get('values', {})
        amount_cents = values.get('total_cents')
        if values.get('state') == 'draft' and amount_cents is not None:
            state = 'not_required' if amount_cents == 0 else 'amount'
        else:
            state = 'not_entered'
        rows.append({
            'side': side_name,
            'side_label': 'Buyer side' if side_name == 'buyer' else 'Seller side',
            'brokerage_name': data.get('brokerage_name') or 'Not entered',
            'amount_cents': amount_cents if state == 'amount' else 0,
            'state': state,
            'contact': data.get('brokerage_contact'),
        })
    return rows


def outside_brokerage_required_cents(transaction_file) -> int:
    return sum(
        row['amount_cents'] for row in outside_brokerage_summary(transaction_file)
    )


def _active_posted_payouts(transaction_file):
    """Posted payouts that still count after voids, reversals and returns."""
    from transactions.trust_workflow import payout_reversed_as_of

    for payout in transaction_file.trust_payouts.all():
        if payout.is_void or not payout.is_posted or payout.is_credit_reversal:
            continue
        if payout_reversed_as_of(payout):
            continue
        yield payout


def collected_brokerage_transfers(transaction_file):
    """Issued cheques reserve trust immediately but reach chequing only on clearance."""
    return [
        row for row in _active_posted_payouts(transaction_file)
        if row.payment_type == 'brokerage_account' and row.amount_cents > 0 and row.ledger_date
    ]


def _posted_payout_cents(transaction_file, payment_type=None) -> int:
    total = 0
    for payout in _active_posted_payouts(transaction_file):
        if payment_type is not None and payout.payment_type != payment_type:
            continue
        total += payout.amount_cents or 0
    return total


def _posted_payout_cents_since(transaction_file, since) -> int:
    """Active payments recorded after ``since``.

    A seller's-lawyer excess payment can be recorded *before* the payout
    starts. It is already reflected in ``trust_at_start_cents`` and must not be
    deducted a second time when a later recalculation measures the trust that
    should remain.
    """
    total = 0
    for payout in _active_posted_payouts(transaction_file):
        if payout.updated_at is None or payout.updated_at < since:
            continue
        total += payout.amount_cents or 0
    return total


def latest_agent_payment(file, agent):
    """A fully reversed payment cannot supply the displayed payment date or method."""
    return file.agent_payouts.filter(agent=agent, kind='payout').annotate(
        net_paid=F('net_payout_cents') + Sum('adjustments__net_payout_cents', default=0),
    ).filter(net_paid__gt=0).order_by('-payout_date', '-pk').first()


def agent_payout_progress_summary(transaction_file, *, sides=None, preview=None, agent=None) -> dict:
    """Posted agent payouts compared with the exercised net-payable basis.

    Uses immutable AgentPayout records (payouts plus signed adjustments) and
    the existing Billing/cap preview or saved commission records for the
    expected net payout. The gross/GST reporting basis is never reduced by a
    net payment amount directly; callers use the remaining net fraction only
    to determine whether an agent is unpaid, partially paid or fully paid.
    """
    from agents.models import AgentCommissionRecord
    from transactions.models import AgentPayout

    payouts_query = AgentPayout.objects.filter(file=transaction_file)
    if agent is not None:
        payouts_query = payouts_query.filter(agent=agent)
    payouts = list(payouts_query.order_by('payout_date', 'pk'))
    posted_net_cents = sum(
        int(payout.net_payout_cents or 0) for payout in payouts
    )
    has_posted_payout = any(payout.kind == 'payout' for payout in payouts)
    expected_net_cents = None
    if preview is not None:
        expected_net_cents = sum(
            int(row.get('net_payout_cents') or 0)
            for row in (preview.get('rows') or [])
            if agent is None or row['agent'].pk == agent.pk
        )
    if expected_net_cents is None:
        records_query = AgentCommissionRecord.objects.filter(
            transaction=transaction_file,
        )
        if agent is not None:
            records_query = records_query.filter(agent=agent)
        records = list(records_query)
        if records:
            expected_net_cents = sum(
                int(record.final_pay_cents or 0)
                - int(record.deduction_cents or 0)
                for record in records
            )
    if expected_net_cents is None:
        from billing.services import office_breakdown_summary, office_breakdowns
        if agent is not None:
            breakdown = office_breakdown_summary(
                transaction_file, sides=sides, agent=agent,
            )
            breakdowns = [breakdown] if breakdown.get('complete') else []
        else:
            breakdowns = office_breakdowns(transaction_file, sides=sides)
            if not all(item.get('complete') for item in breakdowns):
                breakdowns = []
        if breakdowns:
            expected_net_cents = sum(
                int(item.get('net_pay_cents') or 0)
                for item in breakdowns
            )
    if expected_net_cents is None:
        expected_net_cents = posted_net_cents if has_posted_payout else 0
    expected_net_cents = max(0, int(expected_net_cents))
    remaining_net_cents = max(0, expected_net_cents - posted_net_cents)
    fully_paid = bool(has_posted_payout and remaining_net_cents == 0)
    partially_paid = bool(
        has_posted_payout and posted_net_cents > 0 and remaining_net_cents > 0
    )
    if fully_paid:
        status = 'paid'
    elif partially_paid:
        status = 'partial'
    else:
        status = 'unpaid'
    return {
        'expected_cents': expected_net_cents,
        'posted_cents': posted_net_cents,
        'remaining_cents': remaining_net_cents,
        'has_posted_payout': has_posted_payout,
        'fully_paid': fully_paid,
        'partially_paid': partially_paid,
        'status': status,
    }


def buyer_commission_collection_summary(transaction_file, expected_cents=None) -> dict:
    """Authoritative buyer-resale commission collection calculation.

    Only explicit ``source='buyer_commission'`` non-trust receipts are eligible
    commission collected into brokerage chequing. ``source='other'`` receipts
    remain visible for history but never satisfy or delay commission
    collection. The collection date is the date on which cumulative eligible
    receipts first reached the expected commission including GST.
    """
    from billing.services import (
        billing_sides_summary, billing_totals_summary, represented_sides,
    )
    from transactions.models import NonTrustReceipt

    sides = billing_sides_summary(transaction_file)
    represented = represented_sides(transaction_file)
    if expected_cents is None:
        totals = billing_totals_summary(transaction_file, sides)
        if transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE:
            # Buyer-side commission collection is the represented buyer side only;
            # any optional opposite-side Billing entry belongs to another brokerage.
            expected_cents = 0
            for side_name in represented:
                values = sides.get(side_name, {}).get('values', {})
                if values.get('state') == 'draft' and values.get('total_cents') is not None:
                    expected_cents += values.get('total_cents') or 0
        else:
            expected_cents = totals.get('total_cents') or 0
    expected_cents = max(0, int(expected_cents or 0))
    applicable_sides = [
        side_name for side_name in ('buyer', 'seller')
        if side_name in represented
    ]
    commission_info_entered = bool(applicable_sides) and all(
        sides.get(side_name, {}).get('side') is not None
        and sides.get(side_name)['side'].entered_value is not None
        for side_name in applicable_sides
    )
    commission_calculated = bool(applicable_sides) and all(
        sides.get(side_name, {}).get('values', {}).get('state') == 'draft'
        for side_name in applicable_sides
    )
    commission_ready = commission_info_entered and commission_calculated
    commission_not_applicable = not applicable_sides and expected_cents <= 0
    commission_missing = (
        expected_cents <= 0 and not (commission_not_applicable or commission_ready)
    )
    receipts = list(
        NonTrustReceipt.objects.filter(file=transaction_file).order_by(
            'received_on', 'pk',
        )
    )
    eligible_receipts = [
        receipt for receipt in receipts
        if receipt.source == 'buyer_commission' and (receipt.amount_cents or 0) > 0
    ]
    other_receipts = [
        receipt for receipt in receipts
        if receipt.source != 'buyer_commission' and (receipt.amount_cents or 0) > 0
    ]
    eligible_received_cents = sum(
        receipt.amount_cents for receipt in eligible_receipts
    )
    other_receipts_cents = sum(
        receipt.amount_cents for receipt in other_receipts
    )
    outstanding_cents = (
        None if commission_missing
        else max(0, expected_cents - eligible_received_cents)
    )
    collection_date = None
    if expected_cents > 0:
        cumulative = 0
        for receipt in sorted(eligible_receipts, key=lambda item: (item.collected_on, item.pk)):
            cumulative += receipt.amount_cents
            if cumulative >= expected_cents:
                collection_date = receipt.collected_on
                break
    if expected_cents <= 0:
        if commission_missing:
            status = 'Commission not entered yet.'
        else:
            status = 'Commission not required'
    elif not eligible_receipts:
        status = 'Commission collection outstanding'
    elif outstanding_cents > 0:
        status = 'Commission collection incomplete'
    else:
        status = 'Commission collected into chequing'
    return {
        'expected_cents': expected_cents,
        'eligible_received_cents': eligible_received_cents,
        'other_receipts_cents': other_receipts_cents,
        'outstanding_cents': outstanding_cents,
        'collection_date': collection_date,
        'status': status,
        'eligible_receipts': eligible_receipts,
        'other_receipts': other_receipts,
        'has_eligible_receipt': bool(eligible_receipts),
        'has_any_receipt': bool(receipts),
        'collection_complete': outstanding_cents is not None and outstanding_cents == 0,
    }


def _payout_stale_reason(transaction_file, state, expected_cents,
                         outside_required_cents) -> str:
    """Why a started payout must be reviewed before it continues."""
    if state is None:
        return ''
    if state.expected_total_cents != expected_cents:
        return 'The expected commission changed after the payout started.'
    if state.outside_required_cents != outside_required_cents:
        return 'The outside brokerage amount changed after the payout started.'
    since = state.checked_at or state.started_at
    if transaction_file.trust_deposits.filter(updated_at__gt=since).exists():
        return 'Trust entries changed after the payout started.'
    if transaction_file.trust_balance_payments.filter(updated_at__gt=since).exists():
        return 'Trust entries changed after the payout started.'
    return ''


def buyer_new_home_commission_figures(transaction_file, *, expected_cents=None,
                                         outside_required_cents=0, as_of=None):
    """Authoritative split of Buyer New Home trust receipts.

    Regular trust deposits are not builder commission income. Only active
    posted positive TrustBalancePayment rows explicitly classified with
    source_type=builder count as builder commission received. Active posted
    brokerage_account transfers reduce the remaining eligible commission.
    """
    if expected_cents is None:
        from billing.services import billing_sides_summary, billing_totals_summary
        expected_cents = billing_totals_summary(
            transaction_file, billing_sides_summary(transaction_file),
        ).get('total_cents') or 0
    from transactions.trust_workflow import (
        balance_payment_reversed_as_of, deposit_reversed_as_of,
        payout_reversed_as_of,
    )
    regular_deposits = 0
    builder_received = 0
    builder_cleared = 0
    builder_pending = 0
    other_balance_receipts = 0
    for deposit in transaction_file.trust_deposits.all():
        if (deposit.is_void or not deposit.is_posted
                or (deposit.amount_cents or 0) <= 0):
            continue
        if getattr(deposit, 'reverses_payout_id', None):
            continue
        if deposit_reversed_as_of(deposit, as_of):
            continue
        if as_of is not None and deposit.date_deposited and deposit.date_deposited > as_of:
            continue
        regular_deposits += deposit.amount_cents
    for payment in transaction_file.trust_balance_payments.all():
        if (payment.is_void or not payment.is_posted
                or (payment.amount_cents or 0) <= 0):
            continue
        if getattr(payment, 'reverses_payout_id', None):
            continue
        if balance_payment_reversed_as_of(payment, as_of):
            continue
        if as_of is not None and payment.date_deposited and payment.date_deposited > as_of:
            continue
        if (payment.source_type or '').strip().lower() == 'builder':
            builder_received += payment.amount_cents
            if payment.date_cleared and (
                as_of is None or payment.date_cleared <= as_of
            ):
                builder_cleared += payment.amount_cents
            else:
                builder_pending += payment.amount_cents
        else:
            other_balance_receipts += payment.amount_cents
    transferred_to_chequing = 0
    excess_returned = 0
    for payout in transaction_file.trust_payouts.all():
        if (payout.is_void or not payout.is_posted
                or payout.is_credit_reversal):
            continue
        if payout_reversed_as_of(payout, as_of):
            continue
        if payout.payment_type == 'brokerage_account':
            transferred_to_chequing += abs(payout.amount_cents or 0)
        elif payout.payment_type == 'seller_lawyer':
            excess_returned += abs(payout.amount_cents or 0)
    expected_cents = max(0, expected_cents or 0)
    builder_received_net = max(0, builder_received - excess_returned)
    target_cents = max(0, expected_cents - max(0, outside_required_cents or 0))
    eligible_total = min(builder_received_net, target_cents) if expected_cents > 0 else 0
    eligible_cleared_total = (
        min(max(0, builder_cleared - excess_returned), target_cents)
        if expected_cents > 0 else 0
    )
    return {
        'expected_cents': expected_cents,
        'regular_deposits_cents': regular_deposits,
        'other_balance_receipts_cents': other_balance_receipts,
        'builder_commission_received_cents': builder_received_net,
        'builder_commission_receipts_total_cents': builder_received,
        'builder_commission_cleared_cents': max(0, builder_cleared - excess_returned),
        'builder_commission_pending_clearance_cents': min(
            builder_pending, target_cents if expected_cents > 0 else builder_pending,
        ),
        'excess_returned_cents': excess_returned,
        'transferred_to_chequing_cents': transferred_to_chequing,
        'outstanding_commission_cents': max(0, expected_cents - builder_received_net),
        'excess_commission_cents': max(0, builder_received_net - expected_cents),
        'eligible_commission_remaining_cents': max(
            0, eligible_total - transferred_to_chequing,
        ),
        'eligible_cleared_remaining_cents': max(
            0, eligible_cleared_total - transferred_to_chequing,
        ),
    }


def commission_payout_summary(transaction_file) -> dict:
    """Everything the Trust tab needs to show and gate the payout workflow.

    The equality check decides whether the payout may *start*. Once it has
    started the stored snapshot drives the steps, so paying the outside
    brokerage does not turn the file back into a shortfall. Billing or trust
    changes after the snapshot are flagged for review instead of continuing.
    """
    from billing.services import billing_sides_summary, billing_totals_summary

    cancelled = transaction_file.status == 'cancelled'
    workflow_kind = transaction_workflow(transaction_file)
    applies = payout_applies(transaction_file) and not cancelled
    sides = billing_sides_summary(transaction_file)
    totals = billing_totals_summary(transaction_file, sides)
    expected_cents = totals['total_cents']
    current_cents = trust_current_balance_cents(transaction_file)
    complete = totals['complete'] and expected_cents > 0
    builder_workflow = workflow_kind in NEW_HOME_WORKFLOWS or workflow_kind in {
        WORKFLOW_SHAY_SELLER, WORKFLOW_SHAY_DUAL,
    }
    workflow_label = (
        'Builder commission settlement' if workflow_kind in NEW_HOME_WORKFLOWS
        else ('Shay Homes settlement' if workflow_kind in {WORKFLOW_SHAY_SELLER, WORKFLOW_SHAY_DUAL}
              else 'Commission settlement')
    )

    outside_rows = outside_brokerage_summary(transaction_file, sides) if applies else []
    outside_required = sum(
        row['amount_cents'] for row in outside_rows if row['state'] == 'amount'
    )
    is_buyer_new_home = workflow_kind == WORKFLOW_BUYER_NEW_HOME
    new_home_figures = (
        buyer_new_home_commission_figures(
            transaction_file,
            expected_cents=expected_cents,
            outside_required_cents=outside_required,
        )
        if is_buyer_new_home else None
    )
    if not complete:
        status = 'incomplete'
    elif is_buyer_new_home:
        builder_received_for_status = new_home_figures['builder_commission_received_cents']
        if builder_received_for_status == expected_cents:
            status = 'matched'
        elif builder_received_for_status < expected_cents:
            status = 'shortfall'
        else:
            status = 'excess'
    elif current_cents == expected_cents:
        status = 'matched'
    elif current_cents < expected_cents:
        status = 'shortfall'
    else:
        status = 'excess'

    from transactions.trust_workflow import (
        cleared_available_cents, financial_shortfall_state,
    )
    cleared_cents = cleared_available_cents(transaction_file)
    settlement_cleared_cents = (
        new_home_figures['builder_commission_cleared_cents']
        if is_buyer_new_home else cleared_cents
    )
    financial_state = financial_shortfall_state(transaction_file)
    trust_hold_blocked = bool(
        financial_state['on_hold'] or financial_state['shortfall_cents'] > 0
    )
    from transactions.models import CommissionPayoutState
    state = CommissionPayoutState.objects.filter(file=transaction_file).first()
    started = state is not None
    stale_reason = _payout_stale_reason(
        transaction_file, state, expected_cents, outside_required,
    ) if started else ''

    outside_paid = _posted_payout_cents(transaction_file, 'outside_brokerage')
    lawyer_paid = _posted_payout_cents(transaction_file, 'seller_lawyer')
    transfer_paid = _posted_payout_cents(transaction_file, 'brokerage_account')
    if is_buyer_new_home:
        transfer_paid = new_home_figures['transferred_to_chequing_cents']
    trust_agent_paid = _posted_payout_cents(transaction_file, 'agent_payout')
    agent_payout_progress = agent_payout_progress_summary(
        transaction_file, sides=sides,
    )
    agent_paid = agent_payout_progress['posted_cents']
    other_paid = _posted_payout_cents(transaction_file, 'other')
    total_paid = outside_paid + lawyer_paid + transfer_paid + trust_agent_paid + other_paid
    outside_remaining = max(0, outside_required - outside_paid)

    if not applies:
        workflow = 'not_applicable'
    elif not complete:
        workflow = 'incomplete'
    elif not started:
        workflow = status
    elif stale_reason:
        workflow = 'stale'
    elif outside_remaining > 0:
        workflow = 'paying_outside'
    elif is_buyer_new_home:
        required_transfer_cents = max(0, expected_cents - outside_required)
        if transfer_paid >= required_transfer_cents:
            workflow = 'completed'
        else:
            workflow = 'ready_for_transfer'
    elif current_cents > 0:
        workflow = 'ready_for_transfer'
    else:
        workflow = 'completed'

    resale = applies and resale_settlement(transaction_file)
    waiting_cheque = None
    if applies:
        waiting_cheque = next((
            row for row in _active_posted_payouts(transaction_file)
            if (row.payment_type in {'seller_lawyer', 'outside_brokerage'} or not row.ledger_date)
            and row.method == 'cheque' and not row.date_cleared
        ), None)
    can_start = (
        applies and not waiting_cheque and not started and complete and status == 'matched'
        and settlement_cleared_cents >= expected_cents and not trust_hold_blocked
    )
    can_record_outside = (
        applies and not waiting_cheque and started and not stale_reason
        and outside_remaining > 0 and current_cents > 0 and cleared_cents > 0
        and not trust_hold_blocked
    )
    can_transfer = (
        applies and not waiting_cheque and started and not stale_reason
        and outside_remaining == 0
        and (
            new_home_figures['eligible_commission_remaining_cents'] > 0
            and new_home_figures['eligible_cleared_remaining_cents'] > 0
            if is_buyer_new_home
            else current_cents > 0 and cleared_cents > 0
        )
        and not trust_hold_blocked
    )
    # New agent payments are recorded from brokerage chequing, not trust.
    # Historical direct-trust agent payout records remain readable.
    can_record_agent_payout = False
    can_record_lawyer = (
        applies and not waiting_cheque and not started and status == 'excess'
        and current_cents > 0 and cleared_cents > 0 and not trust_hold_blocked
    )

    from transactions.trust_workflow import (
        balance_payment_reversed_as_of, deposit_reversed_as_of,
    )
    active_deposits = [
        entry for entry in transaction_file.trust_deposits.all()
        if entry.is_posted and not entry.is_void
        and (entry.amount_cents or 0) > 0
        and not getattr(entry, 'reverses_payout_id', None)
        and not deposit_reversed_as_of(entry)
    ]
    active_balance_payments = [
        entry for entry in transaction_file.trust_balance_payments.all()
        if entry.is_posted and not entry.is_void
        and (entry.amount_cents or 0) > 0
        and not getattr(entry, 'reverses_payout_id', None)
        and not balance_payment_reversed_as_of(entry)
    ]
    received_cents = sum(
        entry.amount_cents for entry in active_deposits
    ) + sum(
        entry.amount_cents for entry in active_balance_payments
    )
    pending_clearance_cents = sum(
        entry.amount_cents for entry in active_deposits if not entry.date_cleared
    ) + sum(
        entry.amount_cents for entry in active_balance_payments if not entry.date_cleared
    )
    if is_buyer_new_home:
        received_cents = new_home_figures['builder_commission_received_cents']
        commission_received_cents = new_home_figures['builder_commission_received_cents']
        outstanding_commission_cents = new_home_figures['outstanding_commission_cents']
        shortfall_cents = new_home_figures['outstanding_commission_cents']
        excess_cents = new_home_figures['excess_commission_cents']
        difference_cents = (
            new_home_figures['outstanding_commission_cents']
            - new_home_figures['excess_commission_cents']
        )
    else:
        commission_received_cents = received_cents
        outstanding_commission_cents = max(0, expected_cents - current_cents)
        shortfall_cents = max(0, expected_cents - current_cents)
        excess_cents = max(0, current_cents - expected_cents)
        difference_cents = expected_cents - current_cents
    agent_payment_status = {
        'paid': 'Paid',
        'partial': 'Partially paid',
    }.get(agent_payout_progress['status'], 'Pending / not recorded')
    if not applies:
        brokerage_transfer_status = 'Not applicable'
    elif waiting_cheque:
        brokerage_transfer_status = 'Waiting for cheque clearance'
    elif not started:
        brokerage_transfer_status = 'Awaiting settlement start'
    elif outside_remaining > 0:
        brokerage_transfer_status = 'Outside brokerage payment outstanding'
    elif (
        new_home_figures['eligible_commission_remaining_cents'] > 0
        if is_buyer_new_home else current_cents > 0
    ):
        brokerage_transfer_status = 'Ready to transfer to chequing'
    else:
        brokerage_transfer_status = 'Transferred / ledger zero'
    buyer_new_home_fields = (
        {key: value for key, value in new_home_figures.items()}
        if is_buyer_new_home else {
            'regular_deposits_cents': 0,
            'other_balance_receipts_cents': 0,
            'builder_commission_received_cents': 0,
            'builder_commission_cleared_cents': 0,
            'builder_commission_pending_clearance_cents': 0,
            'transferred_to_chequing_cents': 0,
            'eligible_commission_remaining_cents': 0,
            'eligible_cleared_remaining_cents': 0,
        }
    )
    return {
        'applies': applies,
        'cancelled': cancelled,
        'workflow_kind': workflow_kind,
        'workflow_label': workflow_label,
        'builder_workflow': builder_workflow,
        'is_new_home': workflow_kind in NEW_HOME_WORKFLOWS,
        'billing_sides': sides,
        'complete': complete,
        'incomplete_sides': totals['incomplete_sides'],
        'expected_cents': expected_cents,
        'commission_cents': totals['commission_cents'],
        'gst_cents': totals['gst_cents'],
        'current_cents': current_cents,
        'received_cents': received_cents,
        'commission_received_cents': commission_received_cents,
        'outstanding_commission_cents': outstanding_commission_cents,
        'pending_clearance_cents': pending_clearance_cents,
        'regular_deposits_cents': buyer_new_home_fields['regular_deposits_cents'],
        'other_balance_receipts_cents': buyer_new_home_fields['other_balance_receipts_cents'],
        'builder_commission_received_cents': buyer_new_home_fields['builder_commission_received_cents'],
        'builder_commission_cleared_cents': buyer_new_home_fields['builder_commission_cleared_cents'],
        'builder_commission_pending_clearance_cents': buyer_new_home_fields['builder_commission_pending_clearance_cents'],
        'transferred_to_chequing_cents': buyer_new_home_fields['transferred_to_chequing_cents'],
        'eligible_commission_remaining_cents': buyer_new_home_fields['eligible_commission_remaining_cents'],
        'eligible_cleared_remaining_cents': buyer_new_home_fields['eligible_cleared_remaining_cents'],
        'settlement_cleared_cents': settlement_cleared_cents,
        'is_buyer_new_home': is_buyer_new_home,
        'agent_payment_status': agent_payment_status,
        'brokerage_transfer_status': brokerage_transfer_status,
        'status': status,
        'difference_cents': difference_cents,
        'shortfall_cents': shortfall_cents,
        'excess_cents': excess_cents,
        'started': started,
        'state': state,
        'stale_reason': stale_reason,
        'workflow': workflow,
        'outside_rows': outside_rows,
        'outside_required_cents': outside_required,
        'outside_paid_cents': outside_paid,
        'outside_remaining_cents': outside_remaining,
        'lawyer_paid_cents': lawyer_paid,
        'transfer_paid_cents': transfer_paid,
        'agent_paid_cents': agent_paid,
        'trust_agent_paid_cents': trust_agent_paid,
        'agent_payout_expected_cents': agent_payout_progress['expected_cents'],
        'remaining_agent_payable_cents': agent_payout_progress['remaining_cents'],
        'agent_fully_paid': agent_payout_progress['fully_paid'],
        'agent_partially_paid': agent_payout_progress['partially_paid'],
        'agent_payout_recorded': agent_payout_progress['fully_paid'],
        'other_paid_cents': other_paid,
        'total_paid_cents': total_paid,
        'available_cents': current_cents,
        'cleared_available_cents': cleared_cents,
        'trust_hold_blocked': trust_hold_blocked,
        'resale': resale,
        'waiting_cheque': waiting_cheque,
        'income_locked': (
            resale and complete and not trust_hold_blocked
            and (not stale_reason if started else status == 'matched')
        ),
        'can_start': can_start,
        'can_record_outside': can_record_outside,
        'can_transfer': can_transfer,
        'can_record_agent_payout': can_record_agent_payout,
        'can_record_lawyer': can_record_lawyer,
        'outside_cap_cents': min(outside_remaining, max(0, current_cents), max(0, cleared_cents)),
        'transfer_cap_cents': (
            min(
                new_home_figures['eligible_cleared_remaining_cents'],
                max(0, current_cents), max(0, cleared_cents),
            )
            if is_buyer_new_home
            else min(max(0, current_cents), max(0, cleared_cents))
        ),
        'lawyer_suggested_cents': (
            min(
                new_home_figures['excess_commission_cents'],
                max(0, cleared_cents),
            )
            if is_buyer_new_home
            else min(max(0, current_cents - expected_cents), max(0, cleared_cents))
        ),
        'snapshot_expected_cents': state.expected_total_cents if state else None,
        'snapshot_outside_cents': state.outside_required_cents if state else None,
        'trust_at_start_cents': state.trust_at_start_cents if state else None,
    }


def capture_commission_snapshot(transaction_file, actor=None, summary=None):
    """Append a versioned billing-calculation snapshot for trust distribution."""
    from core.models import AuditLog
    from transactions.models import (
        CommissionCalculationSnapshot, FileAgentAllocation,
    )

    if summary is None:
        summary = commission_payout_summary(transaction_file)
    last_version = (
        CommissionCalculationSnapshot.objects.filter(file=transaction_file)
        .order_by('-version').values_list('version', flat=True).first() or 0
    )
    allocations = []
    for allocation in FileAgentAllocation.objects.filter(file=transaction_file).select_related('agent'):
        allocations.append({
            'agent': allocation.agent.full_name,
            'side': allocation.side,
            'allocation_type': allocation.allocation_type,
            'percentage': str(allocation.percentage) if allocation.percentage is not None else '',
            'fixed_amount_cents': allocation.fixed_amount_cents,
        })
    if not allocations:
        for record in transaction_file.commission_records.select_related('agent'):
            allocations.append({
                'agent': record.agent.full_name,
                'final_pay_cents': record.final_pay_cents,
            })
    snapshot = CommissionCalculationSnapshot.objects.create(
        file=transaction_file,
        version=last_version + 1,
        file_number=transaction_file.file_number,
        gross_commission_cents=summary.get('commission_cents') or 0,
        gst_cents=summary.get('gst_cents') or 0,
        total_commission_cents=summary.get('expected_cents') or 0,
        outside_brokerage_cents=summary.get('outside_required_cents') or 0,
        brokerage_entitlement_cents=max(
            0,
            (summary.get('expected_cents') or 0)
            - (summary.get('outside_required_cents') or 0),
        ),
        agent_allocations=allocations,
        created_by=actor,
    )
    AuditLog.record(
        actor, 'Commission calculation snapshot created',
        'CommissionCalculationSnapshot', snapshot.pk,
        f'{transaction_file.file_number}: snapshot v{snapshot.version}, '
        f'total {snapshot.total_commission_cents} cents, '
        f'outside brokerage {snapshot.outside_brokerage_cents} cents.',
    )
    return snapshot


def _billing_gap_message(transaction_file, fallback):
    from billing.services import (
        billing_completion_messages, billing_sides_summary, billing_totals_summary,
    )
    sides = billing_sides_summary(transaction_file)
    gaps = billing_completion_messages(transaction_file, billing_totals_summary(transaction_file, sides))
    return ' '.join(gaps) or fallback


@transaction.atomic
def start_commission_payout(transaction_file, actor=None):
    """Explicitly start payout from a matched, complete position."""
    from django.db import IntegrityError, transaction
    from transactions.models import CommissionPayoutState

    summary = commission_payout_summary(transaction_file)
    if not summary['applies']:
        raise ValueError(
            'The commission settlement workflow applies to Seller, Dual and Buyer New Home files.',
        )
    if summary.get('trust_hold_blocked'):
        raise ValueError(
            'Resolve the trust financial hold or shortfall and complete the '
            'documented review before starting the commission payout.'
        )
    if summary['started']:
        raise ValueError('The commission payout has already started for this file.')
    if not summary['complete']:
        raise ValueError(
            _billing_gap_message(transaction_file, 'Enter the Billing commission before starting the payout.')
        )
    if summary['waiting_cheque']:
        raise ValueError('Confirm the recipient deposited the outstanding cheque before starting payout.')
    if summary['status'] != 'matched':
        raise ValueError(
            'Current Trust must equal the expected total commission before the '
            'payout can start.'
        )
    if summary.get('settlement_cleared_cents', summary['cleared_available_cents']) \
            < summary['expected_cents']:
        raise ValueError(
            'All required trust funds must be cleared before commission '
            'distribution can start.'
        )
    now = timezone.now()
    try:
        with transaction.atomic():
            state = CommissionPayoutState.objects.create(
                file=transaction_file,
                expected_total_cents=summary['expected_cents'],
                outside_required_cents=summary['outside_required_cents'],
                trust_at_start_cents=summary['current_cents'],
                started_at=now,
                checked_at=now,
                started_by=actor,
            )
            capture_commission_snapshot(transaction_file, actor=actor, summary=summary)
            return state
    except IntegrityError as exc:
        raise ValueError('The commission payout has already started for this file.') from exc


def recalculate_commission_payout(transaction_file, actor=None):
    """Safely move the payout snapshot forward after a flagged change.

    The administrator must first resolve any difference between Current Trust
    and the new expected total, and already-recorded payments are never
    rewound. Payments that now exceed what is required are refused for manual
    review rather than silently written off.
    """
    from django.utils import timezone as tz

    from transactions.models import CommissionPayoutState
    state = CommissionPayoutState.objects.filter(file=transaction_file).first()
    if state is None:
        raise ValueError('The commission payout has not started for this file.')
    summary = commission_payout_summary(transaction_file)
    if not summary['complete']:
        raise ValueError(_billing_gap_message(transaction_file, 'Enter the Billing commission before recalculating.'))
    # Once the payout has started, Current Trust is no longer compared with the
    # full expected total: the payments recorded since the start have reduced it.
    # Payments made before the start (for example a seller's-lawyer excess
    # payment) are already reflected in ``trust_at_start_cents`` and must not be
    # deducted a second time.
    paid_since_start = _posted_payout_cents_since(
        transaction_file, state.started_at,
    )
    remaining_expected = summary['expected_cents'] - paid_since_start
    if summary['current_cents'] != remaining_expected:
        raise ValueError(
            'Current Trust must equal the expected total commission less the '
            'payments recorded since the payout started. Correct Billing or '
            'the trust entries first.'
        )
    if summary['outside_paid_cents'] > summary['outside_required_cents']:
        raise ValueError(
            'More has been paid to the outside brokerage than is now required. '
            'Review those payments manually.'
        )
    if paid_since_start > summary['expected_cents']:
        raise ValueError(
            'Recorded payments exceed the expected total commission. Review the '
            'payments manually.'
        )
    now = tz.now()
    state.expected_total_cents = summary['expected_cents']
    state.outside_required_cents = summary['outside_required_cents']
    # ``trust_at_start_cents`` is the original start snapshot and must not be
    # rewritten by a later recalculation; payments have already reduced the
    # live balance since then.
    state.checked_at = now
    state.recalculated_at = now
    state.recalculated_by = actor
    state.save(update_fields=[
        'expected_total_cents', 'outside_required_cents',
        'checked_at', 'recalculated_at', 'recalculated_by',
    ])
    capture_commission_snapshot(transaction_file, actor=actor, summary=summary)
    return state


def trust_debit_balance_error(transaction_file, amount_cents) -> str:
    """A new posted debit may never take a file's trust balance below zero.

    Existing negative balances are preserved and flagged for review; this only
    stops a new entry from making the position worse.
    """
    from core.money import format_cad_cents

    if amount_cents is None or amount_cents >= 0:
        return ''
    current = trust_current_balance_cents(transaction_file)
    if current + amount_cents < 0:
        return (
            'This would take Current Trust below zero. The recorded balance is '
            f'{format_cad_cents(current)}; a historical negative balance stays '
            'flagged for review and is never corrected automatically.'
        )
    return ''


def trust_payment_balance_error(transaction_file, amount_cents) -> str:
    """An outgoing trust payment cannot exceed the recorded balance."""
    from core.money import format_cad_cents

    current = trust_current_balance_cents(transaction_file)
    if amount_cents is not None and amount_cents > current:
        return (
            'The payment is more than Current Trust '
            f'({format_cad_cents(current)}). Record only money actually held.'
        )
    return ''


def record_trust_payout(transaction_file, *, payment_type, amount_cents, date_paid,
                        paid_to, cheque_date=None, reference='', notes='',
                        actor=None, side='', method='cheque', date_cleared=None,
                        scan=None, migrated=False):
    """Record one confirmed outgoing payment and post its single DR entry.

    Uses the same authoritative validation layer as the Trust tab and reviewed
    trust workflow so alternative views cannot bypass financial restrictions.
    """
    from transactions.models import TrustPayout
    from transactions.trust_workflow import (
        create_refund_allocations, refund_plan_for_payment,
        refund_primary_fields, validate_trust_payout_fields,
    )

    from transactions.models import TrustFileProfile

    if amount_cents is None or amount_cents <= 0:
        raise ValueError('The payment amount must be greater than zero.')
    if not date_paid:
        raise ValueError('Enter the date the payment was made.')
    if not (paid_to or '').strip():
        raise ValueError('Enter who the payment was made to.')
    with transaction.atomic():
        # Serialize writes on SQLite before re-reading balances and duplicates.
        TrustFileProfile.objects.get_or_create(
            file=transaction_file,
            defaults={
                'side': transaction_file.representation,
                'deal_type': transaction_file.deal_type or 'resale',
            },
        )
        TrustFileProfile.objects.filter(file=transaction_file).update(
            updated_at=timezone.now(),
        )
        validate_trust_payout_fields(
            transaction_file,
            payment_type=payment_type,
            amount_cents=amount_cents,
            date_paid=date_paid,
            date_cleared=date_cleared,
            paid_to=paid_to,
            method=method,
            reference=reference,
            notes=notes,
            scan=scan,
            cheque_date=cheque_date,
            migrated=migrated,
        )
        is_buyer_resale_deposit_transfer = bool(
            payment_type in {'listing_brokerage', 'seller_lawyer'}
            and transaction_workflow(transaction_file) == WORKFLOW_BUYER_RESALE
        )
        summary = commission_payout_summary(transaction_file)
        if is_buyer_resale_deposit_transfer:
            pass
        elif payment_type == 'outside_brokerage':
            if not summary['started']:
                raise ValueError(
                    'Start the commission payout before recording the outside '
                    'brokerage payment.'
                )
            if summary['stale_reason']:
                raise ValueError(
                    'The payout is flagged for review. Recalculate it before recording '
                    'another payment.'
                )
            if amount_cents > summary['outside_remaining_cents']:
                raise ValueError(
                    'The outside brokerage payment cannot be more than the remaining '
                    'amount payable.'
                )
        elif payment_type == 'brokerage_account':
            if not summary['started']:
                raise ValueError('Start the commission payout before transferring funds.')
            if summary['stale_reason']:
                raise ValueError(
                    'The payout is flagged for review. Recalculate it before recording '
                    'another payment.'
                )
            if summary['outside_remaining_cents'] > 0:
                raise ValueError(
                    'Record the outside brokerage payment in full before transferring '
                    'the remainder to the brokerage account.'
                )
            if transaction_workflow(transaction_file) == WORKFLOW_BUYER_NEW_HOME:
                figures = buyer_new_home_commission_figures(
                    transaction_file,
                    expected_cents=summary['expected_cents'],
                    outside_required_cents=summary['outside_required_cents'],
                    as_of=date_paid,
                )
                if amount_cents > figures['eligible_cleared_remaining_cents']:
                    raise ValueError(
                        'Only eligible cleared builder commission can be transferred. '
                        'Available to transfer: '
                        f"{format_cad_cents(figures['eligible_cleared_remaining_cents'])}."
                    )
        elif payment_type == 'seller_lawyer':
            if not summary['applies']:
                raise ValueError(
                    'An excess return payment is only available on an applicable '
                    'commission settlement file.'
                )
            if summary['started']:
                raise ValueError(
                    'The commission payout has already started. Record any further '
                    'payment as a reviewed correction instead.'
                )
            if summary['status'] != 'excess':
                raise ValueError(
                    "The excess return payment is only offered while Current Trust is "
                    'more than the expected total.'
                )
        plan = refund_plan_for_payment(
            transaction_file, payment_type=payment_type, payee=paid_to,
            amount_cents=amount_cents, date_paid=date_paid, scan=scan,
        )
        primary = refund_primary_fields(plan)
        payout = TrustPayout.objects.create(
            file=transaction_file,
            payment_type=payment_type,
            side=side or '',
            amount_cents=amount_cents,
            paid_to=paid_to.strip(),
            date_paid=date_paid,
            cheque_date=cheque_date,
            date_cleared=date_cleared,
            method=method or 'cheque',
            reference=(reference or '').strip(),
            notes=(notes or '').strip(),
            scan=scan or None,
            migrated=migrated,
            refund_of_deposit=primary['refund_of_deposit'],
            refund_of_balance_payment=primary['refund_of_balance_payment'],
            refund_recipient_type=primary['refund_recipient_type'],
            created_by=actor,
        )
        if plan:
            create_refund_allocations(payout, plan, actor=actor)
        if (payment_type == 'brokerage_account'
                and (resale_settlement(transaction_file)
                     or transaction_workflow(transaction_file) == WORKFLOW_BUYER_NEW_HOME)):
            notify_brokerage_commission_received(
                transaction_file,
                event_reference=f'commission-received:trust-payout:{payout.pk}',
            )
        return payout


def pending_trust_amount_cents(transaction_file) -> int:
    """Entries recorded without a deposit date, so not counted yet."""
    total = 0
    deposits = list(transaction_file.trust_deposits.all())
    for deposit in deposits:
        if not deposit.is_void and not deposit.is_posted and deposit.amount_cents:
            total += deposit.amount_cents
    for payment in transaction_file.trust_balance_payments.all():
        if not payment.is_void and not payment.is_posted and payment.amount_cents:
            total += payment.amount_cents
    if not deposits:
        legacy_cents = transaction_file.trust_balance_cents or 0
        if legacy_cents > 0 and not transaction_file.date_cheque_deposited:
            total += legacy_cents
    return total


def sync_opening_trust_deposit(transaction_file, actor=None, *, payer='', cheque_date=None, scan=None):
    """Keep the opening trust deposit in step with the file's trust record.

    The amount and the received/deposited dates entered when the file was
    created are the opening trust credit. This keeps one dedicated deposit row
    in step with them so the Trust tab lists that deposited value and any
    further trust received can be added on top of it.

    A row that is already posted history is never rewritten: posted entries
    are locked, and a correction needs the workflow that is still to be agreed
    with the broker and accountant.
    """
    from transactions.models import TrustDeposit, TrustFileProfile
    from transactions.trust_workflow import (
        _check_not_future, _check_posting_period, allocate_receipt_number,
    )

    profile = TrustFileProfile.objects.filter(file=transaction_file).first()
    if (
        transaction_file.deal_type == 'shay_homes'
        or (profile is not None and profile.initial_deposit_held_by_builder)
    ):
        # Shay Homes initial deposit is held by the builder and must never be
        # generated as a brokerage trust receipt or ledger credit.
        return None
    date_received = transaction_file.date_cheque_received
    date_deposited = transaction_file.date_cheque_deposited
    _check_not_future(date_received, 'Date received')
    _check_not_future(date_deposited, 'Deposit date')
    _check_posting_period(date_deposited)
    if date_received and date_deposited and date_deposited < date_received:
        raise ValueError('Date deposited cannot be earlier than date received.')
    amount_cents = transaction_file.trust_balance_cents
    payer_name = ''
    if transaction_file.pk:
        link = transaction_file.file_contacts.select_related('contact').filter(
            role__in=['buyer', 'seller'],
        ).order_by('pk').first()
        if link is not None and link.contact_id:
            contact = link.contact
            payer_name = (
                contact.company or f'{contact.first_name} {contact.last_name}'.strip()
                or 'Client / Depositor'
            )
    payer_name = (payer_name or 'Client / Depositor')[:150]
    opening_reference = f'OPENING-{transaction_file.file_number}'
    opening = transaction_file.trust_deposits.filter(is_opening=True).first()
    if opening is not None:
        if opening.is_posted or opening.is_void:
            return opening
        opening.amount_cents = amount_cents
        opening.date_received = date_received
        opening.date_deposited = date_deposited
        opening.deposited = bool(amount_cents and date_deposited)
        if opening.is_posted and opening.amount_cents > 0:
            opening.date_cleared = opening.date_cleared or date_deposited
        if not opening.payer:
            opening.payer = payer_name
        if not opening.method:
            opening.method = 'cheque'
        if not opening.reference:
            opening.reference = opening_reference
        if opening.is_posted and opening.receipt_no is None:
            opening.receipt_no = allocate_receipt_number()
        opening.save(update_fields=[
            'amount_cents', 'date_received', 'date_deposited', 'date_cleared', 'deposited',
            'payer', 'method', 'reference', 'receipt_no', 'updated_at',
        ])
        return opening

    if not amount_cents or amount_cents <= 0:
        return None
    return TrustDeposit.objects.create(
        file=transaction_file,
        amount_cents=amount_cents,
        date_received=date_received,
        date_deposited=date_deposited,
        date_cleared=date_deposited,
        deposited=bool(date_deposited),
        payer=payer or payer_name,
        cheque_date=cheque_date,
        scan=scan,
        created_by=actor,
        method='cheque',
        reference=opening_reference,
        receipt_no=allocate_receipt_number() if date_deposited else None,
        is_opening=True,
    )


def trust_opening_breakdown(transaction_file) -> dict:
    """Split the recorded trust into the opening deposit and later entries.

    Only valid posted receipts are counted: voided, reversed and unreceived
    entries are excluded. The combined received-since-initial figure includes
    later deposits and Add Balance receipts after the opening deposit.
    """
    from transactions.trust_workflow import (
        balance_payment_reversed_as_of, deposit_reversed_as_of,
    )
    deposits = list(transaction_file.trust_deposits.all())
    valid_deposits = [
        item for item in deposits
        if item.is_posted and not item.is_void
        and not getattr(item, 'reverses_payout_id', None)
        and not deposit_reversed_as_of(item)
    ]
    opening = next((item for item in valid_deposits if item.is_opening), None)
    if opening is None:
        opening = next((item for item in valid_deposits if item.legacy_imported), None)
    if opening is None and valid_deposits:
        opening = min(valid_deposits, key=lambda item: (item.date_deposited, item.pk))

    opening_cents = 0
    additional_cents = 0
    additional_count = 0
    for deposit in valid_deposits:
        if opening is not None and deposit.pk == opening.pk:
            opening_cents += deposit.amount_cents
        else:
            additional_cents += deposit.amount_cents
            additional_count += 1

    if opening is None and not deposits:
        recorded = transaction_file.trust_balance_cents or 0
        if recorded > 0 and transaction_file.date_cheque_deposited:
            opening_cents = recorded

    valid_balance_payments = [
        payment for payment in transaction_file.trust_balance_payments.all()
        if payment.is_posted and not payment.is_void
        and not getattr(payment, 'reverses_payout_id', None)
        and not balance_payment_reversed_as_of(payment)
    ]
    payments_cents = sum(
        payment.amount_cents for payment in valid_balance_payments
    )
    return {
        'opening': opening,
        'opening_cents': opening_cents,
        'additional_cents': additional_cents,
        'additional_count': additional_count,
        'balance_payments_cents': payments_cents,
        'received_since_initial_cents': additional_cents + payments_cents,
        'received_since_initial_count': additional_count + len(valid_balance_payments),
    }

def balance_type(balance_cents) -> str:
    """CR for a positive trust balance, DR for an overdrawn one, dash for zero."""
    if balance_cents > 0:
        return 'CR'
    if balance_cents < 0:
        return 'DR'
    return '—'


def trust_account_report(search='', date_from=None, date_to=None) -> dict:
    """Trust report grouped by file, newest activity first.

    Only files with at least one eligible trust row in the selected period
    appear in the groups. When From/To dates are supplied, the opening balance
    is the cumulative trust balance immediately before the From date, each row
    carries a running balance from that opening, and the group closing balance
    is as of the To date (or the end of the ledger when To is blank). Files
    with a trust amount but no deposit date stay in ``pending_files``.
    """
    from transactions.models import TransactionFile

    files = TransactionFile.objects.filter(
        Q(trust_balance_cents__gt=0)
        | Q(trust_deposits__isnull=False)
        | Q(trust_balance_payments__isnull=False)
        | Q(trust_payouts__isnull=False)
    ).exclude(status='void')
    if search:
        files = files.filter(
            Q(file_number__icontains=search) | Q(address__icontains=search)
            | Q(trade_reference__icontains=search) | Q(cancelled_offers__trade_reference__icontains=search)
            | Q(offer_number__gt=1)
        )
    files = files.select_related(
        'agent__user', 'buyer_agent__user', 'seller_agent__user'
    ).prefetch_related(
        'trust_deposits', 'trust_balance_payments', 'trust_payouts',
    ).distinct().order_by('file_number')

    date_filtered = bool(date_from or date_to)
    needle = (search or '').casefold()
    groups = []
    pending_files = []
    for transaction_file in files:
        attempts = {}
        for entry in trust_transactions(transaction_file):
            number = getattr(entry.get('entry'), 'offer_number', 1)
            attempts.setdefault(number, []).append(entry)
        references = {transaction_file.offer_number: transaction_file.trade_reference}
        if transaction_file.offer_number > 1:
            references.update(transaction_file.cancelled_offers.values_list('number', 'trade_reference'))
        file_matches = (not needle or needle in transaction_file.address.casefold()
                        or needle in (transaction_file.file_number or '').casefold())
        for number, all_rows in attempts.items():
            label = references.get(number) or transaction_file.trade_label(number)
            if not file_matches and needle not in label.casefold():
                continue
            opening_cents = 0
            if date_filtered or transaction_file.offer_number > 1:
                if date_from:
                    opening_cents = sum(
                        (row['credit_cents'] or 0) - (row['debit_cents'] or 0)
                        for row in all_rows if row['date'] < date_from
                    )
                rows = []
                running = opening_cents
                for row in all_rows:
                    if date_from and row['date'] < date_from:
                        continue
                    if date_to and row['date'] > date_to:
                        continue
                    period_row = dict(row)
                    running += (period_row['credit_cents'] or 0) - (period_row['debit_cents'] or 0)
                    period_row['balance_cents'] = running
                    rows.append(period_row)
                closing_cents = running
            else:
                rows = all_rows
                closing_cents = rows[-1]['balance_cents'] if rows else 0
            # In a date-filtered ledger, include files that carry an opening
            # balance into the range even when there was no activity inside it.
            # Otherwise the ledger closing total silently omits dormant files and
            # disagrees with the Trial Balance as of the same end date.
            has_carry_forward = date_filtered and bool(opening_cents or closing_cents)
            if rows or has_carry_forward:
                groups.append({
                    'file': transaction_file,
                    'trade_number': label,
                    'cancelled_offer': number < transaction_file.offer_number,
                    'address': transaction_file.address,
                    'city': transaction_file.city,
                    'postal_code': transaction_file.postal_code,
                    'rows': rows,
                    'opening_cents': opening_cents,
                    'balance_cents': closing_cents,
                    'closing_cents': closing_cents,
                    'carried_forward_only': has_carry_forward and not rows,
                    'last_date': rows[-1]['date'] if rows else date.min,
                })
        pending_cents = pending_trust_amount_cents(transaction_file)
        if pending_cents > 0 and (file_matches or any(
            needle in (reference or transaction_file.trade_label(number)).casefold()
            for number, reference in references.items()
        )):
            pending_files.append({
                'file': transaction_file,
                'trade_number': transaction_file.file_number,
                'address': transaction_file.address,
                'amount_cents': pending_cents,
            })

    # Stable two-pass sort: most recent activity first, then trade number.
    groups.sort(key=lambda group: group['trade_number'])
    groups.sort(key=lambda group: group['last_date'], reverse=True)

    return {
        'groups': groups,
        'file_count': len(groups),
        'entry_count': sum(len(group['rows']) for group in groups),
        'total_balance_cents': sum(group['balance_cents'] for group in groups),
        'opening_total_cents': sum(group['opening_cents'] for group in groups),
        'closing_total_cents': sum(group['closing_cents'] for group in groups),
        'date_filtered': date_filtered,
        'pending_files': pending_files,
        'pending_count': len(pending_files),
        'pending_total_cents': sum(
            item['amount_cents'] for item in pending_files
        ),
    }


def trust_ledger_trial_balance(as_of=None, search='', include_zero=False,
                               only_negative=False) -> dict:
    """Per-file trust balances as of a selected date, with a net total.

    One row per file that carries trust money. A file's balance is the sum of
    its trust transactions dated on or before ``as_of``: opening balance plus
    credits, minus adjustment and payout debits.

    A deposit dated after ``as_of`` contributes nothing to that date. Zero
    balances are hidden unless ``include_zero`` is set, and a deposit recorded
    without a deposited date is reported separately instead of being invented
    as a credit. Nothing is written, so opening or refreshing the report cannot
    duplicate a transaction.
    """
    from transactions.models import TransactionFile

    as_of = as_of or last_day_of_previous_month()
    files = TransactionFile.objects.filter(
        Q(trust_balance_cents__gt=0)
        | Q(trust_deposits__isnull=False)
        | Q(trust_balance_payments__isnull=False)
        | Q(trust_payouts__isnull=False)
    ).exclude(status='void').select_related(
        'agent__user', 'buyer_agent__user', 'seller_agent__user'
    ).prefetch_related(
        'trust_deposits', 'trust_balance_payments', 'trust_payouts',
    ).distinct().order_by('file_number')

    all_rows = []
    pending_files = []
    for transaction_file in files:
        pending_cents = pending_trust_amount_cents(transaction_file)
        if pending_cents > 0:
            pending_files.append({
                'file': transaction_file,
                'trade_number': transaction_file.file_number or '—',
                'address': transaction_file.address or 'Address not recorded',
                'amount_cents': pending_cents,
            })
        rows = trust_transactions(transaction_file, as_of=as_of)
        balance_cents = rows[-1]['balance_cents'] if rows else 0
        all_rows.append({
            'file': transaction_file,
            'trade_number': transaction_file.file_number or '—',
            'address': transaction_file.address or 'Address not recorded',
            'city': transaction_file.city,
            'postal_code': transaction_file.postal_code,
            'agent': transaction_file.agent.full_name if transaction_file.agent_id else '',
            'debit_cents': abs(balance_cents) if balance_cents < 0 else 0,
            'credit_cents': balance_cents if balance_cents > 0 else 0,
            'balance_cents': balance_cents,
            'balance_type': balance_type(balance_cents),
            'has_transaction': bool(rows),
        })

    needle = (search or '').strip().casefold()
    visible_rows = all_rows
    if needle:
        pending_files = [
            row for row in pending_files
            if needle in row['trade_number'].casefold() or needle in row['address'].casefold()
        ]
        visible_rows = [
            row for row in visible_rows
            if needle in row['trade_number'].casefold()
            or needle in row['address'].casefold()
        ]
    if only_negative:
        visible_rows = [row for row in visible_rows if row['balance_cents'] < 0]
    hidden_zero_count = 0
    if not include_zero:
        hidden_zero_count = sum(
            1 for row in visible_rows if row['balance_cents'] == 0
        )
        visible_rows = [row for row in visible_rows if row['balance_cents'] != 0]

    displayed_total_cents = sum(row['balance_cents'] for row in visible_rows)
    all_total_cents = sum(row['balance_cents'] for row in all_rows)
    is_filtered = bool(needle) or only_negative

    return {
        'as_of': as_of,
        'rows': visible_rows,
        'row_count': len(visible_rows),
        'all_row_count': len(all_rows),
        'all_rows': all_rows,
        'displayed_total_cents': displayed_total_cents,
        'displayed_total_type': balance_type(displayed_total_cents),
        'displayed_debit_total_cents': sum(row['debit_cents'] for row in visible_rows),
        'displayed_credit_total_cents': sum(row['credit_cents'] for row in visible_rows),
        'all_total_cents': all_total_cents,
        'all_total_type': balance_type(all_total_cents),
        'totals_differ': is_filtered,
        'is_filtered': is_filtered,
        'negative_count': sum(
            1 for row in visible_rows if row['balance_cents'] < 0
        ),
        'all_negative_count': sum(
            1 for row in all_rows if row['balance_cents'] < 0
        ),
        'zero_count': sum(1 for row in all_rows if row['balance_cents'] == 0),
        'hidden_zero_count': hidden_zero_count,
        'pending_files': pending_files,
        'pending_count': len(pending_files),
        'pending_total_cents': sum(
            item['amount_cents'] for item in pending_files
        ),
    }


FILE_CONDITION_DATE_FIELDS = (
    ('mortgage_condition_date', 'Mortgage approval condition deadline', 'Mortgage condition due'),
    ('inspection_condition_date', 'Home inspection condition deadline', 'Home inspection condition due'),
    ('lawyer_condition_date', "Lawyer's approval condition deadline", "Lawyer's approval due"),
    ('other_condition_date', 'Other condition deadline', 'Other condition due'),
    ('condition_removal_date', 'Condition removal (existing general date)', 'Condition removal due'),
)


def file_calendar_date_events(transaction_file) -> list:
    """Current file date events available for explicit agent calendar action.

    The date is part of each source key: if a date changes or is deleted, a
    new key may be prepared but an existing Google event is never edited or
    removed automatically.
    """
    events = []
    for field_name, label, title_prefix in FILE_CONDITION_DATE_FIELDS:
        value = getattr(transaction_file, field_name, None)
        if value is None:
            continue
        display_label = label
        display_prefix = title_prefix
        if field_name == 'other_condition_date':
            custom = (getattr(transaction_file, 'other_condition_text', '') or '').strip()
            if custom:
                display_label = custom
                display_prefix = custom
        events.append({
            'kind': field_name,
            'kind_label': display_label,
            'source_type': 'file_date',
            'source_key': f'file_date:{transaction_file.pk}:{field_name}:{value.isoformat()}',
            'title': f'{display_prefix} – {transaction_file.address}',
            'event_date': value,
            'start_time': None,
            'description': (
                f'{display_label} for file {transaction_file.file_number} — '
                f'{transaction_file.address}. Prepared from the portal; no two-way sync.'
            ),
            'location': transaction_file.address,
        })
    if getattr(transaction_file, 'pk', None):
        for condition in transaction_file.conditions.all():
            if condition.actual_removal_date:
                continue
            events.append({
                'kind': f'condition_{condition.pk}',
                'kind_label': condition.display_name,
                'source_type': 'file_condition',
                'source_key': f'file_condition:{transaction_file.pk}:{condition.pk}:{condition.effective_deadline.isoformat()}',
                'title': f'{condition.display_name} – {transaction_file.address}',
                'event_date': condition.effective_deadline,
                'start_time': None,
                'description': (
                    f'{condition.display_name} for file {transaction_file.file_number} — '
                    f'{transaction_file.address}. Prepared from the portal; no two-way sync.'
                ),
                'location': transaction_file.address,
            })
    if transaction_file.possession_date:
        value = transaction_file.possession_date
        events.append({
            'kind': 'possession_date',
            'kind_label': 'Possession date',
            'source_type': 'file_date',
            'source_key': f'file_date:{transaction_file.pk}:possession_date:{value.isoformat()}',
            'title': f'Possession – {transaction_file.address}',
            'event_date': value,
            'start_time': None,
            'description': (
                f'Possession date for file {transaction_file.file_number} — '
                f'{transaction_file.address}. Prepared from the portal; no two-way sync.'
            ),
            'location': transaction_file.address,
        })
    events.sort(key=lambda item: (item['event_date'], item['title']))
    return events


def _seller_names(transaction_file) -> str:
    """Seller-role contact snapshots for one file, joined and de-duplicated."""
    names = []
    for link in transaction_file.file_contacts.all():
        if link.role != 'seller':
            continue
        name = link.snapshot_display_name
        if name and name not in names:
            names.append(name)
    return ', '.join(names)


def _listing_number(transaction_file) -> str:
    return (transaction_file.mls_no or '').strip() or transaction_file.file_number


def agent_volume_report(agent, start: date, end: date) -> dict:
    """Active listings, pending and closed sides for one agent and period.

    Sections follow the client's sample report:
    - Active: seller-side listings still open at the period end (a snapshot,
      so an older listing that is still active is included).
    - Pending: a Pending Date inside the period and not closed by the end.
    - Closed: a Sold file with a Close Date inside the period.

    Void and cancelled files are excluded. Volume is the recorded sale price and commission
    is this agent's own saved commission share; missing values stay ``None`` so
    they can show as ``—`` and are excluded from totals.
    """
    from agents.models import AgentCommissionRecord

    files = list(
        files_for_agent(agent)
        .select_related('agent', 'buyer_agent', 'seller_agent')
        .prefetch_related('file_contacts')
        .distinct()
    )
    commissions = {
        record.transaction_id: record.commission_cents
        for record in AgentCommissionRecord.objects.filter(
            agent=agent, transaction__in=files,
        )
    }

    active_rows, pending_rows, closed_rows = [], [], []
    missing_close_count = 0

    for transaction_file in files:
        if transaction_file.status in {'void', 'cancelled'}:
            continue
        commission_cents = commissions.get(transaction_file.pk)
        common = {
            'file_pk': transaction_file.pk,
            'file_number': transaction_file.file_number,
            'listing_no': _listing_number(transaction_file),
            'type_label': transaction_file.get_type_display(),
            'address': transaction_file.address,
        }

        if transaction_file.status == 'sold':
            if transaction_file.close_date is None:
                missing_close_count += 1
            elif start <= transaction_file.close_date <= end:
                closed_rows.append({
                    **common,
                    'date': transaction_file.close_date,
                    'volume_cents': transaction_file.sale_price_cents,
                    'commission_cents': commission_cents,
                })
            continue

        # Pending and Finalized files are still open deals.
        if (
            transaction_file.pending_date
            and start <= transaction_file.pending_date <= end
            and (
                transaction_file.close_date is None
                or transaction_file.close_date > end
            )
        ):
            pending_rows.append({
                **common,
                'date': transaction_file.pending_date,
                'volume_cents': transaction_file.sale_price_cents,
                'commission_cents': commission_cents,
            })
            # A pending listing is no longer "active" in this period.
            continue

        seller_agent = side_agents(transaction_file).get('seller')
        is_seller_side = seller_agent is not None and seller_agent.pk == agent.pk
        if (
            is_seller_side
            and transaction_file.list_date
            and transaction_file.list_date <= end
            and (
                transaction_file.pending_date is None
                or transaction_file.pending_date > end
            )
            and (
                transaction_file.close_date is None
                or transaction_file.close_date > end
            )
        ):
            active_rows.append({
                **common,
                'seller_name': _seller_names(transaction_file) or '—',
                'list_date': transaction_file.list_date,
                'list_price_cents': transaction_file.list_price_cents,
            })

    active_rows.sort(key=lambda row: (row['list_date'], row['listing_no']))
    pending_rows.sort(key=lambda row: (row['date'], row['listing_no']))
    closed_rows.sort(key=lambda row: (row['date'], row['listing_no']))

    def money_total(rows, key):
        return sum(row[key] for row in rows if row[key] is not None)

    def missing(rows, key):
        return sum(1 for row in rows if row[key] is None)

    return {
        'agent': agent,
        'start': start,
        'end': end,
        'active_rows': active_rows,
        'pending_rows': pending_rows,
        'closed_rows': closed_rows,
        'active_count': len(active_rows),
        'pending_volume_cents': money_total(pending_rows, 'volume_cents'),
        'pending_commission_cents': money_total(pending_rows, 'commission_cents'),
        'closed_volume_cents': money_total(closed_rows, 'volume_cents'),
        'closed_commission_cents': money_total(closed_rows, 'commission_cents'),
        'missing_close_count': missing_close_count,
        'missing_commission_count': missing(pending_rows, 'commission_cents') + missing(
            closed_rows, 'commission_cents'
        ),
        'missing_volume_count': missing(pending_rows, 'volume_cents') + missing(
            closed_rows, 'volume_cents'
        ),
    }


def record_workspace_event(transaction_file, actor, kind, detail=''):
    """Append one workspace activity row (never rewrites earlier history)."""
    from transactions.models import WorkspaceEvent

    return WorkspaceEvent.objects.create(
        file=transaction_file, actor=actor, kind=kind, detail=detail[:255],
    )


def apply_task_template(transaction_file, template, actor=None):
    """Copy a template's items into real tasks.

    The item values are copied, not linked: editing the template later never
    changes tasks that were already applied.
    """
    from datetime import timedelta

    from transactions.models import WorkspaceTask

    today = timezone.localdate()
    created = []
    for item in template.items.all():
        created.append(WorkspaceTask.objects.create(
            file=transaction_file,
            name=item.name,
            description=item.description,
            is_required=item.is_required,
            requires_review=item.requires_review,
            due_date=(
                today + timedelta(days=item.due_offset_days)
                if item.due_offset_days is not None else None
            ),
            assigned_role=item.assigned_role,
            document_type=item.document_type,
            source_template_name=template.name,
        ))
    record_workspace_event(
        transaction_file, actor, 'Template applied',
        f'“{template.name}” created {len(created)} task(s)',
    )
    return created


def workspace_task_progress(transaction_file) -> dict:
    tasks = list(transaction_file.workspace_tasks.all())
    completed = sum(1 for task in tasks if task.status == 'completed')
    return {
        'total': len(tasks),
        'completed': completed,
        'in_review': sum(1 for task in tasks if task.status == 'in_review'),
        'label': f'{completed} of {len(tasks)} tasks completed',
    }


def workspace_participants(transaction_file):
    """Existing agents on the file, plus recorded participants."""
    from agents.models import AgentProfile
    from transactions.models import WorkspaceParticipant

    agents = [{
        'name': agent.full_name,
        'email': agent.user.email,
        'role': 'Assigned agent',
        'is_external': False,
        'existing': True,
    } for agent in assigned_agents(transaction_file)]
    recorded = [{
        'name': participant.name,
        'email': participant.email,
        'role': participant.role,
        'is_external': participant.is_external,
        'existing': False,
        'pk': participant.pk,
    } for participant in WorkspaceParticipant.objects.filter(
        file=transaction_file,
    ).select_related('user', 'contact')]
    return agents + recorded
