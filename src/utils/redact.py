"""Remove secrets from error text before it is shown on the status page or logged.

Request errors quote the URL they failed on, and plugin URLs often carry API keys
(``?api_key=...``) or private calendar and feed tokens in the path. Keep the host,
which is what helps diagnose an outage, and drop the rest.
"""

import re

_URL = re.compile(r"\b([a-z][a-z0-9+.-]*)://([^/\s'\"<>?#]+)([^\s'\"<>]*)", re.IGNORECASE)
# urllib3 quotes only the path: "Max retries exceeded with url: /apod?api_key=..."
_BARE_PATH = re.compile(r"(\burl: )/\S*", re.IGNORECASE)
_KEY_VALUE = re.compile(
    r"\b(api[_-]?key|apikey|appid|access_token|auth|token|key|secret|password|passwd|sig|signature)=[^&\s'\"]+",
    re.IGNORECASE,
)


def _shorten_url(match):
    scheme, netloc, rest = match.group(1), match.group(2), match.group(3)
    host = netloc.rsplit("@", 1)[-1]  # drop user:password@
    return f"{scheme}://{host}" + ("/..." if rest.strip("/") else "")


def redact_secrets(text):
    """Return text with URL paths, query strings, credentials and key=value secrets removed."""
    text = str(text)
    text = _URL.sub(_shorten_url, text)
    text = _BARE_PATH.sub(lambda m: m.group(1) + "/...", text)
    return _KEY_VALUE.sub(lambda m: m.group(1) + "=REDACTED", text)
