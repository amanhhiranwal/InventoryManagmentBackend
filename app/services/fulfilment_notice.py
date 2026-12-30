"""Telling people where an order has got to.

The discount chain goes quiet once an order is confirmed - without this, an
order could travel all the way from payment to installation with nobody
outside the CRM hearing about it. This carries the letter through the rest
of the journey. Every stage move rings the bell for the salesperson and
every manager above them, so the whole line can follow it in the CRM.

The email is another matter: it goes only to the person whose turn it is.
An order that has landed on a desk is mailed to the people staffing that
desk; one that is nobody's desk - delivered, on hold, cancelled, closed -
goes to its owner. The managers and the founder are not written to at every
stage; they have the bell.

Never allowed to break the move it is reporting. A mail server that is
down must not stop an order being dispatched.
"""

import logging

from sqlalchemy.orm import Session

from app.core.fulfilment import (
    ACCOUNTS,
    BUSINESS_COORDINATOR,
    LOGISTICS,
    PRODUCTION,
    desk_for,
)
from app.core.workflow_status import SalesOrderStatus
from app.models.user import User
from app.services.email_service import EmailService
from app.services.email_templates import EmailLetter, inr
from app.services.hierarchy_service import HierarchyService
from app.services.notification_service import notify_users

logger = logging.getLogger(__name__)

#: Where a desk works, so its notification opens the queue rather than one
#: order in isolation.
DESK_LINKS = {
    # The coordinator works from the Sales Order pages.
    BUSINESS_COORDINATOR: "/sales/orders",
    ACCOUNTS: "/fulfilment/accounts",
    PRODUCTION: "/fulfilment/production",
    LOGISTICS: "/fulfilment/logistics",
}

#: What each stage means to the people reading about it, as a sentence
#: rather than a status code.
STAGE_NOTE: dict[str, str] = {
    SalesOrderStatus.CONFIRMED: (
        "The order is approved and confirmed. The business coordinator will "
        "check the advance against the payment terms."
    ),
    SalesOrderStatus.ADVANCE_ACCEPTED: (
        "The business coordinator has accepted the advance. The order is "
        "ready to be processed to accounts."
    ),
    # ORDER_PROCESSED is left out on purpose: processing sends accounts
    # their own letter (announce_processing), with the terms in it.
    SalesOrderStatus.PAYMENT_VERIFIED: (
        "Accounts have verified the payment. The order can go to production "
        "for procurement."
    ),
    SalesOrderStatus.PROCUREMENT: (
        "Production have taken the order: stock is being picked or placed on "
        "order."
    ),
    SalesOrderStatus.READY: (
        "Production have issued the units by serial number. The order is "
        "ready for logistics to dispatch."
    ),
    SalesOrderStatus.DISPATCHED: "The order has left the warehouse.",
    SalesOrderStatus.OUT_FOR_DELIVERY: "The order is out for delivery to the client.",
    SalesOrderStatus.DELIVERED: (
        "The order has reached the client. Installation can be scheduled."
    ),
    SalesOrderStatus.INSTALLED: (
        "Installation is complete. Any balance payment can now be collected."
    ),
    SalesOrderStatus.COMPLETED: (
        "The order is closed - delivered, installed and paid in full."
    ),
    SalesOrderStatus.ON_HOLD: (
        "The order has been put on hold and needs a correction before it can "
        "go any further."
    ),
    SalesOrderStatus.CANCELLED: "The order has been cancelled.",
}


def _name(user: User | None) -> str:
    if user is None:
        return "Someone"

    full = f"{user.first_name or ''} {user.last_name or ''}".strip()

    return full or (user.email or "Someone")


def desk_holders(role: str, db: Session) -> list[User]:
    """Everyone staffing a desk, so its queue is never a surprise.

    Falls back to the super admins where nobody holds the role, because an
    order nobody has been told about is an order that stops.
    """

    holders = [
        user
        for user in db.query(User).filter(User.is_active.is_(True)).all()
        if role in {r.role_name for r in (user.roles or [])}
    ]

    if holders:
        return holders

    return (
        db.query(User)
        .filter(User.is_super_admin.is_(True), User.is_active.is_(True))
        .all()
    )


def _has_address(user: User | None) -> bool:
    return user is not None and bool((user.email or "").strip())


def _addresses(users: list[User]) -> list[str]:
    """Each person's address once, in order, skipping anyone without one."""

    return list(dict.fromkeys(u.email.strip() for u in users if _has_address(u)))


def desk_recipients(role: str, db: Session) -> list[User]:
    """The people to email when an order lands on this desk.

    Whoever staffs it, and nobody else. A desk is a shared queue, so every
    holder who can be written to is told. Where none of them has an address
    - or nobody holds the role - it goes to the super admins who can be
    written to, who stand in for any desk, rather than to nobody.
    """

    holders = [user for user in desk_holders(role, db) if _has_address(user)]

    if holders:
        return holders

    admins = [
        user
        for user in db.query(User)
        .filter(User.is_super_admin.is_(True), User.is_active.is_(True))
        .all()
        if _has_address(user)
    ]

    if not admins:
        logger.warning(
            "Nobody on the %s desk, and no super admin, has an email address: "
            "the mail for this order cannot go anywhere.",
            role,
        )

    return admins


def _owner_recipients(owner: User | None, managers: list[User]) -> list[User]:
    """Who to write to when an order is nobody's desk: its owner.

    If the owner has gone or has no address, their nearest manager who has
    one - somebody still has to hear that an order is on hold.
    """

    for person in (owner, *managers):
        if _has_address(person):
            return [person]

    return []


def _line(owner_id: str | None, db: Session) -> tuple[User | None, list[User]]:
    """The order's owner and the managers above them, nearest first."""

    if not owner_id:
        return None, []

    users = db.query(User).filter(User.is_active.is_(True)).all()
    by_id = {str(u.id): u for u in users}

    managers = {
        str(u.id): (str(u.reports_to_id) if u.reports_to_id else None)
        for u in users
    }

    chain = HierarchyService.manager_chain(str(owner_id), managers)

    return by_id.get(str(owner_id)), [by_id[uid] for uid in chain if uid in by_id]


def record_stage_change(
    order,
    db: Session,
    *,
    previous: str | None,
    actor_name: str | None = None,
    actor_id=None,
    remarks: str | None = None,
) -> list[dict]:
    """Everything that follows an order reaching a new stage.

    The stock moves and the people are told. Kept together because the two
    must not drift apart - an order that went out without the shelf being
    counted down is exactly the bug this whole thing exists to stop - and
    because every path that moves an order should do both.
    """

    from app.services.stock_movement_service import apply_for_stage

    moved = apply_for_stage(order, previous or "", db, actor=actor_name)

    announce_stage(
        order,
        db,
        previous=previous,
        actor_name=actor_name,
        actor_id=actor_id,
        remarks=remarks,
        stock_moved=moved,
    )

    return moved


def announce_stage(
    order,
    db: Session,
    *,
    previous: str | None,
    actor_name: str | None = None,
    actor_id=None,
    remarks: str | None = None,
    stock_moved: list[dict] | None = None,
) -> None:
    """Write to the reporting line about a sales order's new stage.

    Only the fulfilment stages are announced. Pending Approval is left to
    the approval chain, which already writes a better letter about it,
    and a draft is nobody's news yet.
    """

    stage = str(getattr(order, "status", "") or "")

    if stage not in STAGE_NOTE or stage == previous:
        return

    try:
        from app.services.approval_service import app_url

        owner, managers = _line(
            str(order.creator_id) if order.creator_id else None, db
        )

        reference = order.order_number or f"#{order.id}"
        heading = f"Sales order {reference}: {_label(stage)}"
        link = f"/sales/orders/{order.id}"

        facts: list[tuple[str, str]] = [
            ("Order No.", reference),
            ("Customer", order.customer_name or "-"),
            ("Stage", _label(stage)),
        ]

        if order.grand_total:
            facts.append(("Order value", inr(order.grand_total)))

        if getattr(order, "outstanding_balance", None):
            facts.append(("Balance due", inr(order.outstanding_balance)))

        if remarks:
            facts.append(("Remarks", remarks))

        # Whose turn it is decides who is written to. An order that has
        # landed on a desk is the desk's to act on; anything else - the
        # salesperson's own delivered stage, on hold, cancelled, closed - is
        # its owner's. The bell below still goes to the whole line.
        next_desk = desk_for(stage)

        # What left the shelf, and what is left on it - to the two desks that
        # work from the shelf. The owner's letter (an order called off or put on
        # hold goes back to whoever raised it) carries no stock lines: stock is
        # not shown to the sales line (see stock_visibility_service).
        shelf_desk = next_desk is not None and next_desk.role in (PRODUCTION, LOGISTICS)

        for line in (stock_moved or []) if shelf_desk else []:
            facts.append((
                ("Issued" if line["direction"] == "OUT" else "Returned")
                + f" - {line['product']}",
                f"{line['quantity']:g} of {line['stock_before']:g}, "
                f"{line['stock_after']:g} left in stock",
            ))

        # The trail so far, so nobody has to open the CRM to see how far
        # along the order is.
        facts.append(("Fulfilment", _strip(stage)))

        if next_desk is not None:
            mail_to = desk_recipients(next_desk.role, db)
        else:
            mail_to = _owner_recipients(owner, managers)

        letter = EmailLetter(
            db,
            heading=heading,
            greeting=f"Dear {_name(owner)}," if owner else None,
            paragraphs=[
                STAGE_NOTE[stage],
                (
                    f"{actor_name} moved it there."
                    if actor_name
                    else "The order has moved there."
                ),
            ],
            facts=facts,
            action=(f"Open sales order {reference}", app_url(link, db)),
            sign_off_name=actor_name or _name(owner),
        )

        recipients = [u for u in [owner, *managers] if u is not None]

        notify_users(
            db,
            [u.id for u in recipients],
            module="sales_order",
            entity_id=order.id,
            action=_label(stage),
            message=f"{reference} - {STAGE_NOTE[stage]}",
            link=link,
            actor_id=actor_id,
            actor_name=actor_name,
            commit=True,
        )

        # And whoever the order has just landed on, with a link to their own
        # desk rather than to the order's page: it is a job, not news.
        if next_desk is not None:
            holders = desk_holders(next_desk.role, db)

            notify_users(
                db,
                [u.id for u in holders],
                module="sales_order",
                entity_id=order.id,
                action=f"With {next_desk.role}",
                message=f"{reference} - {next_desk.asks}",
                link=DESK_LINKS.get(next_desk.role, link),
                actor_id=actor_id,
                actor_name=actor_name,
                commit=True,
            )

        addresses = _addresses(mail_to)

        # Confirmed is the mail Accounts acts on - collect the advance -
        # so it carries the sales order itself.
        attachments = None

        if stage == SalesOrderStatus.CONFIRMED:
            try:
                from app.services.sales_order_pdf_service import sales_order_attachment

                attachments = sales_order_attachment(order.id, db)
            except Exception:  # noqa: BLE001 - the mail still goes without it
                logger.exception("Could not attach sales order %s", order.id)

        if addresses:
            EmailService.send(
                to=addresses[:1],
                subject=f"{_label(stage)} - sales order {reference}",
                text_body=letter.text(),
                html_body=letter.html(),
                cc=addresses[1:],
                attachments=attachments,
            )
        else:
            # The bell above still rang; say in the log that no letter could
            # go, rather than letting it vanish.
            logger.warning(
                "No email sent for sales order %s reaching %s: nobody to "
                "write to has an address on file.",
                reference,
                stage,
            )
    except Exception:  # noqa: BLE001 - never block the move being reported
        logger.exception(
            "Could not announce sales order %s reaching %s",
            getattr(order, "id", "?"),
            stage,
        )


def _label(stage: str) -> str:
    """The stage as a person would say it."""

    from app.services.sales_order_service import SALES_ORDER_STATUS_ACTIONS

    return SALES_ORDER_STATUS_ACTIONS.get(stage, stage.replace("_", " ").title())


def _strip(stage: str) -> str:
    """The fulfilment chain with the current stage marked."""

    if stage not in SalesOrderStatus.PIPELINE:
        return _label(stage)

    reached = SalesOrderStatus.PIPELINE.index(stage)

    return " -> ".join(
        f"[{step.replace('_', ' ').title()}]"
        if index == reached
        else step.replace("_", " ").title()
        for index, step in enumerate(SalesOrderStatus.PIPELINE)
    )


def announce_processing(order, invoice, db: Session, actor_name: str | None) -> None:
    """Hand a confirmed order to the desks that take it from here.

    An approved order used to sit there: the chain had cleared it and
    nobody downstream had been told. Accounts need the advance and the
    terms to collect against, so this is the letter that says the order
    is theirs now - and it names the invoice, because that is what the
    money comes in against.

    Never allowed to break what it reports.
    """

    try:
        from app.services.company_profile_service import app_url

        owner, managers = _line(
            str(order.creator_id) if order.creator_id else None, db
        )

        accounts = desk_holders(ACCOUNTS, db)
        reference = order.order_number or f"#{order.id}"
        link = f"/sales/orders/{order.id}"

        advance_percent = (
            invoice.advance_percent
            if invoice is not None and invoice.advance_percent is not None
            else getattr(order, "advance_percent", None)
        )

        total = getattr(order, "grand_total", None) or 0

        facts: list[tuple[str, str]] = [
            ("Order No.", reference),
            ("Customer", order.customer_name or "-"),
        ]

        if invoice is not None:
            facts.append(("Proforma invoice", invoice.pi_number or f"#{invoice.id}"))

        if total:
            facts.append(("Order value", inr(total)))

        if advance_percent is not None:
            facts.append(("Advance", f"{advance_percent:g}%"))

            if total:
                facts.append(
                    ("Advance due", inr(float(total) * float(advance_percent) / 100.0))
                )

        terms = getattr(order, "payment_terms", None) or (
            getattr(invoice, "payment_terms", None) if invoice is not None else None
        )

        if terms:
            facts.append(("Payment terms", str(terms)))

        recipients = [u for u in [*accounts, owner, *managers] if u is not None]

        notify_users(
            db,
            [u.id for u in recipients],
            module="sales_order",
            entity_id=order.id,
            action="Order Processing",
            message=(
                f"Sales order {reference} is ready to process - accounts to "
                "collect the advance against the proforma invoice."
            ),
            link=link,
            actor_name=actor_name,
        )

        # The bell above goes to the whole line; the letter goes to the
        # accounts desk alone, whose job it is to collect the advance.
        addresses = _addresses(desk_recipients(ACCOUNTS, db))

        if not addresses:
            logger.warning(
                "No email sent for sales order %s ready to process: nobody "
                "on the accounts desk has an address on file.",
                reference,
            )
            return

        letter = EmailLetter(
            db,
            heading=f"Sales order {reference} is ready to process",
            greeting="Dear Accounts,",
            paragraphs=[
                f"{actor_name or 'The sales team'} has sent this order on "
                "for processing. The approval is cleared and the proforma "
                "invoice is raised.",
                "The advance and the terms are below. Once the money is in, "
                "verify the payment on the order and it moves to "
                "procurement.",
            ],
            facts=facts,
            action=(f"Open sales order {reference}", app_url(link, db)),
            sign_off_name=actor_name,
        )

        # The letter Accounts act on, so it carries the sales order itself.
        attachments = None

        try:
            from app.services.sales_order_pdf_service import sales_order_attachment

            attachments = sales_order_attachment(order.id, db)
        except Exception:  # noqa: BLE001 - the mail still goes without it
            logger.exception("Could not attach sales order %s", order.id)

        EmailService.send(
            to=addresses[:1],
            subject=f"Sales order {reference} is ready to process",
            text_body=letter.text(),
            html_body=letter.html(),
            cc=addresses[1:],
            attachments=attachments,
        )
    except Exception:  # noqa: BLE001 - the order is already on its way
        logger.exception("Could not announce processing for order %s", getattr(order, "id", "?"))
