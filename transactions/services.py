from django.db.models import Q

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


def _trust_account_rows(transaction_file) -> list:
    """Running trust rows for one file, in transaction-date order.

    The file's own trust deposit record is the source of truth. A credit exists
    only when the amount is positive and the deposit date is recorded; a
    missing date or amount therefore removes the credit without leaving a
    stale copy behind.

    Debits are intentionally absent at this stage. They can be added here as
    negative entries later and the running balance will continue from the same
    logic.
    """
    credit_cents = transaction_file.trust_balance_cents or 0
    entries = []
    if credit_cents > 0 and transaction_file.date_cheque_deposited:
        entries.append({
            'date': transaction_file.date_cheque_deposited,
            'particulars': 'Trust cheque deposited',
            'debit_cents': None,
            'credit_cents': credit_cents,
        })

    entries.sort(key=lambda entry: (entry['date'], entry['particulars']))
    balance_cents = 0
    for entry in entries:
        balance_cents += (entry['credit_cents'] or 0) - (entry['debit_cents'] or 0)
        entry['balance_cents'] = balance_cents
    return entries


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

    files = TransactionFile.objects.all()
    if search:
        files = files.filter(
            Q(file_number__icontains=search) | Q(address__icontains=search)
        )
    files = files.select_related(
        'agent__user', 'buyer_agent__user', 'seller_agent__user'
    )

    groups = []
    for transaction_file in files.filter(
        trust_balance_cents__gt=0,
        date_cheque_deposited__isnull=False,
    ):
        rows = _trust_account_rows(transaction_file)
        if not rows:
            continue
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

    pending_files = [
        {
            'file': transaction_file,
            'trade_number': transaction_file.file_number,
            'address': transaction_file.address,
            'amount_cents': transaction_file.trust_balance_cents,
        }
        for transaction_file in files.filter(
            trust_balance_cents__gt=0,
            date_cheque_deposited__isnull=True,
        ).order_by('file_number')
    ]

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
