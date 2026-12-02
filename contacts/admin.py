from django.contrib import admin

from contacts.models import Contact, FileContact


@admin.register(Contact)
class ContactAdmin(admin.ModelAdmin):
    list_display = ('display_name', 'company', 'email', 'city')
    search_fields = ('first_name', 'last_name', 'company', 'email')


@admin.register(FileContact)
class FileContactAdmin(admin.ModelAdmin):
    list_display = ('file', 'role', 'snapshot_display_name')
    list_filter = ('role',)
    search_fields = ('snapshot_first_name', 'snapshot_last_name', 'snapshot_company', 'snapshot_email')
