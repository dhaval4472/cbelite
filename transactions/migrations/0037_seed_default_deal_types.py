from django.db import migrations


DEFAULT_DEAL_TYPES = [
    ('resale', 'Resale', False),
    ('new_home', 'New Construction', False),
    ('shay_homes', 'Shay Homes', True),
]


def seed_default_deal_types(apps, schema_editor):
    DealType = apps.get_model('transactions', 'DealType')
    for key, name, office_only in DEFAULT_DEAL_TYPES:
        DealType.objects.get_or_create(
            key=key,
            defaults={'name': name, 'is_active': True, 'office_only': office_only},
        )


class Migration(migrations.Migration):
    dependencies = [
        ('transactions', '0036_dynamic_deal_types'),
    ]

    operations = [
        migrations.RunPython(seed_default_deal_types, migrations.RunPython.noop),
    ]
