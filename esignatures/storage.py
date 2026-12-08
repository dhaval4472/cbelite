from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateDocumentStorage(FileSystemStorage):
    """Private local demo storage with no public base URL."""

    def __init__(self):
        super().__init__(location=settings.PRIVATE_MEDIA_ROOT, base_url=None)


# No base_url is configured: document URLs are never exposed by the storage
# backend. Every read goes through an authorised Django view.
private_document_storage = PrivateDocumentStorage()
