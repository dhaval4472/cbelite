"""Seed permission names, default roles and e-signature profiles.

Names are our own. Administrators can edit or disable the roles and profiles
afterwards; the reverse is a no-op so member assignments are never destroyed.
"""
from django.db import migrations

PERMISSIONS = [
    ('workspace.view', 'View workspaces', 'Transaction files / workspaces'),
    ('workspace.create', 'Create files / workspaces', 'Transaction files / workspaces'),
    ('workspace.edit', 'Edit workspaces', 'Transaction files / workspaces'),
    ('file.view', 'View file details', 'File details'),
    ('file.edit', 'Edit file details', 'File details'),
    ('document.view', 'View documents', 'Documents'),
    ('document.upload', 'Upload documents', 'Documents'),
    ('document.download', 'Download documents', 'Documents'),
    ('task.view', 'View tasks', 'Tasks'),
    ('task.manage', 'Manage tasks', 'Tasks'),
    ('people.view', 'View participants', 'People / participants'),
    ('people.manage', 'Manage participants', 'People / participants'),
    ('signing.view', 'View signing requests', 'Signing requests'),
    ('signing.create', 'Create signing requests', 'Signing requests'),
    ('signing.send', 'Send signing requests', 'Signing requests'),
    ('signing.review', 'Review completed signing requests', 'Signing requests'),
    ('member.manage', 'Manage company members', 'Member management'),
    ('company.manage', 'Manage company settings', 'Company settings'),
]

ROLES = {
    'Administrator': [code for code, _, _ in PERMISSIONS],
    'Managing Broker': [
        code for code, _, _ in PERMISSIONS if code != 'company.manage'
    ],
    'Agent': [
        'workspace.view', 'file.view', 'document.view', 'task.view',
        'people.view', 'signing.view',
    ],
    'Transaction Coordinator': [
        'workspace.view', 'file.view', 'document.view', 'document.upload',
        'task.view', 'task.manage', 'people.view', 'people.manage',
        'signing.view', 'signing.create', 'signing.send',
    ],
}

ESIGN_PROFILES = {
    'E-Sign Admin': [
        'signing.view', 'signing.create', 'signing.send', 'signing.review',
    ],
    'E-Sign Sender': ['signing.view', 'signing.create', 'signing.send'],
    'E-Sign Viewer': ['signing.view'],
    'Manage Company Members': ['member.manage'],
}


def seed(apps, schema_editor):
    Permission = apps.get_model('company', 'Permission')
    Role = apps.get_model('company', 'Role')
    EsignProfile = apps.get_model('company', 'EsignProfile')

    for codename, label, group in PERMISSIONS:
        Permission.objects.update_or_create(
            codename=codename,
            defaults={'label': label, 'group': group},
        )
    for name, codenames in ROLES.items():
        role, _ = Role.objects.update_or_create(name=name, defaults={'is_system': True})
        role.permissions.set(Permission.objects.filter(codename__in=codenames))
    for name, codenames in ESIGN_PROFILES.items():
        profile, _ = EsignProfile.objects.update_or_create(name=name)
        profile.permissions.set(Permission.objects.filter(codename__in=codenames))


class Migration(migrations.Migration):

    dependencies = [
        ('company', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
