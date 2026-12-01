"""Error types shared by the ECN layers.

``code`` is the HTTP status the API answers with, decided at the raise site so the
"not yours" (404) / "read-only" (403) distinction never leaks into the front end.

Mirrors the legacy shared-files module's ``errors.py``; kept separate because the
two modules share a process but not an error vocabulary (ECN has no archive
concept, the legacy module has no blocked node).
"""

from __future__ import annotations

from typing import Optional


class EcnError(Exception):
    """Base class for everything the ECN API translates."""

    code = 400

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class Invalid(EcnError):
    """Malformed or missing input — 400."""

    code = 400


class FieldInvalid(Invalid):
    """A form field failed validation — 400, carries ``field`` (方案 §13 T2)."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


class NotVisible(EcnError):
    """Unknown object, or one this user must not know exists — 404."""

    code = 404


class Forbidden(EcnError):
    """Visible but not allowed — 403."""

    code = 403


class Conflict(EcnError):
    """State moved under the caller (already handled / not current) — 409."""

    code = 409


class FileTooLarge(EcnError):
    """One file exceeds ``ecn_max_file_mb`` — 413."""

    code = 413


class QuotaExceeded(EcnError):
    """The instance is out of room — 507."""

    code = 507


class BadExtension(EcnError):
    """Extension is not on the whitelist — 415."""

    code = 415


class Disabled(EcnError):
    """This process must not serve ECN — 503 (lock held / root read-only)."""

    code = 503
