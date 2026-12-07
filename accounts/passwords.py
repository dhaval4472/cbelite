"""One password rule for every brokerage account form.

The pilot rule the brokerage asked for: 4–12 letters or numbers, nothing else.
Keeping it here means the admin "Add agent", admin "Set new password" and the
agent's own change all enforce the same characters and show the same message.
This pilot rule still needs a security review before public production use.
"""
import re

from django.conf import settings


def password_rule_text() -> str:
    """Short user-facing description, e.g. ``4–12 letters or numbers``."""
    return (
        f'{settings.AGENT_PASSWORD_MIN_LENGTH}–'
        f'{settings.AGENT_PASSWORD_MAX_LENGTH} letters or numbers'
    )


def password_rule_error(value) -> str:
    """Return a user-facing error for a password that breaks the rule, else ''."""
    if value is None:
        return ''
    pattern = (
        rf'^[A-Za-z0-9]{{{settings.AGENT_PASSWORD_MIN_LENGTH},'
        rf'{settings.AGENT_PASSWORD_MAX_LENGTH}}}$'
    )
    if re.fullmatch(pattern, value):
        return ''
    return f'Use {password_rule_text()} (no spaces or symbols).'
