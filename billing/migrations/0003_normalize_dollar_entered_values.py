from decimal import Decimal, ROUND_HALF_UP

from django.db import migrations

CENT = Decimal('0.01')


def normalize_dollar_entered_values(apps, schema_editor):
    """Round saved dollar-mode entries to cents.

    The billing form previously used a 0.001-step number input, so scrolling
    over the focused field could nudge a whole-dollar entry to 4999.999.
    Percentage entries keep their 3-decimal precision.
    """
    BillingSide = apps.get_model('billing', 'BillingSide')
    for side in BillingSide.objects.filter(
        commission_mode='$', entered_value__isnull=False
    ).iterator():
        normalized = side.entered_value.quantize(CENT, rounding=ROUND_HALF_UP)
        if normalized != side.entered_value:
            BillingSide.objects.filter(pk=side.pk).update(entered_value=normalized)


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0002_billingside_agent_and_more'),
    ]

    operations = [
        migrations.RunPython(
            normalize_dollar_entered_values,
            migrations.RunPython.noop,
        ),
    ]
