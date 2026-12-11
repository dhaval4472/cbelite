"""Temporary feature gates for held-back portal sections."""
import re

from django.conf import settings
from django.shortcuts import redirect

HIDDEN_WORKSPACE_TABS = {
    'tasks', 'documents', 'people', 'signing', 'history',
}
_FILE_DETAIL_PATH = re.compile(r'^/(?:my-)?files/\d+/$')


def _matches_prefix(path, prefix):
    return path == prefix.rstrip('/') or path.startswith(prefix)


def _home_redirect(request):
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        return redirect('overview' if user.role == 'admin' else 'agent_home')
    return redirect('admin_login')


class HideUnfinishedSectionsMiddleware:
    """Hide held-back sections and block their direct URLs.

    The sections are fully built; this only controls the pilot rollout. Each
    flag is independent so a section can be re-enabled later without touching
    this middleware.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path

        hidden_prefixes = []
        if not settings.PORTAL_SHOW_ESIGNATURES:
            hidden_prefixes.extend(('/e-signatures/', '/sign/'))
        if not settings.PORTAL_SHOW_COMPANY_SETTINGS:
            hidden_prefixes.append('/company/')
        if not settings.PORTAL_SHOW_TASK_TEMPLATES:
            hidden_prefixes.append('/task-templates/')
        if any(_matches_prefix(path, prefix) for prefix in hidden_prefixes):
            return _home_redirect(request)

        tab = request.GET.get('tab')
        if tab in HIDDEN_WORKSPACE_TABS and _FILE_DETAIL_PATH.match(path):
            hide_tab = (
                not settings.PORTAL_SHOW_WORKSPACE_TABS
                or (tab == 'signing' and not settings.PORTAL_SHOW_ESIGNATURES)
            )
            if hide_tab:
                return redirect(f'{path}?tab=details')

        return self.get_response(request)
