from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q


class CaseInsensitiveEmailBackend(ModelBackend):
    """Authenticate agents by username and keep email as an interim option.

    Administrators continue to sign in with their email. Agent email is optional
    after migration, so the same backend also accepts a legacy email address
    until the administrator confirms the generated username.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        UserModel = get_user_model()
        identifier = (
            username or kwargs.get('identifier') or kwargs.get('email') or ''
        ).strip()
        if not identifier or password is None:
            return None

        queryset = UserModel.objects.all()
        if '@' in identifier:
            user = queryset.filter(email__iexact=identifier).first()
        else:
            user = queryset.filter(
                Q(username__iexact=identifier) | Q(email__iexact=identifier),
            ).first()

        if user is None or not user.check_password(password):
            return None
        if not self.user_can_authenticate(user):
            return None
        if user.role == 'agent':
            profile = getattr(user, 'agent_profile', None)
            if profile is None or not profile.can_access_account:
                return None
        return user
