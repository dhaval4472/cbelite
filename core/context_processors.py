def portal(request):
    user = getattr(request, 'user', None)
    role = getattr(user, 'role', '') if user and user.is_authenticated else ''
    profile = getattr(user, 'agent_profile', None) if role == 'agent' else None
    return {
        'portal_role': role,
        'is_admin_user': role == 'admin',
        'is_agent_user': role == 'agent',
        'agent_profile_visible': bool(profile and profile.profile_visible_to_agent),
    }
