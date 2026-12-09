from django.conf import settings
from django.db import models


class Region(models.Model):
    """Administrator-managed operating region, for example New Home Sales."""

    name = models.CharField(max_length=120, unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Office(models.Model):
    """Administrator-managed office, optionally belonging to a region."""

    name = models.CharField(max_length=150, unique=True)
    region = models.ForeignKey(
        Region, null=True, blank=True, on_delete=models.PROTECT, related_name='offices',
    )
    is_active = models.BooleanField(default=True)
    address = models.CharField(max_length=200, blank=True)
    city = models.CharField(max_length=100, blank=True)
    province = models.CharField(max_length=80, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    country = models.CharField(max_length=80, blank=True, default='Canada')
    phone = models.CharField(max_length=40, blank=True)
    time_zone = models.CharField(max_length=64, blank=True, default='America/Winnipeg')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f'{self.name} ({self.region.name})' if self.region_id else self.name

    @property
    def address_line(self):
        parts = [self.address, self.city, self.province, self.postal_code]
        return ', '.join(part for part in parts if part)


class Permission(models.Model):
    """One named capability checked on the server."""

    codename = models.CharField(max_length=80, unique=True)
    label = models.CharField(max_length=120)
    group = models.CharField(max_length=80)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ['group', 'label', 'codename']

    def __str__(self):
        return f'{self.group}: {self.label}'


class Role(models.Model):
    """Brokerage role (Managing Broker, Coordinator, ...), separate from login role.

    The existing admin/agent login role on the user account is unchanged.
    """

    name = models.CharField(max_length=80, unique=True)
    is_active = models.BooleanField(default=True)
    is_system = models.BooleanField(default=False)
    permissions = models.ManyToManyField(Permission, blank=True, related_name='roles')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class EsignProfile(models.Model):
    """E-signature permission profile, independent of the brokerage role."""

    name = models.CharField(max_length=80, unique=True)
    is_active = models.BooleanField(default=True)
    permissions = models.ManyToManyField(Permission, blank=True, related_name='esign_profiles')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class MemberProfile(models.Model):
    """Access scope and permission assignments for an existing user account.

    One row per user. It never creates a second agent account and never
    changes the existing admin/agent login role.
    """

    ACCESS_CHOICES = [
        ('company', 'Company'),
        ('region', 'Region'),
        ('office', 'Office'),
        ('contributor', 'Contributor'),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='member_profile',
    )
    brokerage_role = models.ForeignKey(
        Role, null=True, blank=True, on_delete=models.PROTECT, related_name='members',
    )
    access_level = models.CharField(
        max_length=20, choices=ACCESS_CHOICES, default='contributor',
    )
    regions = models.ManyToManyField(Region, blank=True, related_name='members')
    offices = models.ManyToManyField(Office, blank=True, related_name='members')
    esign_profile = models.ForeignKey(
        EsignProfile, null=True, blank=True, on_delete=models.PROTECT,
        related_name='members',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['user__email']

    def __str__(self):
        return f'{self.user.email} · {self.get_access_level_display()}'

    @property
    def permission_codenames(self):
        names = set()
        if self.brokerage_role_id:
            names.update(self.brokerage_role.permissions.values_list('codename', flat=True))
        if self.esign_profile_id:
            names.update(self.esign_profile.permissions.values_list('codename', flat=True))
        return names
