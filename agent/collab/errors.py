"""Error types shared by the collaboration layers.

``code`` is the HTTP status the API layer answers with, which is the reason these
carry data at all instead of being bare ``Exception`` subclasses: the difference
between "not yours" (404) and "yours, but read-only" (403) *is* the response, and
deciding it at the raise site keeps the mapping in one place.

Kept in their own module so :mod:`agent.collab.files` and :mod:`agent.collab.service`
can both raise them without importing each other.
"""

from __future__ import annotations

from typing import Optional


class CollabError(Exception):
    """Base class for everything the collaboration API translates."""

    code = 400

    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class Invalid(CollabError):
    """Malformed or missing input — 400."""

    code = 400


class NotVisible(CollabError):
    """Unknown object, or one this user must not know exists — 404.

    A non-member always gets this rather than a 403: a 403 would confirm that the
    flow, node or file exists (§14「权限测试」).
    """

    code = 404


class Forbidden(CollabError):
    """Visible but not allowed — 403."""

    code = 403


class Archived(Forbidden):
    """Flow is archived, i.e. read-only — 403 with an explanation (§10#46)."""


class Conflict(CollabError):
    """Uniqueness or concurrency rule could not be satisfied — 409."""

    code = 409


class FileTooLarge(CollabError):
    """One file exceeds ``collab_max_file_mb`` — 413."""

    code = 413


class QuotaExceeded(CollabError):
    """The flow (or the disk) is out of room — 507.

    Its own status because the remedy differs from "pick a smaller file": the
    user has to delete something, or the owner has to raise the quota.
    """

    code = 507


class BadExtension(CollabError):
    """Extension is not on the whitelist (or is explicitly blocked) — 415."""

    code = 415


class Disabled(CollabError):
    """This process must not serve collaboration — 503.

    Raised when another live process holds the single-instance lock, or when the
    data root is read-only. Its own status so the page can say "本实例未启用 /
    只读" instead of a generic failure (see ``agent.collab.bootstrap``).
    """

    code = 503
