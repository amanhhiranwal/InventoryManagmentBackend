"""Who may be told how many units of a product are on the shelf.

The salesperson's side of the business quotes and orders without being
shown stock: an Area Manager, a Zonal Head and an AVP pick any product,
and whether the shelf can cover it is settled later, at the production
desk, which will not move an order on until a serial number is named for
every unit. The two people who sign the order off - the CEO and the Founder
- are shown the stock beside what is being ordered, and so is a super
admin, who stands in for the Founder everywhere else.

That is decided here, on the server, once. The pickers' catalogue and the
sales order PDF both ask this module, so a role that may not see stock is
not sent it - hiding it in a page would leave it in the response.
"""

import logging
from uuid import UUID

from app.models.user import User

logger = logging.getLogger(__name__)

#: The roles that are shown stock, besides a super admin.
STOCK_VISIBLE_ROLES = frozenset({"CEO", "Founder"})


def role_sees_stock(role: str | None) -> bool:
    """Whether an approval step held by this role is a step that sees stock."""

    return str(role or "").strip() in STOCK_VISIBLE_ROLES


def user_sees_stock(current_user: dict | None, db) -> bool:
    """Whether the signed-in person may be shown stock.

    Read from the account, not from what the token says: a token outlives
    a change of role, and this is the question that decides whether a
    number leaves the server.
    """

    user_id = (current_user or {}).get("user_id")

    if not user_id:
        return False

    try:
        user_id = UUID(str(user_id))
    except ValueError:
        # Not an id at all, so not anybody's account: nothing is shown.
        return False

    user = db.query(User).filter(User.id == user_id).first()

    if user is None or not user.is_active:
        return False

    if user.is_super_admin:
        return True

    return any(role_sees_stock(role.role_name) for role in user.roles)


def line_stock_key(line: dict) -> str:
    """What a line is matched to the shelf by: its SKU, else its model - the
    same key the picker groups by, and the one the PDF's In Stock column uses."""

    return str((line or {}).get("sku") or (line or {}).get("model") or "").strip().lower()


def lines_with_stock(lines: list | None) -> tuple[list, bool]:
    """These order lines with the units on the shelf now on each product line.

    Returns the lines and whether stock could not be read. A line with no
    product behind it - a warranty term, the AI add-on, one typed by hand -
    has no shelf and gets no ``instock``. Short of the quantity ordered is
    for the page to say; this carries the numbers only. A failed read is
    reported, never drawn as an empty shelf.

    Only for callers that have asked ``user_sees_stock`` first.
    """

    from app.services.inventory_service import InventoryService

    lines = list(lines or [])

    try:
        on_shelf = InventoryService.instock_by_sku()
    except Exception:  # noqa: BLE001 - the order is still returned; stock_unread says it was not read
        logger.exception("Could not read stock for an order's lines")
        return lines, True

    out = []

    for line in lines:
        key = line_stock_key(line) if isinstance(line, dict) else ""

        if key and key in on_shelf:
            out.append({**line, "instock": on_shelf[key]})
        else:
            out.append(dict(line) if isinstance(line, dict) else line)

    return out, False


def approval_step_sees_stock(approval) -> bool:
    """Whether the step an approval is waiting on belongs to the CEO or the Founder.

    Which step it is waiting on - not who the mail ended up with - decides
    whether the order that travels with the request carries stock, so the
    AVP's copy is the same whoever it is finally written to.
    """

    steps = getattr(approval, "steps", None) or []
    index = getattr(approval, "current_step", 0) or 0

    if not 0 <= index < len(steps):
        return False

    return role_sees_stock(steps[index].get("role"))
