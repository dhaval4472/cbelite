from django.conf import settings


def portal(request):
    user = getattr(request, 'user', None)
    role = getattr(user, 'role', '') if user and user.is_authenticated else ''
    profile = getattr(user, 'agent_profile', None) if role == 'agent' else None
    return {
        'portal_role': role,
        'is_admin_user': role == 'admin',
        'is_agent_user': role == 'agent',
        'agent_profile_visible': bool(profile and profile.profile_visible_to_agent),
        'show_workspace_tabs': settings.PORTAL_SHOW_WORKSPACE_TABS,
        'show_company_settings': settings.PORTAL_SHOW_COMPANY_SETTINGS,
        'show_task_templates': settings.PORTAL_SHOW_TASK_TEMPLATES,
        'show_esignatures': settings.PORTAL_SHOW_ESIGNATURES,
    }
