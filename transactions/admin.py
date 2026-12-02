from django.contrib import admin

from transactions.models import TransactionFile


@admin.register(TransactionFile)
class TransactionFileAdmin(admin.ModelAdmin):
    list_display = ('file_number', 'address', 'agent', 'status', 'type', 'representation')
    list_filter = ('status', 'type', 'representation')
    search_fields = ('file_number', 'address', 'mls_no')
    readonly_fields = ('file_number', 'created_at', 'updated_at')
