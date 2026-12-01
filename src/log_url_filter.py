"""Keep secret URL paths out of the logs.

The root logger runs at INFO, so httpx writes every outgoing request with its
full URL, and MCP errors quote the URL as well. Some MCP servers (Home
Assistant among them) authenticate by a secret path segment, which would then
sit in the container log and in data/logs/app.log.

The filter keeps scheme, host, port and the path segments of well-known APIs,
which is what error analysis needs. Every other segment becomes ``***``;
credentials, query values and fragments are removed. It is an allowlist on
purpose: an unknown segment is treated as a secret.
"""

import logging
import re
from urllib.parse import urlsplit

# Loggers that write outgoing URLs at INFO or above. A logger filter only sees
# records logged on exactly that logger, so each one is listed.
_LOGGERS = (
    "httpx", "httpx2",
    "mcp.client.sse", "mcp.client.streamable_http", "mcp.client.auth.oauth2",
    "src.mcp_manager",
)

_SAFE_SEGMENTS = frozenset("""
    api v1 openai chat completions responses messages models embeddings embed
    rerank images generations edits videos audio speech transcriptions
    tags show generate ps version health props slots search
    mcp sse key credits auth oauth authorize token register
    .well-known oauth-authorization-server oauth-protected-resource
    openid-configuration
""".split())
_VERSION_SEGMENT = re.compile(r"v\d+(?:(?:alpha|beta)\d*)?")

_URL = re.compile(r"""\b(?:https?|wss?)://[^\s"'<>`]+""", re.IGNORECASE)
# Sentence punctuation that follows a URL in a message but is not part of it.
_TRAILING = ".,:;)]}"
_MASK = "***"


def _redact(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.netloc.rsplit("@", 1)[-1]
        path = "/".join(
            segment if not segment
            or segment.lower() in _SAFE_SEGMENTS
            or _VERSION_SEGMENT.fullmatch(segment.lower())
            else _MASK
            for segment in parts.path.split("/")
        )
        query = f"?{_MASK}" if parts.query else ""
        return f"{parts.scheme}://{host}{path}{query}"
    except ValueError:
        return _MASK


def redact_urls_in_text(text: str) -> str:
    def _replace(match: re.Match) -> str:
        found = match.group(0)
        url = found.rstrip(_TRAILING)
        return _redact(url) + found[len(url):]

    return _URL.sub(_replace, text)


class UrlRedactionFilter(logging.Filter):
    """Rewrites a record in place; never drops it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            redacted = redact_urls_in_text(message)
            if redacted != message:
                record.msg, record.args = redacted, ()
            if record.exc_info and not record.exc_text:
                # Formatters reuse exc_text instead of formatting exc_info
                # again, so the redacted traceback is what gets written.
                record.exc_text = redact_urls_in_text(
                    logging.Formatter().formatException(record.exc_info)
                )
        except Exception:
            # Better to lose one message than to write an unredacted one.
            record.msg, record.args = "log message withheld: redaction failed", ()
            record.exc_info = record.exc_text = None
        return True


def install_log_url_filter() -> None:
    """Attach the filter to the URL-writing loggers. Safe to call twice."""
    for name in _LOGGERS:
        log = logging.getLogger(name)
        if not any(isinstance(f, UrlRedactionFilter) for f in log.filters):
            log.addFilter(UrlRedactionFilter())
