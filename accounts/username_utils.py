"""Username helpers shared by models, forms and the legacy-account migration."""
import re

USERNAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9._-]{2,29}$')


def normalize_username(value):
    return (value or '').strip().lower()


def username_error(value):
    value = normalize_username(value)
    if not value:
        return 'Enter a username.'
    if not USERNAME_PATTERN.fullmatch(value):
        return (
            'Use 3–30 lowercase letters, numbers, dots, underscores or hyphens, '
            'starting with a letter or number.'
        )
    return ''


def derive_username(email, pk=None, used=None):
    """Deterministic fallback username for a legacy email-based account.

    Uses the email local part when it is valid; short or invalid local parts
    fall back to ``user<pk>``. A suffix is added when the candidate is already
    taken, so the migration never silently collides.
    """
    used = used if used is not None else set()
    local = (email or '').split('@')[0].strip().lower()
    base = re.sub(r'[^a-z0-9._-]', '', local)[:30]
    if len(base) < 3 or not USERNAME_PATTERN.fullmatch(base):
        base = f'user{pk}' if pk is not None else 'user'
    base = base[:30]
    candidate = base
    suffix = 2
    while candidate in used:
        suffix_text = f'-{suffix}'
        candidate = f'{base[:30 - len(suffix_text)]}{suffix_text}'
        suffix += 1
    used.add(candidate)
    return candidate
