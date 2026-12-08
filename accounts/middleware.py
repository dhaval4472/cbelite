from django.contrib import messages
from django.contrib.auth import logout
from django.shortcuts import redirect


class AgentAccountAccessMiddleware:
    """Revoke an agent session as soon as an administrator blocks access."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and user.role == 'agent':
            profile = getattr(user, 'agent_profile', None)
            if profile is None or not profile.can_access_account:
                logout(request)
                if request.path != '/agent-login/':
                    messages.error(
                        request,
                        'Your agent account is not available. Please contact your administrator.',
                    )
                    return redirect('agent_login')
        return self.get_response(request)
