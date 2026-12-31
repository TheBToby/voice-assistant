import logging
import re

_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|access_token|api_key|apikey|authorization)=)[^&\s\"]+"
)
_BEARER_RE = re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s\r\n]+")
_IGNORED_ROOT_PREFIXES = (
    "ignoring byte stream with topic 'lk.agent.session'",
    "ignoring text stream with topic 'lk.transcription'",
)


def redact_sensitive_data(message: str) -> str:
    message = _QUERY_SECRET_RE.sub(lambda match: match.group(1) + "<redacted>", message)
    return _BEARER_RE.sub(lambda match: match.group(1) + "<redacted>", message)


class BridgeLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact_sensitive_data(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
            message = redacted
        if record.name == "root" and message.startswith(_IGNORED_ROOT_PREFIXES):
            return False
        if record.name == "uvicorn.access" and (
            '"GET /health HTTP/' in message or '"GET /health?' in message
        ):
            return False
        return True


def _add_filter(target: logging.Logger | logging.Handler) -> None:
    if not any(isinstance(existing, BridgeLogFilter) for existing in target.filters):
        target.addFilter(BridgeLogFilter())


def install_log_filters() -> None:
    for logger in (logging.getLogger(), logging.getLogger("uvicorn.access")):
        _add_filter(logger)
        for handler in logger.handlers:
            _add_filter(handler)
