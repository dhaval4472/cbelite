"""One password rule for every brokerage account form.

The pilot rule the brokerage asked for: 4–12 letters, numbers or symbols, with
no spaces. Keeping it here means the admin "Add agent", admin "Set new password",
the agent's own change and password setup from an email link all enforce the
same characters and show the same message. Existing passwords remain valid
because hashing/verification does not depend on this rule.
"""
import re

from django.conf import settings


def password_rule_text() -> str:
    """Short user-facing description, e.g. ``4–12 letters, numbers or symbols``."""
    return (
        f'{settings.AGENT_PASSWORD_MIN_LENGTH}–'
        f'{settings.AGENT_PASSWORD_MAX_LENGTH} letters, numbers or symbols'
    )


def password_rule_error(value) -> str:
    """Return a user-facing error for a password that breaks the rule, else ''."""
    if value is None:
        return ''
    # ASCII printable characters excluding space (letters, digits and symbols).
    pattern = (
        rf'^[\x21-\x7E]{{{settings.AGENT_PASSWORD_MIN_LENGTH},'
        rf'{settings.AGENT_PASSWORD_MAX_LENGTH}}}$'
    )
    if re.fullmatch(pattern, value):
        return ''
    return f'Use {password_rule_text()} (no spaces).'
