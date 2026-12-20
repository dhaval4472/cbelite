"""Read-only, append-only file history for authorized office users."""
import re

from core.models import AuditLog


HISTORY_ACTIONS = {
    'File created', 'Agent draft created', 'Agent draft submitted for review',
    'Agent file resubmitted for review', 'Agent-created file approved',
    'Agent file approved and finalized for billing',
    'Agent-created file corrections requested', 'File finalized for billing',
    'File cancelled', 'File voided', 'File reactivated', 'File status changed',
}

_REASON_RE = re.compile(r'Reason:\s*(.+?)\s*$', re.DOTALL)
_PREVIOUS_REASON_RE = re.compile(
    r'Previous (?:void|cancellation) reason:\s*(.*?)(?:\.\s+Existing|\.\s*No |$)',
    re.DOTALL,
)
_TRANSITION_RE = re.compile(r'Previous status:\s*([^→]+?)\s*→\s*([^.]+)')


def _actor_label(actor):
    if actor is None:
        return 'System'
    return (
        actor.get_full_name()
        or actor.username
        or actor.email
        or 'System'
    )


def _parse_transition(summary, fallback_previous='', fallback_new=''):
    match = _TRANSITION_RE.search(summary or '')
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return fallback_previous, fallback_new


def _parse_reason(summary, action):
    summary = summary or ''
    if action == 'File reactivated':
        match = _PREVIOUS_REASON_RE.search(summary)
        if match:
            value = match.group(1).strip().strip('.')
            return '' if value.lower() in {'none', ''} else value
        return ''
    if action in {'File cancelled', 'File voided'}:
        match = _REASON_RE.search(summary)
        if match:
            return match.group(1).strip()
    return ''


def _event(entry, action, summary):
    previous, new = '', ''
    description = ''
    if action == 'File created':
        title = 'File created'
    elif action == 'Agent draft created':
        title = 'Draft created'
    elif action == 'Agent draft submitted for review':
        title = 'Submitted for review'
    elif action == 'Agent file resubmitted for review':
        title = 'Resubmitted for review'
    elif action == 'Agent-created file corrections requested':
        title = 'Corrections requested'
    elif action == 'Agent-created file approved':
        previous = 'Need Review'
        new = 'Approved'
        title = 'Approved'
        description = 'Reviewed and approved'
    elif action == 'Agent file approved and finalized for billing':
        previous, new = _parse_transition(summary, 'Pending', 'Finalized')
        title = f'{previous} → {new}' if previous else 'Finalized'
        description = 'Approved and finalized for billing'
    elif action == 'File finalized for billing':
        previous, new = _parse_transition(summary, 'Pending', 'Finalized')
        title = f'{previous} → {new}'
        description = 'Finalized for billing'
    elif action == 'File cancelled':
        previous, new = _parse_transition(summary, '', 'Cancelled')
        title = f'{previous} → Cancelled' if previous else 'Cancelled'
        description = 'File cancelled'
    elif action == 'File voided':
        previous, new = _parse_transition(summary, '', 'Void')
        title = f'{previous} → Void' if previous else 'Void'
        description = 'File voided'
    elif action == 'File reactivated':
        previous, new = _parse_transition(summary, '', 'Pending')
        if not previous:
            lower = (summary or '').lower()
            if 'void' in lower:
                previous = 'Void'
            elif 'cancellation' in lower or 'cancelled' in lower:
                previous = 'Cancelled'
        new = new or 'Pending'
        title = f'{previous} → Pending' if previous else 'Pending'
        description = 'File reactivated'
    else:  # File status changed
        previous, new = _parse_transition(summary)
        title = f'{previous} → {new}' if previous and new else (summary or 'Status changed')
        description = 'Status changed'
    return {
        'timestamp': entry.created_at,
        'title': title,
        'description': '' if description == title else description,
        'actor': _actor_label(entry.actor),
        'previous_status': previous,
        'new_status': new,
        'reason': _parse_reason(summary, action),
        'action': action,
    }


def file_history_events(transaction_file):
    """Actual recorded office history for one file, oldest first.

    Only existing AuditLog entries and the record's creation timestamp are used.
    No missing events are invented, and nothing here is editable.
    """
    entries = list(
        AuditLog.objects.filter(
            object_type='TransactionFile', object_id=str(transaction_file.pk),
            action__in=HISTORY_ACTIONS,
        ).select_related('actor').order_by('created_at', 'pk')
    )
    events = [_event(entry, entry.action, entry.summary) for entry in entries]
    if not any(entry.action in {'File created', 'Agent draft created'} for entry in entries):
        events.insert(0, {
            'timestamp': transaction_file.created_at,
            'title': 'File created',
            'description': '',
            'actor': _actor_label(transaction_file.created_by),
            'previous_status': '',
            'new_status': '',
            'reason': '',
            'action': 'File created',
        })
    events.sort(key=lambda item: item['timestamp'])
    return events
