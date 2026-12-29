"""Masters > Sales Order Approval: who signs a sales order, by its advance.

Two lists of approvers, each in the order they sign:

  * ``with_advance`` - the order's payment terms ask for an advance of more
    than 0%;
  * ``without_advance`` - they ask for none (0%).

Nothing else decides it - not the customer type, not the discount (see
app.core.approvals). The lists are kept in a setting, and whoever holds the
``sales_approval.manage`` permission (Roles & Access; a super admin always
does) edits them here.

Saving is checked on the server whatever the screen sent: every approver has
to be a role that exists, none twice in one list, the AVP, the CEO and the
Founder in that order where they appear, and each list needs at least one -
an empty list would quietly mean "no approval at all", which is not something
a screen should be able to do by accident. A change applies to
orders sent up afterwards; one already in approval keeps the steps it was
given.
"""

import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.approvals import (
    APPROVAL_RULES_SETTING,
    MAX_APPROVERS,
    ladder_order_problem,
    read_approval_rules,
)
from app.models.role import Role
from app.services.company_profile_service import CompanyProfileService

#: The permission that opens the screen and saves it.
MANAGE_PERMISSION = "sales_approval.manage"

#: How each list is put to the person editing it.
RULES = [
    {
        "key": "with_advance",
        "title": "An advance is payable",
        "when": "The payment terms ask for more than 0% advance.",
    },
    {
        "key": "without_advance",
        "title": "No advance",
        "when": "The payment terms ask for 0% advance - 100% against delivery.",
    },
]


def role_options(db: Session) -> list[str]:
    """The roles an approver can be. A super admin signs any step already,
    so it is not one to pick."""

    return [
        role.role_name
        for role in db.query(Role).order_by(Role.role_name).all()
        if role.role_name.strip().lower() != "super admin"
    ]


def describe(db: Session) -> dict:
    """The lists as they stand, with what a screen needs to edit them."""

    current, problem = read_approval_rules(db)

    return {
        "rules": [{**rule, "steps": current[rule["key"]]} for rule in RULES],
        "options": role_options(db),
        "max_approvers": MAX_APPROVERS,
        # Said on the screen, so a saved value that cannot be read is not
        # shown as if it were the one in force.
        "warning": problem,
    }


def save(payload: dict, db: Session) -> dict:
    """Replace both lists, or change nothing.

    Raises 400 naming the list and the approver at fault, so the screen can
    say what to fix.
    """

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Send the two lists of approvers.")

    allowed = set(role_options(db))
    cleaned: dict[str, list[str]] = {}

    for rule in RULES:
        where = rule["title"]
        steps = payload.get(rule["key"])

        if not isinstance(steps, list) or not steps:
            raise HTTPException(
                status_code=400,
                detail=f"{where}: needs at least one approver.",
            )

        if len(steps) > MAX_APPROVERS:
            raise HTTPException(
                status_code=400,
                detail=f"{where}: no more than {MAX_APPROVERS} approvers.",
            )

        names: list[str] = []

        for step in steps:
            if not isinstance(step, str) or not step.strip():
                raise HTTPException(
                    status_code=400,
                    detail=f"{where}: every approver has to be a role.",
                )

            names.append(step.strip())

        unknown = [name for name in names if name not in allowed]

        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"{where}: {unknown[0]!r} is not a role you can pick.",
            )

        if len(set(names)) != len(names):
            raise HTTPException(
                status_code=400,
                detail=f"{where}: the same approver is listed twice.",
            )

        if ladder_order_problem(names):
            raise HTTPException(status_code=400, detail=f"{where}: {ladder_order_problem(names)}")

        cleaned[rule["key"]] = names

    CompanyProfileService.save_raw(APPROVAL_RULES_SETTING, json.dumps(cleaned), db)

    return describe(db)
