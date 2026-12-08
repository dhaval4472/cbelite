import secrets
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .storage import private_document_storage


def original_upload_path(instance, filename):
    return f'esignatures/originals/{instance.pk}/{filename}'


def completed_upload_path(instance, filename):
    return f'esignatures/completed/{instance.pk}/{filename}'


def certificate_upload_path(instance, filename):
    return f'esignatures/certificates/{instance.pk}/{filename}'


def signing_token():
    return secrets.token_urlsafe(48)


class SigningRequest(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SENT = 'sent', 'Sent'
        PARTIALLY_SIGNED = 'partially_signed', 'Partially Signed'
        COMPLETED = 'completed', 'Completed'
        DECLINED = 'declined', 'Declined'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=200)
    original_pdf = models.FileField(storage=private_document_storage, upload_to=original_upload_path)
    completed_pdf = models.FileField(
        storage=private_document_storage, upload_to=completed_upload_path, blank=True
    )
    certificate_pdf = models.FileField(
        storage=private_document_storage, upload_to=certificate_upload_path, blank=True
    )
    transaction_file = models.ForeignKey(
        'transactions.TransactionFile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='signing_requests',
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name='created_signing_requests',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    page_count = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class Signer(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        SIGNED = 'signed', 'Signed'
        DECLINED = 'declined', 'Declined'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request = models.ForeignKey(SigningRequest, on_delete=models.CASCADE, related_name='signers')
    name = models.CharField(max_length=120)
    email = models.EmailField()
    role = models.CharField(max_length=80)
    access_token = models.CharField(max_length=80, unique=True, default=signing_token, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    viewed_at = models.DateTimeField(null=True, blank=True)
    signed_at = models.DateTimeField(null=True, blank=True)
    declined_at = models.DateTimeField(null=True, blank=True)
    signature_data = models.TextField(blank=True)
    initials_data = models.TextField(blank=True)
    consent_accepted_at = models.DateTimeField(null=True, blank=True)
    consent_version = models.CharField(max_length=40, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f'{self.name} ({self.role})'

    @property
    def signing_url_path(self):
        from django.urls import reverse
        return reverse('esignature_sign', kwargs={'token': self.access_token})


class SignatureField(models.Model):
    class Kind(models.TextChoices):
        SIGNATURE = 'signature', 'Signature'
        INITIALS = 'initials', 'Initials'
        FULL_NAME = 'full_name', 'Full name'
        DATE_SIGNED = 'date_signed', 'Date signed'
        TEXT = 'text', 'Text field'
        CHECKBOX = 'checkbox', 'Checkbox'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    signer = models.ForeignKey(Signer, on_delete=models.CASCADE, related_name='fields')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    page = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    x = models.FloatField(validators=[MinValueValidator(0), MaxValueValidator(1)])
    y = models.FloatField(validators=[MinValueValidator(0), MaxValueValidator(1)])
    width = models.FloatField(validators=[MinValueValidator(0.01), MaxValueValidator(1)])
    height = models.FloatField(validators=[MinValueValidator(0.01), MaxValueValidator(1)])
    required = models.BooleanField(default=True)
    # Text values can also hold a demo drawn-image data URL. Production should
    # move these images to private file storage instead of duplicating data.
    text_value = models.TextField(blank=True)
    checkbox_value = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['page', 'y', 'x']

    @property
    def request(self):
        return self.signer.request


class SigningEvent(models.Model):
    class Kind(models.TextChoices):
        CREATED = 'created', 'Created'
        SENT = 'sent', 'Sent'
        VIEWED = 'viewed', 'Viewed'
        SIGNED = 'signed', 'Signed'
        CONSENT = 'consent', 'Test consent accepted'
        DECLINED = 'declined', 'Declined'
        COMPLETED = 'completed', 'Completed'

    request = models.ForeignKey(SigningRequest, on_delete=models.CASCADE, related_name='events')
    signer = models.ForeignKey(Signer, null=True, blank=True, on_delete=models.SET_NULL, related_name='events')
    kind = models.CharField(max_length=12, choices=Kind.choices)
    occurred_at = models.DateTimeField(default=timezone.now)
    detail = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['occurred_at', 'id']

    def __str__(self):
        return f'{self.get_kind_display()} — {self.request.title}'
