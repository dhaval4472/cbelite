from calendar import monthrange
from datetime import date, timedelta

from django.db.models import Q
from django.utils import timezone

from core.models import FileNumberSequence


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


def side_agents(transaction_file) -> dict:
    """The CB Elite agent earning each represented side.

    Older rows only have ``agent``; the per-side fields are populated on save
    and backfilled by migration, but the fallback keeps legacy data readable.
    """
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


def file_accessible_by(transaction_file, user) -> bool:
    """Object-level access: admins see everything, agents only their files."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    role = getattr(user, 'role', None)
    if role == 'admin':
        return True
    if role != 'agent':
        return False
    return (
        transaction_file.agent.user_id == user.pk
        or (
            transaction_file.buyer_agent is not None
            and transaction_file.buyer_agent.user_id == user.pk
        )
        or (
            transaction_file.seller_agent is not None
            and transaction_file.seller_agent.user_id == user.pk
        )
    )


def assigned_agents(transaction_file) -> list:
    """Ordered unique agents represented on the file (buyer side first)."""
    ordered = []
    for agent in side_agents(transaction_file).values():
        if agent is not None and agent not in ordered:
            ordered.append(agent)
    return ordered


def files_for_agent(agent):
    from transactions.models import TransactionFile

    return TransactionFile.objects.filter(
        Q(agent=agent) | Q(buyer_agent=agent) | Q(seller_agent=agent)
    ).distinct()


def files_for_user(user):
    from transactions.models import TransactionFile

    return TransactionFile.objects.filter(
        Q(agent__user=user) | Q(buyer_agent__user=user) | Q(seller_agent__user=user)
    ).distinct()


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


def trust_transactions(transaction_file, as_of=None) -> list:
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
        if not deposit.is_posted:
            continue
        if as_of is not None and deposit.date_deposited > as_of:
            continue
        amount = deposit.amount_cents
        entries.append({
            'date': deposit.date_deposited,
            'particulars': _trust_particulars(deposit, 'Trust deposit'),
            'debit_cents': abs(amount) if amount < 0 else None,
            'credit_cents': amount if amount > 0 else None,
            'entry': deposit,
            'type_label': deposit.entry_type,
            'description': deposit.notes,
        })

    for payment in transaction_file.trust_balance_payments.all():
        if not payment.is_posted:
            continue
        if as_of is not None and payment.date_deposited > as_of:
            continue
        amount = payment.amount_cents
        entries.append({
            'date': payment.date_deposited,
            'particulars': _trust_particulars(
                payment, 'Balance payment received', payment.received_from,
            ),
            'debit_cents': abs(amount) if amount < 0 else None,
            'credit_cents': amount if amount > 0 else None,
            'entry': payment,
            'type_label': payment.entry_type,
            'description': payment.notes,
        })

    for payout in transaction_file.trust_payouts.all():
        if not payout.is_posted:
            continue
        if as_of is not None and payout.date_paid > as_of:
            continue
        particulars = 'Payout to ' + (payout.paid_to or 'payee')
        if payout.reference:
            particulars += f' ({payout.reference})'
        entries.append({
            'date': payout.date_paid,
            'particulars': particulars,
            'debit_cents': abs(payout.amount_cents),
            'credit_cents': None,
            'entry': payout,
            'type_label': payout.entry_type,
            'description': payout.notes,
        })

    if not deposits:
        legacy = _legacy_trust_entry(transaction_file, as_of)
        if legacy is not None:
            entries.append(legacy)

    entries.sort(key=lambda entry: (entry['date'], entry['particulars']))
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
            'date_paid': None,
            'description': (deposit.notes or '').strip(),
            'reference': deposit.reference,
            'amount_cents': deposit.amount_cents,
            'signed_cents': deposit.amount_cents,
            'posted': deposit.is_posted,
            'sort_date': deposit.date_deposited or deposit.date_received,
        })
    for payment in transaction_file.trust_balance_payments.all():
        rows.append({
            'kind': 'balance',
            'entry': payment,
            'type_label': payment.entry_type,
            'date_received': payment.date_received,
            'date_deposited': payment.date_deposited,
            'date_paid': None,
            'description': (payment.notes or '').strip(),
            'reference': payment.reference,
            'amount_cents': payment.amount_cents,
            'signed_cents': payment.amount_cents,
            'posted': payment.is_posted,
            'sort_date': payment.date_deposited or payment.date_received,
        })
    for payout in transaction_file.trust_payouts.all():
        rows.append({
            'kind': 'payout',
            'entry': payout,
            'type_label': payout.entry_type,
            'date_received': None,
            'date_deposited': None,
            'date_paid': payout.date_paid,
            'description': (payout.notes or '').strip(),
            'reference': payout.reference,
            'amount_cents': payout.amount_cents,
            'signed_cents': -abs(payout.amount_cents) if payout.amount_cents else None,
            'posted': payout.is_posted,
            'sort_date': payout.date_paid,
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
    """The recorded trust balance: confirmed credits minus recorded debits."""
    rows = trust_transactions(transaction_file)
    return rows[-1]['balance_cents'] if rows else 0


def pending_trust_amount_cents(transaction_file) -> int:
    """Entries recorded without a deposit date, so not counted yet."""
    total = 0
    deposits = list(transaction_file.trust_deposits.all())
    for deposit in deposits:
        if not deposit.is_posted and deposit.amount_cents:
            total += deposit.amount_cents
    for payment in transaction_file.trust_balance_payments.all():
        if not payment.is_posted and payment.amount_cents:
            total += payment.amount_cents
    if not deposits:
        legacy_cents = transaction_file.trust_balance_cents or 0
        if legacy_cents > 0 and not transaction_file.date_cheque_deposited:
            total += legacy_cents
    return total


def sync_opening_trust_deposit(transaction_file, actor=None):
    """Keep the opening trust deposit in step with the file's trust record.

    The amount and the received/deposited dates entered when the file was
    created are the opening trust credit. This keeps one dedicated deposit row
    in step with them so the Trust tab lists that deposited value and any
    further trust received can be added on top of it.

    A row that is already posted history is never rewritten: posted entries
    are locked, and a correction needs the workflow that is still to be agreed
    with the broker and accountant.
    """
    from transactions.models import TrustDeposit

    amount_cents = transaction_file.trust_balance_cents
    opening = transaction_file.trust_deposits.filter(is_opening=True).first()
    if opening is not None:
        if opening.is_posted:
            return opening
        opening.amount_cents = amount_cents
        opening.date_received = transaction_file.date_cheque_received
        opening.date_deposited = transaction_file.date_cheque_deposited
        opening.deposited = bool(
            amount_cents and transaction_file.date_cheque_deposited
        )
        opening.save(update_fields=[
            'amount_cents', 'date_received', 'date_deposited', 'deposited', 'updated_at',
        ])
        return opening

    if not amount_cents or amount_cents <= 0:
        return None
    return TrustDeposit.objects.create(
        file=transaction_file,
        amount_cents=amount_cents,
        date_received=transaction_file.date_cheque_received,
        date_deposited=transaction_file.date_cheque_deposited,
        deposited=bool(transaction_file.date_cheque_deposited),
        is_opening=True,
    )


def trust_opening_breakdown(transaction_file) -> dict:
    """Split the recorded trust into the opening deposit and later entries.

    ``opening`` is the cheque entered when the file was created. Everything
    else that is counted is trust received or adjusted afterwards, so the two
    add up to the same Current Trust figure shown on the tab. Adjustments are
    negative and reduce the later-entries total.
    """
    deposits = list(transaction_file.trust_deposits.all())
    opening = next((item for item in deposits if item.is_opening), None)
    if opening is None:
        opening = next((item for item in deposits if item.legacy_imported), None)
    if opening is None:
        counted = [item for item in deposits if item.is_posted]
        if counted:
            opening = min(counted, key=lambda item: (item.date_deposited, item.pk))

    opening_cents = 0
    additional_cents = 0
    additional_count = 0
    for deposit in deposits:
        if not deposit.is_posted:
            continue
        if opening is not None and deposit.pk == opening.pk:
            opening_cents += deposit.amount_cents
        else:
            additional_cents += deposit.amount_cents
            additional_count += 1

    # A file whose opening deposit is still only on the file record has no
    # deposit row yet; show the recorded value so the card never understates it.
    if opening is None and not deposits:
        recorded = transaction_file.trust_balance_cents or 0
        if recorded > 0 and transaction_file.date_cheque_deposited:
            opening_cents = recorded

    payments_cents = sum(
        payment.amount_cents for payment in transaction_file.trust_balance_payments.all()
        if payment.is_posted
    )
    return {
        'opening': opening,
        'opening_cents': opening_cents,
        'additional_cents': additional_cents,
        'additional_count': additional_count,
        'balance_payments_cents': payments_cents,
    }


def balance_type(balance_cents) -> str:
    """CR for a positive trust balance, DR for an overdrawn one, dash for zero."""
    if balance_cents > 0:
        return 'CR'
    if balance_cents < 0:
        return 'DR'
    return '—'


def trust_account_report(search='') -> dict:
    """Trust report grouped by file, newest activity first.

    Only files with at least one eligible trust credit appear in the balance
    groups, so a file with no deposit never produces an empty group. Files that
    have a trust amount but no deposit date are returned separately as
    ``pending_files``: they stay out of the credits and totals, but the report
    can point the administrator at the missing date instead of hiding them.
    Repeated saves cannot duplicate a credit because the report reads the trust
    fields instead of copying them, and edits to the amount or deposit date are
    reflected immediately.
    """
    from transactions.models import TransactionFile

    files = TransactionFile.objects.filter(
        Q(trust_balance_cents__gt=0)
        | Q(trust_deposits__isnull=False)
        | Q(trust_balance_payments__isnull=False)
        | Q(trust_payouts__isnull=False)
    )
    if search:
        files = files.filter(
            Q(file_number__icontains=search) | Q(address__icontains=search)
        )
    files = files.select_related(
        'agent__user', 'buyer_agent__user', 'seller_agent__user'
    ).prefetch_related(
        'trust_deposits', 'trust_balance_payments', 'trust_payouts',
    ).distinct().order_by('file_number')

    groups = []
    pending_files = []
    for transaction_file in files:
        rows = trust_transactions(transaction_file)
        if rows:
            groups.append({
                'file': transaction_file,
                'trade_number': transaction_file.file_number,
                'address': transaction_file.address,
                'city': transaction_file.city,
                'postal_code': transaction_file.postal_code,
                'rows': rows,
                'balance_cents': rows[-1]['balance_cents'],
                'last_date': rows[-1]['date'],
            })
        pending_cents = pending_trust_amount_cents(transaction_file)
        if pending_cents > 0:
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
    ).select_related(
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
            'balance_cents': balance_cents,
            'balance_type': balance_type(balance_cents),
            'has_transaction': bool(rows),
        })

    needle = (search or '').strip().casefold()
    visible_rows = all_rows
    if needle:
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

    Void files are excluded. Volume is the recorded sale price and commission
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
        if transaction_file.status == 'void':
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
