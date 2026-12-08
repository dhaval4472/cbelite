import io

from django import forms
from django.forms import inlineformset_factory
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from transactions.models import TransactionFile
from .models import Signer, SigningRequest

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
SELECT = INPUT
MAX_PDF_BYTES = 15 * 1024 * 1024


class SigningRequestForm(forms.ModelForm):
    class Meta:
        model = SigningRequest
        fields = ['title', 'original_pdf', 'transaction_file']
        labels = {
            'title': 'Document title',
            'original_pdf': 'PDF document',
            'transaction_file': 'Linked transaction file (optional)',
        }
        widgets = {
            'title': forms.TextInput(attrs={'class': INPUT, 'placeholder': 'e.g. Demo purchase agreement'}),
            'original_pdf': forms.ClearableFileInput(attrs={'class': INPUT + ' py-2', 'accept': 'application/pdf,.pdf'}),
            'transaction_file': forms.Select(attrs={'class': SELECT}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['transaction_file'].queryset = TransactionFile.objects.order_by('-created_at')
        self.fields['transaction_file'].empty_label = 'No linked file'

    def clean_original_pdf(self):
        upload = self.cleaned_data['original_pdf']
        if upload.size > MAX_PDF_BYTES:
            raise forms.ValidationError('The demo PDF must be 15 MB or smaller.')
        if not upload.name.lower().endswith('.pdf'):
            raise forms.ValidationError('Upload a PDF file.')
        try:
            raw = upload.read()
            reader = PdfReader(io.BytesIO(raw), strict=False)
            if reader.is_encrypted:
                raise forms.ValidationError('Password-protected PDFs are not supported in this demo.')
            page_count = len(reader.pages)
            if not page_count or page_count > 100:
                raise forms.ValidationError('The demo supports PDFs with 1 to 100 pages.')
        except forms.ValidationError:
            raise
        except (PdfReadError, ValueError, OSError, EOFError) as exc:
            raise forms.ValidationError('This file could not be read as a valid PDF.') from exc
        finally:
            upload.seek(0)
        self.page_count = page_count
        return upload


class SignerForm(forms.ModelForm):
    class Meta:
        model = Signer
        fields = ['name', 'email', 'role']
        widgets = {
            'name': forms.TextInput(attrs={'class': INPUT, 'placeholder': 'Full name'}),
            'email': forms.EmailInput(attrs={'class': INPUT, 'placeholder': 'name@example.test'}),
            'role': forms.TextInput(attrs={'class': INPUT, 'placeholder': 'Buyer, Seller, Agent…', 'list': 'signer-role-options'}),
        }

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()

    def clean_role(self):
        return self.cleaned_data['role'].strip()


SignerFormSet = inlineformset_factory(
    SigningRequest,
    Signer,
    form=SignerForm,
    extra=2,
    min_num=1,
    validate_min=True,
    can_delete=True,
)
