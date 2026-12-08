from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend


class CaseInsensitiveEmailBackend(ModelBackend):
    """Authenticate by email, case-insensitively, using Django hashing."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        UserModel = get_user_model()
        email = (username or kwargs.get('email') or '').strip().lower()
        if not email or password is None:
            return None
        try:
            user = UserModel.objects.get(email__iexact=email)
        except UserModel.DoesNotExist:
            return None
        if not user.check_password(password) or not self.user_can_authenticate(user):
            return None
        if user.role == 'agent':
            profile = getattr(user, 'agent_profile', None)
            if profile is None or not profile.can_access_account:
                return None
        return user
