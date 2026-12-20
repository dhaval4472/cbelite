"""Server-side permission and access-scope checks.

The existing admin/agent rules still come first: an agent only ever reaches
their own assigned files, whatever scope a member profile says. Region,
office and company scopes can narrow that set but never widen it.
"""
from company.models import MemberProfile


def is_office_user(user) -> bool:
    """An authenticated, active office account (existing role='admin')."""
    return bool(
        user is not None
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and getattr(user, 'role', None) == 'admin'
    )


def is_broker(user) -> bool:
    """The head of the brokerage: an active office account designated Broker."""
    return is_office_user(user) and getattr(user, 'designation', '') == 'broker'


def can_manage_administrators(user) -> bool:
    """Only a Broker may create, edit, disable or re-designate administrators."""
    return is_broker(user)


def can_manage_deal_types(user) -> bool:
    """Brokers and Administrators manage Deal Types; agents never can."""
    return is_office_user(user)


def can_reactivate_file(user) -> bool:
    """Brokers and Administrators may reactivate eligible Void/Cancelled files."""
    return is_office_user(user)


def has_permission(user, codename: str) -> bool:
    """True when the user may perform ``codename``.

    Administrators keep their existing full access. Everyone else needs the
    permission on their brokerage role. No permission is granted by default.
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'role', None) == 'admin':
        return True
    profile = getattr(user, 'member_profile', None)
    if profile is None:
        return False
    if profile.brokerage_role_id and profile.brokerage_role.permissions.filter(
        codename=codename,
    ).exists():
        return True
    return False


def _scope_allows(profile, transaction_file) -> bool:
    if profile is None:
        return True
    if profile.access_level == 'region':
        return (
            transaction_file.office_id is not None
            and transaction_file.office.region_id is not None
            and profile.regions.filter(pk=transaction_file.office.region_id).exists()
        )
    if profile.access_level == 'office':
        return (
            transaction_file.office_id is not None
            and profile.offices.filter(pk=transaction_file.office_id).exists()
        )
    # Company and Contributor keep the base file set. Company does not widen an
    # agent beyond their assignments; Contributor is the explicit assignment.
    return True


def workspace_files_for(user):
    """Files a user may open in the workspace, applying the member scope."""
    from transactions.models import TransactionFile
    from transactions.services import files_for_user

    if user.role == 'admin':
        return TransactionFile.objects.all()
    files = (
        files_for_user(user)
        | TransactionFile.objects.filter(workspace_users=user)
    ).distinct()
    profile = getattr(user, 'member_profile', None)
    if profile is not None:
        if profile.access_level == 'region':
            files = files.filter(office__region__in=profile.regions.all())
        elif profile.access_level == 'office':
            files = files.filter(office__in=profile.offices.all())
    return files


def can_access_workspace(user, transaction_file, codename=None) -> bool:
    """Object-level workspace check, including the optional permission."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return False
    from transactions.services import file_accessible_by

    is_admin = getattr(user, 'role', None) == 'admin'
    assigned = file_accessible_by(transaction_file, user) or (
        transaction_file.workspace_users.filter(pk=user.pk).exists()
    )
    if not is_admin and not assigned:
        return False
    if not is_admin and not _scope_allows(getattr(user, 'member_profile', None), transaction_file):
        return False
    if codename and not has_permission(user, codename):
        return False
    return True


def member_profile_for(user):
    """Existing profile or an unsaved restrictive default (never auto-saved)."""
    return getattr(user, 'member_profile', None) or MemberProfile(
        user=user, access_level='contributor',
    )
