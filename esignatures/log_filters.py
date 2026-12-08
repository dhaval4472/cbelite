import re


class RedactSigningTokenFilter:
    """Redact bearer tokens from formatted access/error log messages."""

    pattern = re.compile(r'(?<=/sign/)[^/\s]+')

    def filter(self, record):
        message = record.getMessage()
        redacted = self.pattern.sub('[redacted]', message)
        record.msg = redacted
        record.args = ()
        return True
