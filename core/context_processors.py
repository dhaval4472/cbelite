def portal(request):
    user = getattr(request, 'user', None)
    role = getattr(user, 'role', '') if user and user.is_authenticated else ''
    return {
        'portal_role': role,
        'is_admin_user': role == 'admin',
        'is_agent_user': role == 'agent',
    }
