from django.contrib import admin

from agents.models import AgentProfile, CapContribution, CommissionPlanHistory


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
