from django.contrib import admin

from agents.models import (
    AgentProfile, CapContribution, CapDealOverride, CapLedgerEntry,
    CapObligation, CapObligationSettlement, CapPlanPeriod, CapPayoutReceipt,
    CommissionPlanHistory,
)


@admin.register(AgentProfile)
class AgentProfileAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'mls_id', 'status', 'plan', 'user')
    list_filter = ('status', 'plan')
    search_fields = ('first_name', 'last_name', 'mls_id', 'user__email')
    readonly_fields = ('cap_accumulated_cents', 'created_at', 'updated_at')


@admin.register(CommissionPlanHistory)
class CommissionPlanHistoryAdmin(admin.ModelAdmin):
    list_display = ('agent', 'effective_from', 'plan')
    list_filter = ('plan',)
    readonly_fields = ('created_at',)


@admin.register(CapContribution)
class CapContributionAdmin(admin.ModelAdmin):
    list_display = ('agent', 'amount_cents', 'idempotency_key', 'created_at')
    readonly_fields = ('created_at',)


@admin.register(CapPlanPeriod)
class CapPlanPeriodAdmin(admin.ModelAdmin):
    list_display = ('agent', 'plan', 'effective_from', 'effective_to', 'requested_on')
    list_filter = ('plan',)
    readonly_fields = [field.name for field in CapPlanPeriod._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CapDealOverride)
class CapDealOverrideAdmin(admin.ModelAdmin):
    list_display = ('file', 'agent', 'qualifying_date', 'qualifying_date_source', 'updated_at')
    readonly_fields = ('updated_at',)


@admin.register(CapLedgerEntry)
class CapLedgerEntryAdmin(admin.ModelAdmin):
    list_display = (
        'agent', 'deal', 'cap_period_start', 'entry_type', 'amount_cents',
        'gst_cents', 'settlement_type', 'posted_at',
    )
    list_filter = ('entry_type', 'settlement_type', 'cap_period_start')
    readonly_fields = [field.name for field in CapLedgerEntry._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CapObligation)
class CapObligationAdmin(admin.ModelAdmin):
    list_display = (
        'agent', 'origin_file', 'direction', 'principal_cents', 'gst_cents',
        'total_cents', 'origin_date', 'due_date', 'overdue_flagged_on',
    )
    list_filter = ('direction',)
    readonly_fields = [field.name for field in CapObligation._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CapObligationSettlement)
class CapObligationSettlementAdmin(admin.ModelAdmin):
    list_display = ('obligation', 'amount_cents', 'settled_on', 'method', 'payout')
    readonly_fields = [field.name for field in CapObligationSettlement._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CapPayoutReceipt)
class CapPayoutReceiptAdmin(admin.ModelAdmin):
    list_display = (
        'file', 'agent', 'payout', 'net_payout_cents', 'invoice_total_cents',
        'credit_total_cents', 'created_at',
    )
    readonly_fields = [field.name for field in CapPayoutReceipt._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
