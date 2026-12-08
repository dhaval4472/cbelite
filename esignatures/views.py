import json
from functools import wraps

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from core.models import AuditLog
from .certificates import store_certificate
from .consent import TEST_CONSENT_NOTICE, TEST_CONSENT_VERSION
from .forms import SignerFormSet, SigningRequestForm
from .models import SignatureField, Signer, SigningEvent, SigningRequest
from .services import (
    decline_signer, finish_signer, mark_sent, request_client_metadata, save_layout, serialise_field,
)


def admin_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), '/admin-login/')
        if request.user.role != 'admin':
            return redirect('home')
        return view(request, *args, **kwargs)
    return wrapped


def _demo_context():
    return {'demo_mode': True}


@admin_required
@require_GET
def dashboard(request):
    requests = SigningRequest.objects.select_related('transaction_file').prefetch_related('signers')
    query = request.GET.get('q', '').strip()[:200]
    status = request.GET.get('status', '').strip()
    if query:
        requests = requests.filter(Q(title__icontains=query) | Q(signers__name__icontains=query)).distinct()
    if status in SigningRequest.Status.values:
        requests = requests.filter(status=status)
    else:
        status = ''
    page_obj = Paginator(requests, 25).get_page(request.GET.get('page'))
    return render(request, 'esignatures/dashboard.html', {
        'page_obj': page_obj, 'q': query, 'status': status,
        'statuses': SigningRequest.Status.choices, **_demo_context(),
    })


@admin_required
def request_create(request):
    if request.method == 'POST':
        form = SigningRequestForm(request.POST, request.FILES)
        formset = SignerFormSet(request.POST)
        if form.is_valid() and formset.is_valid():
            signing_request = form.save(commit=False)
            signing_request.created_by = request.user
            signing_request.page_count = form.page_count
            signing_request.save()
            formset.instance = signing_request
            formset.save()
            SigningEvent.objects.create(request=signing_request, kind=SigningEvent.Kind.CREATED)
            AuditLog.record(
                request.user, 'Demo signing request created', 'SigningRequest', signing_request.pk,
                signing_request.title,
            )
            messages.success(request, 'Demo signing request created. Place the signer fields before sending.')
            return redirect('esignature_prepare', pk=signing_request.pk)
    else:
        form = SigningRequestForm()
        formset = SignerFormSet()
    return render(request, 'esignatures/request_form.html', {
        'form': form, 'formset': formset, **_demo_context(),
    })


@admin_required
@require_GET
def request_detail(request, pk):
    signing_request = get_object_or_404(
        SigningRequest.objects.select_related('transaction_file', 'created_by').prefetch_related('signers__fields'),
        pk=pk,
    )
    return render(request, 'esignatures/request_detail.html', {
        'signing_request': signing_request,
        'events': signing_request.events.select_related('signer'),
        'can_prepare': signing_request.status == SigningRequest.Status.DRAFT,
        **_demo_context(),
    })


@admin_required
@require_GET
def request_prepare(request, pk):
    signing_request = get_object_or_404(SigningRequest.objects.prefetch_related('signers__fields'), pk=pk)
    if signing_request.status != SigningRequest.Status.DRAFT:
        messages.info(request, 'The field layout is locked after the request is sent.')
        return redirect('esignature_detail', pk=pk)
    signers = [{
        'id': str(signer.id), 'name': signer.name, 'email': signer.email,
        'role': signer.role, 'color_index': index % 6,
    } for index, signer in enumerate(signing_request.signers.all())]
    fields = [serialise_field(field) for signer in signing_request.signers.all() for field in signer.fields.all()]
    return render(request, 'esignatures/prepare.html', {
        'signing_request': signing_request, 'signers_json': signers, 'fields_json': fields,
        'pdf_url': reverse('esignature_original', args=[signing_request.pk]) + '?inline=1',
        'fields_url': reverse('esignature_fields_save', args=[signing_request.pk]),
        **_demo_context(),
    })


@admin_required
@require_POST
def fields_save(request, pk):
    signing_request = get_object_or_404(SigningRequest, pk=pk)
    try:
        payload = json.loads(request.body.decode('utf-8'))
        if not isinstance(payload, dict):
            raise ValueError('The field layout is invalid.')
        fields = save_layout(signing_request, payload.get('fields'))
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'fields': [serialise_field(field) for field in fields]})


@admin_required
@require_POST
def request_send(request, pk):
    signing_request = get_object_or_404(SigningRequest, pk=pk)
    try:
        mark_sent(signing_request)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect('esignature_prepare', pk=signing_request.pk)
    AuditLog.record(
        request.user, 'Demo signing request sent', 'SigningRequest', signing_request.pk,
        signing_request.title,
    )
    messages.success(request, 'Demo request is ready to sign. Open each signer link from this page; no email was sent.')
    return redirect('esignature_detail', pk=signing_request.pk)


def _document_response(document, title, inline=False):
    response = FileResponse(document.open('rb'), content_type='application/pdf')
    disposition = 'inline' if inline else 'attachment'
    fallback = ''.join(c if c.isalnum() or c in '-_' else '-' for c in title)[:80] or 'document'
    response['Content-Disposition'] = f'{disposition}; filename="{fallback}.pdf"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@admin_required
@require_GET
def original_document(request, pk):
    signing_request = get_object_or_404(SigningRequest, pk=pk)
    return _document_response(signing_request.original_pdf, signing_request.title + '-original', request.GET.get('inline') == '1')


@admin_required
@require_GET
def completed_document(request, pk):
    signing_request = get_object_or_404(SigningRequest, pk=pk)
    if not signing_request.completed_pdf:
        raise Http404
    return _document_response(signing_request.completed_pdf, signing_request.title + '-completed')


@admin_required
@require_GET
def completion_certificate(request, pk):
    signing_request = get_object_or_404(SigningRequest.objects.prefetch_related('signers__fields'), pk=pk)
    if signing_request.status != SigningRequest.Status.COMPLETED:
        raise Http404
    if not signing_request.certificate_pdf:
        store_certificate(signing_request)
    return _document_response(signing_request.certificate_pdf, signing_request.title + '-completion-certificate')


def _signer_for_token(token):
    return get_object_or_404(
        Signer.objects.select_related('request', 'request__transaction_file').prefetch_related('fields'),
        access_token=token,
    )


def _signing_fields(signer, submitted=None, signature_data='', initials_data=''):
    rows = []
    for field in signer.fields.all():
        row = serialise_field(field)
        if submitted and str(field.id) in submitted:
            value = submitted[str(field.id)].get('value') if isinstance(submitted[str(field.id)], dict) else ''
            if field.kind == SignatureField.Kind.CHECKBOX:
                row['checkbox_value'] = value is True
            else:
                row['text_value'] = str(value or '')[:4000]
        if field.kind == SignatureField.Kind.SIGNATURE:
            row['text_value'] = signature_data or (signer.signature_data if signer.status == Signer.Status.SIGNED else '')
        elif field.kind == SignatureField.Kind.INITIALS:
            row['text_value'] = initials_data or (signer.initials_data if signer.status == Signer.Status.SIGNED else '')
        elif not row['text_value'] and not submitted:
            if field.kind == SignatureField.Kind.FULL_NAME:
                row['text_value'] = signer.name
            elif field.kind == SignatureField.Kind.DATE_SIGNED:
                row['text_value'] = timezone.localdate().isoformat()
        rows.append(row)
    return rows


@require_GET
def signing_document(request, token):
    signer = _signer_for_token(token)
    if signer.request.status == SigningRequest.Status.DRAFT:
        raise Http404
    return _document_response(signer.request.original_pdf, signer.request.title + '-demo', inline=True)


def sign(request, token):
    signer = _signer_for_token(token)
    signing_request = signer.request
    errors = []
    submitted = None
    signature_data = ''
    initials_data = ''

    if signing_request.status not in (SigningRequest.Status.DRAFT, SigningRequest.Status.COMPLETED, SigningRequest.Status.DECLINED) and not signer.viewed_at:
        signer.viewed_at = timezone.now()
        signer.save(update_fields=['viewed_at'])
        SigningEvent.objects.create(request=signing_request, signer=signer, kind=SigningEvent.Kind.VIEWED)

    if request.method == 'POST':
        if request.POST.get('action') == 'decline':
            try:
                decline_signer(signer)
                messages.success(request, 'This demo request was declined.')
                return redirect('esignature_sign', token=token)
            except ValueError as exc:
                errors.append(str(exc))
        else:
            signature_data = request.POST.get('signature_data', '')
            initials_data = request.POST.get('initials_data', '')
            try:
                submitted = json.loads(request.POST.get('payload', '{}'))
                if not isinstance(submitted, dict):
                    raise ValueError('The submitted field data is invalid.')
            except (json.JSONDecodeError, ValueError) as exc:
                errors.append(str(exc))
                submitted = {}
            if not request.POST.get('consent'):
                errors.append('Tick the test consent checkbox before finishing.')
            if not errors:
                try:
                    ip_address, user_agent = request_client_metadata(request)
                    finish_signer(
                        signer, submitted, signature_data, initials_data,
                        ip_address_value=ip_address, user_agent=user_agent,
                    )
                    messages.success(request, 'Your demo signing role is complete.')
                    return redirect('esignature_sign', token=token)
                except ValueError as exc:
                    errors.append(str(exc))

    fields = _signing_fields(signer, submitted, signature_data, initials_data)
    readonly = (
        signer.status != Signer.Status.PENDING
        or signing_request.status in (SigningRequest.Status.DRAFT, SigningRequest.Status.COMPLETED, SigningRequest.Status.DECLINED)
    )
    return render(request, 'esignatures/sign.html', {
        'signer': signer, 'signing_request': signing_request, 'fields_json': fields,
        'pdf_url': reverse('esignature_signing_document', args=[token]),
        'signature_data': signature_data or signer.signature_data,
        'initials_data': initials_data or signer.initials_data,
        'errors': errors, 'readonly': readonly,
        'consent_notice': TEST_CONSENT_NOTICE, 'consent_version': TEST_CONSENT_VERSION,
        **_demo_context(),
    })
