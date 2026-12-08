class RedactSigningTokenFromRequestLogs:
    """Keep bearer signing tokens out of Django's HTTP request access logs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.resolver_match and request.resolver_match.url_name in {
            'esignature_sign', 'esignature_signing_document',
        }:
            redacted = '/sign/[redacted]/'
            request.path = redacted
            request.path_info = redacted
            request.META['PATH_INFO'] = redacted
