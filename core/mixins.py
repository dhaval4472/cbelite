from django.contrib import messages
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


class BrokerRequiredMixin(AdminRequiredMixin):
    """Office pages restricted to the Broker designation."""

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            return redirect_to_login(request.get_full_path(), '/admin-login/')
        if user.role != 'admin':
            return redirect('home')
        from company.permissions import can_manage_administrators
        if not can_manage_administrators(user):
            messages.error(request, 'Broker access is required to manage administrator accounts.')
            return redirect('overview')
        return super().dispatch(request, *args, **kwargs)
