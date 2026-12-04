"""Small protections for a web UI that has no login."""

import logging
from urllib.parse import urlparse

from flask import jsonify, request

logger = logging.getLogger(__name__)
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def is_cross_site(origin, host):
    """True when a browser Origin header names a different host than the one serving the request."""
    if not origin or origin == "null":
        return bool(origin)  # "null" comes from sandboxed or file:// pages
    return urlparse(origin).netloc.lower() != (host or "").lower()


def register_cross_site_guard(app):
    @app.before_request
    def _reject_cross_site_writes():
        if request.method not in UNSAFE_METHODS:
            return None
        origin = request.headers.get("Origin")
        if is_cross_site(origin, request.host):
            logger.warning(f"Rejected cross-site {request.method} {request.path} from {origin}")
            return jsonify({"error": "Cross-site request refused"}), 403
        return None
