from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect


class RoleRequiredMixin:
    required_role = None

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            login_url = '/agent-login/' if self.required_role == 'agent' else '/admin-login/'
            return redirect_to_login(request.get_full_path(), login_url)
        if user.role != self.required_role:
            return redirect('home')
        return super().dispatch(request, *args, **kwargs)


class AdminRequiredMixin(RoleRequiredMixin):
    required_role = 'admin'


class AgentRequiredMixin(RoleRequiredMixin):
    required_role = 'agent'
