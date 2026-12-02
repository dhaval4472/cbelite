from django.contrib import admin

from billing.models import BillingSide


@admin.register(BillingSide)
class BillingSideAdmin(admin.ModelAdmin):
    list_display = ('file', 'side', 'commission_mode', 'entered_value', 'calculation_state')
    list_filter = ('side', 'commission_mode', 'calculation_state')
    readonly_fields = ('commission_amount_cents', 'gst_cents', 'total_cents', 'updated_at')
