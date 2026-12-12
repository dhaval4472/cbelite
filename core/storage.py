from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivateDocumentStorage(FileSystemStorage):
    """Private local storage with no public base URL.

    Used for workspace documents. Every read goes through an authorised
    Django view; the directory is never exposed by Nginx or static/media URLs.
    """

    def __init__(self):
        super().__init__(location=settings.PRIVATE_MEDIA_ROOT, base_url=None)


private_document_storage = PrivateDocumentStorage()
