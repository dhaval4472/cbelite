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
