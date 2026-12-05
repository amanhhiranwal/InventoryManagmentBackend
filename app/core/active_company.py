"""The company a person has picked in the top-right switcher, for one request.

The browser sends it as the X-Company-Id header; the middleware in main.py
puts it here, and CompanyScopeService narrows leads, opportunities, proposals
and sales orders to it (other screens ignore it). No header means no
narrowing: everything works exactly as before.
Whether the person may pick that company is checked there, not here.
"""

from contextvars import ContextVar

HEADER = "X-Company-Id"

_active: ContextVar[str | None] = ContextVar("active_company", default=None)


def get() -> str | None:
    return _active.get()


def set_for_request(value: str | None):
    """Set it for the current request; returns the token to reset it with."""

    return _active.set((value or "").strip() or None)


def reset(token) -> None:
    _active.reset(token)
