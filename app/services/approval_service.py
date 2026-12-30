"""Raising and deciding discount approvals.

A salesperson applies a discount and sends it up; the chain from
app/core/approvals decides who has to sign, and each approval moves it one
step. Each step's email goes only to the person that step is waiting on -
the founder is written to when it is the founder's step and not before -
and the outcome goes back to whoever raised it. The rest of the reporting
line is told through the in-app bell.

The document is only released once the last step approves.
"""

import logging
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.timezone import iso
from app.core.approvals import (
    FOUNDER,
    PriceType,
    chain_for_raiser,
    describe_chain,
    effective_advance,
)
from app.models.approval import ApprovalDocument, ApprovalStatus, SalesApproval
from app.models.user import User
from app.core.config import settings
from app.services.email_service import EmailService
from app.services.email_templates import EmailLetter, inr
from app.services.hierarchy_service import HierarchyService
from app.services.notification_service import notify_users

logger = logging.getLogger(__name__)

#: Where each document lives in the UI, for the link in the email.
DOCUMENT_LINKS = {
    ApprovalDocument.QUOTATION: "/sales/quotations/{id}",
    ApprovalDocument.SALES_ORDER: "/sales/orders/{id}",
}

#: Lives on the company profile service now, beside the field it reads,
#: so every email agrees on where the CRM answers. Re-exported here
#: because this is where the rest of the code already imports it from.
from app.services.company_profile_service import app_url  # noqa: E402,F401


DOCUMENT_LABELS = {
    # What a person reads. The document type itself stays QUOTATION.
    ApprovalDocument.QUOTATION: "Proposal",
    ApprovalDocument.SALES_ORDER: "Sales order",
}


def _name(user: User | None) -> str:
    if user is None:
        return "Someone"
    return f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email


def _header_discount(row) -> float:
    """The document-level discount, as a percentage of what was sold.

    Entered either way round - a percentage or a rupee figure - so an
    amount is turned back into the percentage it represents. Zero when
    there is nothing to go on, because a discount that cannot be measured
    must not quietly read as a deep one or as none at all.
    """

    mode = str(getattr(row, "discount_mode", "") or "").upper()

    try:
        entered = float(getattr(row, "discount_input", 0) or 0)
    except (TypeError, ValueError):
        entered = 0.0

    if mode == "PERCENT":
        return max(0.0, entered)

    try:
        amount = float(getattr(row, "discount_amount", 0) or 0)
    except (TypeError, ValueError):
        amount = 0.0

    if amount <= 0:
        return 0.0

    # What the discount came off: the goods before it was taken.
    for field in ("total_amount", "taxable_amount"):
        try:
            base = float(getattr(row, field, 0) or 0)
        except (TypeError, ValueError):
            continue

        if base > 0:
            return max(0.0, min(100.0, (amount / (base + amount)) * 100.0))

    return 0.0


def _role_names(user: User) -> set[str]:
    return {role.role_name for role in user.roles}


def _basis(approval: SalesApproval) -> dict:
    """What to say an approval was raised on, for describe_chain.

    An approval raised under the advance rule records the advance on its
    steps. One raised before that did not, and is explained as the
    customer-type and discount rule it was raised under.
    """

    steps = approval.steps or []

    if steps and isinstance(steps[0], dict) and "advance_percent" in steps[0]:
        return {"advance_percent": steps[0]["advance_percent"], "by_advance": True}

    return {"advance_percent": None, "by_advance": False}


class ApprovalService:

    # ------------------------------------------------------------------
    # Raising
    # ------------------------------------------------------------------
    @staticmethod
    def open_for(document_type: str, document_id: int, db: Session) -> SalesApproval | None:
        """The approval still waiting on a decision for this document."""

        return (
            db.query(SalesApproval)
            .filter(
                SalesApproval.document_type == document_type,
                SalesApproval.document_id == document_id,
                SalesApproval.status == ApprovalStatus.PENDING,
            )
            .order_by(SalesApproval.id.desc())
            .first()
        )

    @staticmethod
    def is_approved(document_type: str, document_id: int, db: Session) -> bool:
        """Whether this document has a signature on it.

        Asked before a proposal is emailed. "Nothing is pending" is not the
        same question: a draft nobody ever sent up has nothing pending
        either, and under the rule that every proposal carries the CEO's
        signature that one must not go out.
        """

        return (
            db.query(SalesApproval.id)
            .filter(
                SalesApproval.document_type == document_type,
                SalesApproval.document_id == document_id,
                SalesApproval.status == ApprovalStatus.APPROVED,
            )
            .first()
            is not None
        )

    @staticmethod
    def approved_ids(document_type: str, document_ids: list[int], db: Session) -> set[int]:
        """Which of these documents have a signature: is_approved, for a page."""

        if not document_ids:
            return set()

        rows = db.query(SalesApproval.document_id).filter(
            SalesApproval.document_type == document_type,
            SalesApproval.document_id.in_(document_ids),
            SalesApproval.status == ApprovalStatus.APPROVED,
        )
        return {row.document_id for row in rows}

    @staticmethod
    def latest_for(document_type: str, document_id: int, db: Session) -> SalesApproval | None:
        """Where this document stands now, or None if it stands nowhere.

        Withdrawn rows are not an answer to that question. When an order
        is changed after being decided, the decision is superseded - and a
        superseded row saying APPROVED, or a withdrawn one reading as
        cancelled, was being shown as the order's current state. An order
        whose only approvals are withdrawn has no standing approval at
        all, which is the whole point of withdrawing them: it needs
        sending for approval again.

        A rejection is the same. It sends the order back to draft, so it is
        where the order stands only while the order is still a draft. An
        order resent and confirmed outright - a discount inside the
        sender's own authority needs nobody - has no standing approval,
        and its old rejection was being shown as "Not Approved" over an
        order that read Approved.
        """

        approval = (
            db.query(SalesApproval)
            .filter(
                SalesApproval.document_type == document_type,
                SalesApproval.document_id == document_id,
                SalesApproval.status != ApprovalStatus.WITHDRAWN,
            )
            .order_by(SalesApproval.id.desc())
            .first()
        )

        if (
            approval is not None
            and approval.status == ApprovalStatus.REJECTED
            and document_type == ApprovalDocument.SALES_ORDER
        ):
            from app.core.workflow_status import SalesOrderStatus
            from app.models.sales_order import SalesOrder

            order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

            if order is not None and order.status != SalesOrderStatus.DRAFT:
                return None

        return approval

    @staticmethod
    def _price_type_for_document(
        document_type: str,
        document_id: int,
        db: Session,
    ) -> str | None:
        """ECP or DTP, from the customer type on the document itself.

        Returns None when the document cannot be read, in which case the
        caller's own value stands - a lookup that fails must not stop a
        proposal going up for approval.
        """

        from app.core.approvals import price_type_for
        from app.models.quotation import Quotation
        from app.models.sales_order import SalesOrder

        model = {
            ApprovalDocument.QUOTATION: Quotation,
            ApprovalDocument.SALES_ORDER: SalesOrder,
        }.get(document_type)

        if model is None:
            return None

        try:
            row = db.query(model).filter(model.id == document_id).first()
        except Exception:  # noqa: BLE001 - never block on a lookup
            return None

        if row is None:
            return None

        return price_type_for(getattr(row, "customer_type", None))

    @staticmethod
    def advance_percent_for(
        document_type: str,
        document_id: int,
        db: Session,
    ) -> float | None:
        """The advance in a sales order's payment terms, as the order holds it.

        Read off the order itself, never from the form: who has to sign
        follows from this figure, so it cannot be something the request
        gets to say. None - an order that cannot be read, or one that does
        not state an advance - is the standard split to the chain (see
        approvals.effective_advance), not "no advance".
        """

        if document_type != ApprovalDocument.SALES_ORDER:
            return None

        from app.models.sales_order import SalesOrder

        row = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

        if row is None:
            return None

        return row.advance_percent

    @staticmethod
    def _deepest_discount(document_type: str, document_id: int, db: Session) -> float | None:
        """The largest discount given anywhere on the document.

        The bands say who owns how much discount, and a 25% cut on one
        line is a 25% discount however small that line is. The form was
        sending the blended figure - the discount as a share of the whole
        subtotal - so 10% off one of two panels arrived as 5.07%, and a
        deep cut on a cheap accessory could land in a band below the one
        that owns it, or skip the chain altogether.

        Returns None when the document cannot be read, in which case the
        caller's own figure stands.
        """

        from app.models.quotation import Quotation
        from app.models.sales_order import SalesOrder

        model = {
            ApprovalDocument.QUOTATION: Quotation,
            ApprovalDocument.SALES_ORDER: SalesOrder,
        }.get(document_type)

        if model is None:
            return None

        try:
            row = db.query(model).filter(model.id == document_id).first()
        except Exception:  # noqa: BLE001 - never block on a lookup
            return None

        if row is None:
            return None

        deepest = 0.0

        for line in (row.items or []):
            if not isinstance(line, dict):
                continue

            try:
                deepest = max(deepest, float(line.get("discount") or 0))
            except (TypeError, ValueError):
                continue

        # And the discount taken off the whole document, which the form
        # offers beside the per-line one. Reading only the lines meant a
        # 30% cut entered at the foot of the order was a discount nobody
        # had to sign for: the chain was worked out from a deepest line
        # discount of nothing.
        deepest = max(deepest, _header_discount(row))

        return deepest

    @staticmethod
    def above_list_price(document_type: str, document_id: int, db: Session) -> bool:
        """Whether any line on a sales order is sold above its list price.

        Read off the saved lines (settle_line_price only keeps the mark
        when the price really is above the list), never from the form.
        """

        if document_type != ApprovalDocument.SALES_ORDER:
            return False

        from app.models.sales_order import SalesOrder

        row = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

        if row is None:
            return False

        return any(
            isinstance(line, dict) and bool(line.get("marked_up"))
            for line in (row.items or [])
        )

    @staticmethod
    def _assert_may_raise(
        document_type: str,
        document_id: int,
        current_user: dict,
        db: Session,
    ) -> None:
        """Refuse an approval raised by somebody with no say over the document.

        A sales order: its creator, the person it is assigned to (while it is
        a draft), or somebody above its creator. A proposal: the
        same people it may be modified by (its creator, the person it is
        assigned to, and their superiors). A super admin may raise either.
        """

        if document_type == ApprovalDocument.SALES_ORDER:
            from app.models.sales_order import SalesOrder
            from app.services.sales_order_service import SalesOrderService

            order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

            if order is None:
                raise HTTPException(status_code=404, detail="Sales order not found.")

            SalesOrderService.assert_can_send_for_approval(order, current_user, db)
            return

        from app.models.quotation import Quotation
        from app.services.quotation_service import QuotationService

        quotation = db.query(Quotation).filter(Quotation.id == document_id).first()

        if quotation is None:
            raise HTTPException(status_code=404, detail="Proposal not found.")

        try:
            QuotationService.assert_can_modify(quotation, current_user, db)
        except HTTPException:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only the person who created this proposal, the person it is "
                    "assigned to, or somebody above them in the reporting line "
                    "can send it for approval."
                ),
            )

    @staticmethod
    def request(
        document_type: str,
        document_id: int,
        *,
        document_number: str | None,
        price_type: str,
        discount_percent: float,
        discount_amount: float | None,
        orc_percent: float | None,
        orc_amount: float | None,
        document_value: float | None,
        remarks: str | None,
        current_user: dict,
        db: Session,
    ) -> SalesApproval | None:
        """Send a document up for approval.

        Returns None when nothing needs approving. A proposal always needs
        it, so None only comes back for a sales order raised off one the
        CEO has already signed.
        """

        if document_type not in ApprovalDocument.ALL:
            raise HTTPException(status_code=400, detail="Unknown document type.")

        # Whose it is decides who may send it up: the person who made it, or
        # somebody above them. Checked first - an approval on a document the
        # caller has no hand in must not be started, nor say what is wrong
        # with it.
        ApprovalService._assert_may_raise(document_type, document_id, current_user, db)

        if document_type == ApprovalDocument.SALES_ORDER:
            from app.models.sales_order import SalesOrder
            from app.services.sales_order_service import assert_ready_to_send

            order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

            if order is not None:
                assert_ready_to_send(order)

                # The order value and discount an approver is shown are the
                # order's own, as the server priced it - not what the form
                # added up. The form can only add up what it can see, and a
                # figure it left out (extended cover) made the approval say
                # one value while the order it was about said another.
                if order.grand_total is not None:
                    document_value = order.grand_total

                if order.discount_amount is not None:
                    discount_amount = order.discount_amount

        # Which price list this is written against follows from who is
        # buying, so it is read off the document rather than taken from
        # the form. It used to be a dropdown beside the discount, which let
        # a dealer be sent up for approval at end customer price simply by
        # leaving the picker alone.
        derived = ApprovalService._price_type_for_document(
            document_type, document_id, db
        )

        price_type = derived or price_type

        if price_type not in PriceType.ALL:
            raise HTTPException(status_code=400, detail="Unknown price type.")

        # And the discount the chain is built from is the deepest one on
        # the document, not the blended share the form worked out. Whoever
        # owns a 25% cut owns it whether it is on every line or one.
        deepest = ApprovalService._deepest_discount(document_type, document_id, db)

        if deepest is not None:
            discount_percent = max(float(discount_percent or 0), deepest)

        sender = (
            db.query(User)
            .filter(User.id == UUID(str(current_user["user_id"])))
            .first()
        )

        # Whose order it is decides who has to sign, not who pressed the
        # button. A superior may send a subordinate's order up (see
        # _assert_may_raise); the chain is then the creator's, exactly as the
        # guard that stops the order being confirmed works it out - the
        # superior simply signs their own step when it comes to them. Were it
        # built for the superior, a CEO sending an Area Manager's order up
        # would be told it "needs no approval" and the order would still be
        # refused at Confirmed.
        requester = ApprovalService._owner_of(document_type, document_id, sender, db)

        marked_up = ApprovalService.above_list_price(document_type, document_id, db)

        # Who actually has to sign, given who is asking: the advance in the
        # order's payment terms decides it - the AVP then the CEO for an
        # order with an advance, the Founder for one with none - whatever
        # the customer type or the discount. Whoever raised the order is
        # taken off the list for the levels they already hold.
        advance = ApprovalService.advance_percent_for(document_type, document_id, db)

        chain = ApprovalService.chain_for(
            price_type, discount_percent, requester, db, document_type,
            above_list_price=marked_up,
            advance_percent=advance,
        )

        creators_chain = chain

        chain = ApprovalService.chain_if_assignee_acts(
            chain, document_type, document_id, current_user, db,
            price_type, discount_percent,
            above_list_price=marked_up,
            advance_percent=advance,
        )

        if chain is not creators_chain and sender is not None:
            # The assignee's own, longer chain is the one asked for, so the
            # request is theirs: its approvers are found up their line, and it
            # is theirs to withdraw. Left in the creator's name, a CEO's order
            # handed to an Area Manager asked the CEO to sign with nobody in
            # the CEO's line to find, and fell to a super admin.
            requester = sender

        if not chain:
            # Nobody to ask: everyone the advance names is the raiser or
            # below them, or the raiser is the Founder or a super admin. No
            # record is written, and the guard that stops an order being
            # confirmed asks the same question of the same person - so an
            # order needing nobody is simply confirmable rather than stuck
            # waiting for an approval it was never allowed to raise.
            return None

        existing = ApprovalService.open_for(document_type, document_id, db)

        if existing is not None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"This {DOCUMENT_LABELS[document_type].lower()} is already "
                    f"waiting on the {existing.steps[existing.current_step]['role']}."
                ),
            )

        approval = SalesApproval(
            document_type=document_type,
            document_id=document_id,
            document_number=document_number,
            price_type=price_type,
            discount_percent=float(discount_percent or 0),
            discount_amount=discount_amount,
            orc_percent=orc_percent,
            orc_amount=orc_amount,
            document_value=document_value,
            above_list_price=marked_up,
            status=ApprovalStatus.PENDING,
            current_step=0,
            steps=[
                {
                    "role": role,
                    "approver_id": None,
                    "approver_name": None,
                    "decision": None,
                    "remarks": None,
                    "decided_at": None,
                    # What the chain was worked out from. It stays with the
                    # approval, so it is explained by the advance it was
                    # raised on however the lists are changed afterwards.
                    "advance_percent": effective_advance(advance),
                }
                for role in chain
            ],
            requested_by=requester.id if requester else None,
            requested_by_name=_name(requester),
            remarks=(remarks or "").strip()[:2000] or None,
        )

        db.add(approval)
        db.commit()
        db.refresh(approval)

        if sender is not None and requester is not None and sender.id != requester.id:
            # Said on the order, so who actually sent it up is not lost behind
            # the name the approval is recorded under.
            from app.models.sales_order import SalesOrder
            from app.services.sales_order_service import SalesOrderService

            order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

            if order is not None:
                SalesOrderService.record_activity(
                    db,
                    order,
                    action="Sent For Approval",
                    description=f"Sent for approval by {_name(sender)} on behalf of {_name(requester)}.",
                    user_id=str(sender.id),
                )

        ApprovalService._hold_document(approval, db)
        ApprovalService._announce(approval, db, event="raised")

        return approval

    @staticmethod
    def _owner_of(document_type: str, document_id: int, sender, db: Session):
        """The person a sales order's approval is worked out for: the one who
        created it. Anything else (a proposal, an order with no creator
        recorded) is worked out for whoever sent it."""

        if document_type != ApprovalDocument.SALES_ORDER or sender is None:
            return sender

        from app.models.sales_order import SalesOrder

        order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

        if order is None or order.creator_id is None or str(order.creator_id) == str(sender.id):
            return sender

        return db.query(User).filter(User.id == order.creator_id).first() or sender

    @staticmethod
    def realign_pending(db: Session, apply: bool = True) -> list[dict]:
        """Move every sales order still waiting on an approval onto the
        advance rule, and say what happened to each.

        Run once when the advance rule goes live (apply_release_setup), so an
        order that was sent up under the customer-type and discount rule is
        not left on steps nobody asks for any more. For each one the chain is
        worked out again for the person who raised it, from the order's own
        advance:

          * a step already signed that the new chain still asks for keeps its
            signature and stays first;
          * a step not yet signed that the new chain does not ask for goes;
          * a role the new chain asks for that is not there yet is added;
          * so the order waits on the first step nobody has signed - and that
            person is written to if it is not the one it was waiting on;
          * if everything the new chain asks for is already signed, the order
            is approved and released, exactly as the last signature would have;
          * if the new chain asks for nobody (the CEO's own order, with an
            advance), the approval is withdrawn and the order released.

        A signature the new chain does not ask for is dropped from the steps
        but written, with who gave it and when, to the order's Activity
        History - nothing a person did disappears without a trace.

        ``apply=False`` changes nothing and returns the same report, to look
        before acting. A request that fails is rolled back and reported, and
        the rest carry on.
        """

        from app.core.workflow_status import SalesOrderStatus
        from app.models.sales_order import SalesOrder
        from app.services.sales_order_service import SalesOrderService

        pending = (
            db.query(SalesApproval)
            .filter(
                SalesApproval.document_type == ApprovalDocument.SALES_ORDER,
                SalesApproval.status == ApprovalStatus.PENDING,
            )
            .order_by(SalesApproval.id)
            .all()
        )

        report: list[dict] = []

        for approval in pending:
            order = db.query(SalesOrder).filter(SalesOrder.id == approval.document_id).first()
            before = [
                f"{step['role']} ({'signed' if step.get('decision') == 'APPROVED' else 'waiting'})"
                for step in (approval.steps or [])
            ]
            line = {
                "approval_id": approval.id,
                "order": getattr(order, "order_number", None) or f"#{approval.document_id}",
                "raised_by": approval.requested_by_name,
                "before": before,
            }

            if order is None:
                report.append({**line, "after": before, "outcome": "skipped: the order is gone"})
                continue

            try:
                requester = (
                    db.query(User).filter(User.id == approval.requested_by).first()
                    if approval.requested_by
                    else None
                )
                advance = order.advance_percent
                required = ApprovalService.chain_for(
                    approval.price_type,
                    approval.discount_percent,
                    requester,
                    db,
                    ApprovalDocument.SALES_ORDER,
                    above_list_price=bool(approval.above_list_price),
                    advance_percent=advance,
                )

                old_steps = [dict(step) for step in (approval.steps or [])]
                signed = {s["role"]: s for s in old_steps if s.get("decision") == "APPROVED"}
                waiting = {s["role"]: s for s in old_steps if not s.get("decision")}
                kept = [signed[role] for role in required if role in signed]
                dropped = [s for s in old_steps if s.get("decision") == "APPROVED" and s["role"] not in required]
                rest = [
                    waiting.get(role)
                    or {
                        "role": role,
                        "approver_id": None,
                        "approver_name": None,
                        "decision": None,
                        "remarks": None,
                        "decided_at": None,
                    }
                    for role in required
                    if role not in signed
                ]
                steps = [{**step, "advance_percent": effective_advance(advance)} for step in kept + rest]
                after = [
                    f"{step['role']} ({'signed' if step.get('decision') == 'APPROVED' else 'waiting'})"
                    for step in steps
                ]
                was_with = old_steps[approval.current_step]["role"] if old_steps else None

                def route(listed):
                    return [(step["role"], step.get("decision")) for step in listed]

                if route(steps) == route(old_steps):
                    # Already asking exactly what the rule asks. Only the
                    # advance it was worked out from is recorded, so it is
                    # explained by it from now on.
                    if apply:
                        approval.steps = steps
                        db.commit()

                    report.append({**line, "after": after, "outcome": "unchanged"})
                    continue

                if not required:
                    outcome = "withdrawn - needs nobody, order released"
                elif not rest:
                    outcome = "approved - everything the advance rule asks for is signed, order released"
                elif steps[len(kept)]["role"] == was_with:
                    outcome = f"still with the {was_with}; steps now {' then '.join(step['role'] for step in steps)}"
                else:
                    outcome = f"now with the {steps[len(kept)]['role']}"

                if not apply:
                    report.append({**line, "after": after, "outcome": outcome})
                    continue

                approval.steps = steps

                if not required:
                    approval.status = ApprovalStatus.WITHDRAWN
                    approval.decided_at = datetime.utcnow()
                elif not rest:
                    approval.status = ApprovalStatus.APPROVED
                    approval.decided_at = datetime.utcnow()
                    approval.current_step = len(steps) - 1
                else:
                    approval.current_step = len(kept)

                trail = (
                    "The approval was moved onto the advance payment rule "
                    f"({effective_advance(advance):g}% advance): "
                    + (", ".join(after) if after else "nobody is asked")
                    + "."
                )

                if dropped:
                    trail += " No longer asked for, but signed earlier: " + "; ".join(
                        f"{s['role']} - {s.get('approver_name') or 'unknown'} on {str(s.get('decided_at') or '')[:10]}"
                        for s in dropped
                    ) + "."

                SalesOrderService.record_activity(
                    db, order, action="Approval Re-aligned", description=trail,
                    from_status=order.status, to_status=order.status, user_id=None, commit=False,
                )
                db.commit()
                db.refresh(approval)

                # Saved. What follows - releasing the order, writing to the next
                # approver - can fail without undoing it, and must not be
                # reported as if the approval had been left as it was.
                try:
                    if approval.status in (ApprovalStatus.APPROVED, ApprovalStatus.WITHDRAWN):
                        if approval.status == ApprovalStatus.WITHDRAWN and order.status == SalesOrderStatus.PENDING_APPROVAL:
                            # Nobody to ask: released the way an order that needs
                            # nobody is on Send For Approval.
                            order.status = SalesOrderStatus.CONFIRMED
                            SalesOrderService.record_activity(
                                db, order, action="Order Approved",
                                description="The advance payment rule asks nobody to approve this, so it moves on to accounts for payment verification.",
                                from_status=SalesOrderStatus.PENDING_APPROVAL, to_status=SalesOrderStatus.CONFIRMED,
                                user_id=None, commit=True,
                            )

                            from app.services.fulfilment_notice import record_stage_change

                            record_stage_change(order, db, previous=SalesOrderStatus.PENDING_APPROVAL, actor_name=None, actor_id=None)
                        else:
                            last = next((s for s in reversed(steps) if s.get("approver_name")), None)
                            ApprovalService._apply_to_document(
                                approval, db, actor=(last or {}).get("approver_name") or "The approvers"
                            )
                            db.refresh(order)

                            if order.status != SalesOrderStatus.CONFIRMED:
                                raise RuntimeError(f"the order is still {order.status}, not released")
                            ApprovalService._announce(
                                approval, db, event="approved",
                                actor=(last or {}).get("approver_name"),
                            )
                    elif steps[approval.current_step]["role"] != was_with:
                        ApprovalService._announce(approval, db, event="raised")

                except Exception as error:  # noqa: BLE001 - reported truthfully below
                    db.rollback()
                    logger.exception("Approval %s was re-aligned but the follow-up failed", approval.id)
                    report.append({**line, "after": after, "outcome": f"FAILED after saving the new steps (the order may not have been released, or the letter not sent): {str(error)[:80]}"})
                    continue

                report.append({**line, "after": after, "outcome": outcome})
            except Exception as error:  # noqa: BLE001 - reported, and the rest carry on
                db.rollback()
                logger.exception("Could not re-align approval %s", approval.id)
                report.append({**line, "after": before, "outcome": f"FAILED - {str(error)[:90]}"})

        return report

    @staticmethod
    def _hold_document(approval: SalesApproval, db: Session) -> None:
        """Park the document at Pending Approval while the chain runs.

        Nothing should go to a client, or into fulfilment, on a discount
        nobody has signed for yet.
        """

        try:
            waiting_on = approval.steps[approval.current_step]["role"]

            if approval.document_type == ApprovalDocument.QUOTATION:
                from app.core.workflow_status import QuotationStatus
                from app.models.quotation import Quotation
                from app.services.quotation_service import QuotationService

                document = db.query(Quotation).filter(
                    Quotation.id == approval.document_id
                ).first()

                if document is None or document.status != QuotationStatus.DRAFT:
                    return

                previous = document.status
                document.status = QuotationStatus.PENDING_APPROVAL

                QuotationService.record_activity(
                    db,
                    document,
                    action="Sent For Approval",
                    description=f"Waiting on the {waiting_on}.",
                    from_status=previous,
                    to_status=document.status,
                    user_id=str(approval.requested_by) if approval.requested_by else None,
                    commit=True,
                )
                return

            from app.core.workflow_status import SalesOrderStatus
            from app.models.sales_order import SalesOrder
            from app.services.sales_order_service import SalesOrderService

            document = db.query(SalesOrder).filter(
                SalesOrder.id == approval.document_id
            ).first()

            if document is None or document.status != SalesOrderStatus.DRAFT:
                return

            previous = document.status
            document.status = SalesOrderStatus.PENDING_APPROVAL

            SalesOrderService.record_activity(
                db,
                document,
                action="Sent For Approval",
                description=f"Waiting on the {waiting_on}.",
                from_status=previous,
                to_status=document.status,
                user_id=str(approval.requested_by) if approval.requested_by else None,
                commit=True,
            )
        except Exception:  # noqa: BLE001 - the request itself already stands
            db.rollback()
            logger.exception(
                "Approval %s raised but the %s could not be held",
                approval.id,
                approval.document_type,
            )

    # ------------------------------------------------------------------
    # Deciding
    # ------------------------------------------------------------------
    @staticmethod
    def _managers_of(requester_id: str, db: Session) -> list[User]:
        """The requester's reporting line, nearest manager first."""

        users = db.query(User).filter(User.is_active.is_(True)).all()
        by_id = {str(u.id): u for u in users}
        managers = {
            str(u.id): (str(u.reports_to_id) if u.reports_to_id else None)
            for u in users
        }

        chain = HierarchyService.manager_chain(str(requester_id or ""), managers)

        return [by_id[uid] for uid in chain if uid in by_id]

    @staticmethod
    def chain_for(
        price_type: str,
        discount_percent: float,
        requester,
        db: Session,
        document_type: str | None = None,
        above_list_price: bool = False,
        advance_percent: float | None = None,
    ) -> list[str]:
        """Who must approve this, given who raised it.

        The single answer to that question. The guard that stops an order
        being confirmed asks it about the order's creator, and raising an
        approval asks it about the person raising - and if those two ever
        disagreed, an order would be refused for wanting an approval it
        was not allowed to raise.

        ``advance_percent`` is the advance in the order's payment terms, and
        it alone decides who signs (see app.core.approvals). The other
        arguments are kept for callers that pass what they know.
        """

        return chain_for_raiser(
            price_type,
            discount_percent,
            _role_names(requester) if requester is not None else set(),
            bool(getattr(requester, "is_super_admin", False)),
            db,
            document_type,
            above_list_price,
            advance_percent,
        )

    @staticmethod
    def chain_if_assignee_acts(
        chain: list[str],
        document_type: str,
        document_id: int,
        actor: dict | None,
        db: Session,
        price_type: str,
        discount_percent: float,
        above_list_price: bool = False,
        advance_percent: float | None = None,
    ) -> list[str]:
        """The chain an order must clear when the person working it is only
        its assignee, never fewer signatures than the creator's.

        The chain is worked out for the order's creator (see _owner_of). That
        is right while the creator, or somebody above them, is the one acting.
        But the assignee may work the order too, and they may rank below a
        creator whose own authority needs nobody - a Founder or CEO's order
        handed to an Area Manager. Left alone, the Area Manager could change
        the terms and confirm it on the Founder's authority. So when the
        person acting has the order only by assignment, the chain is the
        longer of the creator's and their own.

        The same question is asked when sending an order up and when
        confirming it (SalesOrderService._assert_discount_signed_off), so the
        two cannot disagree.
        """

        if document_type != ApprovalDocument.SALES_ORDER or actor is None:
            return chain

        from app.models.sales_order import SalesOrder
        from app.services.sales_order_service import SalesOrderService

        order = db.query(SalesOrder).filter(SalesOrder.id == document_id).first()

        if order is None or not SalesOrderService.acts_as_assignee(order, actor, db):
            return chain

        person = db.query(User).filter(User.id == UUID(str(actor["user_id"]))).first()

        theirs = ApprovalService.chain_for(
            price_type, discount_percent, person, db, document_type,
            above_list_price=above_list_price,
            advance_percent=advance_percent,
        )

        return theirs if len(theirs) > len(chain) else chain

    @staticmethod
    def _above_requester(chain: list[str], requester, db: Session) -> list[str]:
        """The part of the chain that is actually above the person asking.

        The chain is built junior first - AVP, then CEO, then the founder
        - so it is already a ladder. Somebody standing on one of its rungs
        owns every rung at or below them: the bands exist to say who may
        give how much away, and an AVP giving 5% is the AVP's decision.

        Asking anyway was worse than redundant. Nobody in an AVP's own
        reporting line holds AVP, so the step fell through to "everyone
        with the role" and the request went to all four AVPs at once,
        the requester among them, for any of them to sign.

        The founder is the exception, and stays on whoever raised it.
        Every sales order is committed by them; a super admin raising one
        does not sign it off by raising it. Only the founder's own order
        has nobody left to ask.
        """

        if requester is None:
            return chain

        held = _role_names(requester)

        # The founder stands above the whole ladder, so their own order
        # has nobody left to ask - including themselves.
        if FOUNDER in held:
            return []

        # A super admin stands outside the sales line rather than above
        # the business: the bands below are theirs, the commitment is
        # still the founder's to make.
        if getattr(requester, "is_super_admin", False):
            return [FOUNDER] if FOUNDER in chain else []

        # Otherwise walk the ladder from the top down: the highest rung
        # they hold is already their own authority, and everything below
        # it with them. The founder's rung is never theirs to take.
        remaining = chain

        for index in range(len(chain) - 1, -1, -1):
            if chain[index] == FOUNDER:
                continue

            if chain[index] in held:
                remaining = chain[index + 1:]
                break

        if FOUNDER in chain and FOUNDER not in remaining:
            remaining = remaining + [FOUNDER]

        return remaining

    @staticmethod
    def approvers_for_step(approval: SalesApproval, db: Session) -> list[User]:
        """Who this step is actually waiting on.

        The request goes to the requester's *own* manager holding that
        role - an Area Manager's discount is their AVP's to approve, not
        another region's.

        Where nobody in that line holds it, look for holders of that role
        in the organization (preferring the requester's company).
        An approval step for an AVP or CEO is never handed to the Founder.
        Failing that, it falls back to a super admin.
        """

        if approval.status != ApprovalStatus.PENDING or not approval.steps:
            return []

        role = approval.steps[approval.current_step]["role"]
        managers = [
            manager
            for manager in ApprovalService._managers_of(approval.requested_by, db)
            if str(manager.id) != str(approval.requested_by)
        ]

        in_line = [
            manager for manager in managers if role in _role_names(manager)
        ]

        if in_line:
            return in_line[:1]

        # Nobody in that manager line holds it.
        # Find active users with that role in the DB:
        holders = [
            user
            for user in db.query(User)
            .filter(User.is_active.is_(True))
            .order_by(User.created_at, User.id)
            .all()
            if role in _role_names(user)
            and str(user.id) != str(approval.requested_by)
        ]

        if holders:
            # If the requester belongs to a company, prefer an approver in the same company
            requester = (
                db.query(User).filter(User.id == approval.requested_by).first()
                if approval.requested_by
                else None
            )
            if requester and hasattr(requester, "companies") and requester.companies:
                req_comp_ids = {c.id for c in requester.companies}
                same_company = [
                    u for u in holders
                    if any(c.id in req_comp_ids for c in (getattr(u, "companies", []) or []))
                ]
                if same_company:
                    return same_company[:1]

            return holders[:1]

        # If absolutely nobody in the entire company holds this role,
        # escalate to super admin so the deal is not blocked forever:
        super_admins = (
            db.query(User)
            .filter(
                User.is_super_admin.is_(True),
                User.is_active.is_(True),
                User.id != approval.requested_by,
            )
            .all()
        )
        return super_admins[:1]

    @staticmethod
    def can_decide(approval: SalesApproval, user: User, db: Session) -> bool:
        """Whether this user is the one the current step is waiting on.

        A super admin stands in for the founder, and can also unblock a
        step nobody else holds - otherwise a missing AVP would freeze
        every deal in the region.
        """

        if approval.status != ApprovalStatus.PENDING:
            return False

        if user.is_super_admin:
            return True

        # The user MUST hold the role required by the current step
        step_role = approval.steps[approval.current_step]["role"]
        if step_role not in _role_names(user):
            return False

        return any(
            str(approver.id) == str(user.id)
            for approver in ApprovalService.approvers_for_step(approval, db)
        )

    @staticmethod
    def validate_link(
        approval_id: int,
        user_id: str,
        step: int,
        db: Session,
    ) -> tuple[SalesApproval, User]:
        """Verify that this step is still pending and waiting on this user.

        Raises HTTPException if the link cannot be used, without mutating state.
        """

        approval = (
            db.query(SalesApproval).filter(SalesApproval.id == approval_id).first()
        )

        if approval is None:
            raise HTTPException(status_code=404, detail="That request no longer exists.")

        if approval.status != ApprovalStatus.PENDING:
            raise HTTPException(
                status_code=409,
                detail=f"It has already been {approval.status.lower()}.",
            )

        if approval.current_step != step:
            raise HTTPException(
                status_code=409,
                detail=(
                    "That link was for an earlier step, which has already "
                    "been decided."
                ),
            )

        user = db.query(User).filter(User.id == user_id).first()

        if user is None or not user.is_active:
            raise HTTPException(
                status_code=403,
                detail="That account is no longer active.",
            )

        # The link does not widen who may decide. Whoever it was issued
        # to still has to be one of the people this step is waiting on.
        allowed = {
            str(u.id) for u in ApprovalService.approvers_for_step(approval, db)
        }

        if str(user.id) not in allowed:
            raise HTTPException(
                status_code=403,
                detail="This step is not waiting on you.",
            )

        # Deciding in one click is for the people the chain actually
        # names - the AVP, the CEO, the founder. Somebody who is only on
        # this step because the reporting line had a gap and it fell back
        # to the super admins can still decide it, in the CRM, where they
        # are signed in and can see what they are signing.
        step_role = approval.steps[approval.current_step]["role"]

        if step_role not in _role_names(user):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"One-click approval is for the {step_role}. Open the "
                    "CRM to decide this one."
                ),
            )

        return approval, user

    @staticmethod
    def decide_by_link(
        approval_id: int,
        user_id: str,
        step: int,
        approve: bool,
        db: Session,
    ) -> SalesApproval:
        """Decide from the email link, with the link standing in for a login.

        Everything the token claims is checked against the database
        before anything happens, because the token says what it was
        issued for and the database says what is actually true now.

        The step matters most. A link is issued for one step; once that
        step has been decided the approval has moved on, so the link is
        spent. That is what stops a forwarded mail being a second
        signature, and what stops the AVP's link being used after it has
        reached the CEO.
        """

        approval, user = ApprovalService.validate_link(approval_id, user_id, step, db)

        return ApprovalService.decide(
            approval_id,
            approve,
            "Decided from the approval email.",
            {"user_id": str(user.id), "is_super_admin": user.is_super_admin},
            db,
        )

    @staticmethod
    def decide(
        approval_id: int,
        approve: bool,
        remarks: str | None,
        current_user: dict,
        db: Session,
    ) -> SalesApproval:
        # Locked while it is decided, so an edit that withdraws it at the
        # same moment cannot be written over by an approval of what the
        # approver is no longer looking at.
        approval = (
            db.query(SalesApproval)
            .filter(SalesApproval.id == approval_id)
            .with_for_update()
            .first()
        )

        if approval is None:
            raise HTTPException(status_code=404, detail="Approval request not found.")

        if approval.status != ApprovalStatus.PENDING:
            raise HTTPException(
                status_code=400,
                detail=f"This request was already {approval.status.lower()}.",
            )

        user = db.query(User).filter(User.id == UUID(str(current_user["user_id"]))).first()

        if user is None:
            raise HTTPException(status_code=401, detail="User not found.")

        if not ApprovalService.can_decide(approval, user, db):
            waiting_on = approval.steps[approval.current_step]["role"]
            raise HTTPException(
                status_code=403,
                detail=f"This request is waiting on the {waiting_on}.",
            )

        # SQLAlchemy does not see a mutated JSON list, so the column is
        # reassigned rather than edited in place.
        steps = [dict(step) for step in approval.steps]
        steps[approval.current_step].update({
            "approver_id": str(user.id),
            "approver_name": _name(user),
            "decision": "APPROVED" if approve else "REJECTED",
            "remarks": (remarks or "").strip() or None,
            "decided_at": datetime.utcnow().isoformat(),
        })
        approval.steps = steps

        if not approve:
            approval.status = ApprovalStatus.REJECTED
            approval.decided_at = datetime.utcnow()
        elif approval.current_step + 1 >= len(steps):
            approval.status = ApprovalStatus.APPROVED
            approval.decided_at = datetime.utcnow()
        else:
            approval.current_step += 1

        db.commit()
        db.refresh(approval)

        ApprovalService._apply_to_document(approval, db, actor=_name(user))

        ApprovalService._announce(
            approval,
            db,
            event="approved" if approve else "rejected",
            actor=_name(user),
        )

        return approval

    @staticmethod
    def _apply_to_document(approval: SalesApproval, db: Session, actor: str) -> None:
        """Move the document once the chain has finished with it.

        Full approval releases it: a quotation goes back to Draft cleared
        to send, a sales order is Confirmed and enters fulfilment. A
        rejection hands both back to Draft to be reworked. A step that is
        merely passed upwards leaves the document where it is.

        Never allowed to break the decision - a document that cannot be
        moved is logged, and the approval record still says what happened.
        """

        if approval.status not in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED):
            return

        approved = approval.status == ApprovalStatus.APPROVED

        try:
            if approval.document_type == ApprovalDocument.QUOTATION:
                from app.core.workflow_status import QuotationStatus
                from app.models.quotation import Quotation
                from app.services.quotation_service import QuotationService

                document = db.query(Quotation).filter(
                    Quotation.id == approval.document_id
                ).first()

                if document is None or document.status != QuotationStatus.PENDING_APPROVAL:
                    return

                previous = document.status
                document.status = QuotationStatus.DRAFT

                QuotationService.record_activity(
                    db,
                    document,
                    action="Discount Approved" if approved else "Discount Rejected",
                    description=(
                        f"{actor} approved the discount. Ready to send."
                        if approved
                        else f"{actor} rejected the discount. Back to draft."
                    ),
                    from_status=previous,
                    to_status=document.status,
                    user_id=None,
                    commit=True,
                )
                return

            from app.core.workflow_status import SalesOrderStatus
            from app.models.sales_order import SalesOrder
            from app.services.sales_order_service import SalesOrderService

            document = db.query(SalesOrder).filter(
                SalesOrder.id == approval.document_id
            ).first()

            if document is None or document.status != SalesOrderStatus.PENDING_APPROVAL:
                return

            previous = document.status
            document.status = (
                SalesOrderStatus.CONFIRMED if approved else SalesOrderStatus.DRAFT
            )

            SalesOrderService.record_activity(
                db,
                document,
                action="Order Approved" if approved else "Approval Rejected",
                description=(
                    f"{actor} approved the order. It moves on to accounts for "
                    "payment verification."
                    if approved
                    else f"{actor} rejected the order. Back to draft."
                ),
                from_status=previous,
                to_status=document.status,
                user_id=None,
                commit=True,
            )

            if approved:
                # Confirmed by the chain is still Confirmed: the business
                # coordinator's desk is told, exactly as when an order that
                # needs nobody is confirmed from the status endpoint. The
                # order used to reach their desk unannounced, and now that
                # nearly every order is signed first, most would have.
                try:
                    from app.services.fulfilment_notice import record_stage_change

                    record_stage_change(
                        document, db, previous=previous, actor_name=actor, actor_id=None
                    )
                except Exception:  # noqa: BLE001 - the approval stands; the letter is logged
                    logger.exception(
                        "Order %s was approved but its desk could not be told",
                        approval.document_id,
                    )
        except Exception:  # noqa: BLE001 - the decision itself already stands
            db.rollback()
            logger.exception(
                "Approval %s decided but the %s could not be moved",
                approval.id,
                approval.document_type,
            )

    @staticmethod
    def withdraw(approval_id: int, current_user: dict, db: Session) -> SalesApproval:
        """Pull a request back - the requester's own, or a super admin's call."""

        approval = db.query(SalesApproval).filter(SalesApproval.id == approval_id).first()

        if approval is None:
            raise HTTPException(status_code=404, detail="Approval request not found.")

        if approval.status != ApprovalStatus.PENDING:
            raise HTTPException(status_code=400, detail="Only a pending request can be withdrawn.")

        is_requester = str(approval.requested_by or "") == str(current_user.get("user_id"))

        if not is_requester and not current_user.get("is_super_admin"):
            raise HTTPException(
                status_code=403,
                detail="Only the person who raised this request can withdraw it.",
            )

        approval.status = ApprovalStatus.WITHDRAWN
        approval.decided_at = datetime.utcnow()
        db.commit()
        db.refresh(approval)

        return approval

    # ------------------------------------------------------------------
    # Queues
    # ------------------------------------------------------------------
    @staticmethod
    def waiting_on(current_user: dict, db: Session) -> list[SalesApproval]:
        """Requests this user is the one holding up."""

        user = db.query(User).filter(User.id == UUID(str(current_user["user_id"]))).first()

        if user is None:
            return []

        pending = (
            db.query(SalesApproval)
            .filter(SalesApproval.status == ApprovalStatus.PENDING)
            .order_by(SalesApproval.requested_at.asc())
            .all()
        )

        return [a for a in pending if ApprovalService.can_decide(a, user, db)]

    @staticmethod
    def is_approver_of(
        document_type: str,
        document_id: int,
        current_user: dict,
        db: Session,
    ) -> bool:
        """Whether this user has been asked to decide on this document.

        Being asked to approve something is being entitled to read it. The
        founder was getting an order in their pending list and a refusal
        when they opened it, because the order had been raised by somebody
        outside their reporting line - so the one person who could move it
        on was the one person who could not see it.

        Asked through can_decide, the same question the pending list asks,
        so "it is waiting on me" and "I may open it" cannot drift apart.
        """

        user = db.query(User).filter(
            User.id == UUID(str(current_user.get("user_id")))
        ).first()

        if user is None:
            return False

        standing = (
            db.query(SalesApproval)
            .filter(
                SalesApproval.document_type == document_type,
                SalesApproval.document_id == document_id,
                SalesApproval.status != ApprovalStatus.WITHDRAWN,
            )
            .order_by(SalesApproval.id.desc())
            .all()
        )

        for approval in standing:
            if ApprovalService.can_decide(approval, user, db):
                return True

            # Somebody who has already decided a step keeps being able to
            # open what they signed. A decision you cannot look up again
            # is one you cannot answer a question about.
            if any(
                step.get("approver_id")
                and str(step["approver_id"]) == str(user.id)
                for step in (approval.steps or [])
            ):
                return True

        return False

    @staticmethod
    def raised_by_team(current_user: dict, db: Session) -> list[SalesApproval]:
        """Every request from someone this user can see, decided or not."""

        visible = HierarchyService.visible_user_ids(current_user, db)

        query = db.query(SalesApproval)

        if visible is not None:
            query = query.filter(
                SalesApproval.requested_by.in_([UUID(uid) for uid in visible])
            )

        return query.order_by(SalesApproval.id.desc()).all()

    # ------------------------------------------------------------------
    # Telling people
    # ------------------------------------------------------------------
    @staticmethod
    def _chain_emails(
        approval: SalesApproval,
        db: Session,
        event: str | None = None,
    ) -> tuple[list[str], list[str]]:
        """Who to write to: the single active approver, strictly without spam.

        - While pending:
          The ONLY recipient (To) is the approver holding up the current step.
          No CCs are sent, so other managers (AVP, CEO, Founder) and
          future approvers do not receive emails prematurely.
        - When fully approved or rejected:
          The requester is notified directly (To) with no CC.
        """

        requester = (
            db.query(User)
            .filter(User.id == approval.requested_by)
            .first()
            if approval.requested_by
            else None
        )
        requester_email = requester.email.strip() if (requester and requester.email) else None

        # Fully approved or rejected: requester is in To, no CC
        if approval.status in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED) or event == "rejected":
            to = [requester_email] if requester_email else []
            return list(dict.fromkeys(to)), []

        # Pending approval step:
        # To: ONLY the single active approver for this step
        approvers = ApprovalService.approvers_for_step(approval, db)
        to = [
            approver.email.strip()
            for approver in approvers[:1]
            if (approver.email or "").strip()
        ]

        if not to:
            # The one person this step waits on has no address on file, or
            # nobody holds the role at all. A super admin can decide any
            # step (see can_decide), so the ask goes to the first of them
            # who can be written to rather than to nobody. Never to the
            # rest of the line: that is the broadcast this exists to avoid.
            to = ApprovalService._super_admin_address(approval, db)

        # No CC on pending asks: we only write to the one person who needs to act.
        return list(dict.fromkeys(to)), []

    @staticmethod
    def _super_admin_address(approval: SalesApproval, db: Session) -> list[str]:
        """The first active super admin with an address, as a one-item list.

        The last resort for an ask whose approver cannot be written to. The
        requester is left out, as in approvers_for_step: nobody is asked to
        sign what they raised themselves.
        """

        admins = (
            db.query(User)
            .filter(
                User.is_super_admin.is_(True),
                User.is_active.is_(True),
                User.id != approval.requested_by,
            )
            .order_by(User.created_at, User.id)
            .all()
        )

        for admin in admins:
            if (admin.email or "").strip():
                return [admin.email.strip()]

        return []

    @staticmethod
    def _announce(
        approval: SalesApproval,
        db: Session,
        event: str,
        actor: str | None = None,
    ) -> None:
        """Email the person this step is waiting on, or tell the requester
        how it was decided.

        Never allowed to break the decision it is reporting - a mail
        server that is down must not stop a deal being approved.
        """

        try:
            label = DOCUMENT_LABELS.get(approval.document_type, "Document")
            reference = approval.document_number or f"#{approval.document_id}"
            link = DOCUMENT_LINKS.get(approval.document_type, "").format(
                id=approval.document_id
            )

            to, cc = ApprovalService._chain_emails(approval, db, event=event)

            if not to and not cc:
                # Nobody who should read this has an address, so nothing goes
                # - mail or bell - exactly as it always did. Said in the log,
                # not skipped quietly: an approval waiting on a person who is
                # never told is the thing to find out about.
                logger.warning(
                    "No email or in-app notification sent for approval %s "
                    "(%s %s, event %s): nobody to write to has an address on "
                    "file.",
                    approval.id,
                    approval.document_type,
                    approval.document_id,
                    event,
                )
                return

            if event == "raised":
                waiting_on = approval.steps[approval.current_step]["role"]
                subject = f"Approval needed - {label} {reference}"
                greeting = f"Dear {waiting_on},"
                heading = f"{label} {reference} needs your approval"
                paragraphs = [
                    f"{approval.requested_by_name} has raised {label.lower()} "
                    f"{reference} and it is now with you to approve.",
                    describe_chain(
                        approval.price_type,
                        approval.discount_percent,
                        db,
                        approval.document_type,
                        [step["role"] for step in (approval.steps or [])],
                        approval.requested_by_name,
                        bool(approval.above_list_price),
                        **_basis(approval),
                    ),
                ]
                note = None
                signed_by = approval.requested_by_name
            elif event == "approved" and approval.status == ApprovalStatus.APPROVED:
                subject = f"Approved - {label} {reference}"
                greeting = f"Dear {approval.requested_by_name},"
                heading = f"{label} {reference} is fully approved"
                paragraphs = [
                    f"{actor} has given the final approval. You can go ahead "
                    + (
                        "and send this proposal to the client."
                        if approval.document_type == ApprovalDocument.QUOTATION
                        else "and move this order into fulfilment."
                    ),
                ]
                note = None
                signed_by = actor
            elif event == "approved":
                waiting_on = approval.steps[approval.current_step]["role"]
                subject = f"Approval needed - {label} {reference}"
                greeting = f"Dear {waiting_on},"
                heading = f"{label} {reference} now needs your approval"
                paragraphs = [
                    f"{actor} has approved this, and it has come up to you.",
                    describe_chain(
                        approval.price_type,
                        approval.discount_percent,
                        db,
                        approval.document_type,
                        [step["role"] for step in (approval.steps or [])],
                        approval.requested_by_name,
                        bool(approval.above_list_price),
                        **_basis(approval),
                    ),
                ]
                note = None
                signed_by = actor
            else:
                subject = f"Not approved - {label} {reference}"
                greeting = f"Dear {approval.requested_by_name},"
                heading = f"{label} {reference} was not approved"
                paragraphs = [
                    f"{actor} has declined this. It has gone back to draft so "
                    "the pricing can be reworked and raised again.",
                ]
                note = None
                signed_by = actor

            facts: list[tuple[str, str]] = [
                (f"{label} No.", reference),
                ("Raised by", approval.requested_by_name or "-"),
            ]

            if approval.document_value:
                facts.append(("Order value", inr(approval.document_value)))
            if approval.discount_amount:
                facts.append((
                    "Discount",
                    f"{round(float(approval.discount_percent or 0), 2):g}% ({inr(approval.discount_amount)})",
                ))
            if approval.orc_amount:
                facts.append((
                    "ORC",
                    f"{float(approval.orc_percent or 0):g}% ({inr(approval.orc_amount)})",
                ))
            if approval.price_type == PriceType.DP:
                facts.append(("Price type", "Dealer price (transfer price)"))
            if approval.remarks:
                facts.append(("Remarks", approval.remarks))

            # Where it has got to, so nobody has to open the CRM to find out.
            trail = " -> ".join(
                f"{step['role']}"
                + (
                    f" ({step['decision'].title()})"
                    if step.get("decision")
                    else " (pending)"
                )
                for step in approval.steps
            )
            facts.append(("Approval chain", trail))

            # Unauthenticated one-click decision links are disabled:
            # Users must log in to the CRM before making an approval decision.
            decisions = None

            action_label = (
                f"Review & Approve {label} {reference}"
                if approval.status == ApprovalStatus.PENDING
                else f"Open {label.lower()} {reference}"
            )

            letter = EmailLetter(
                db,
                heading=heading,
                greeting=greeting,
                paragraphs=paragraphs,
                facts=facts,
                decisions=None,
                action=(action_label, app_url(link, db)) if link else None,
                note=note,
                sign_off_name=signed_by,
            )

            ApprovalService._notify_in_app(
                approval, db, heading=heading, link=link, actor=signed_by
            )

            EmailService.send(
                to=to or cc,
                subject=subject,
                text_body=letter.text(),
                html_body=letter.html(),
                cc=cc if to else [],
                attachments=ApprovalService._order_pdf(approval, event, db),
            )
        except Exception:  # noqa: BLE001 - never block the decision
            logger.exception(
                "Could not send approval mail for %s %s",
                approval.document_type,
                approval.document_id,
            )


    @staticmethod
    def _order_pdf(approval: SalesApproval, event: str, db: Session) -> list[dict] | None:
        """The sales order itself, attached to the mail asking for approval.

        Only for a sales order, and only on the ask - raised, or passed up
        to the next approver - so each approver has the whole order in
        hand. The decision notices go without it. A PDF that cannot be
        drawn leaves the mail as it was.

        The copy asked of the CEO or of the Founder also says what the shelf
        holds; every other step's copy goes without stock.
        """

        if approval.document_type != ApprovalDocument.SALES_ORDER:
            return None

        if event not in ("raised", "approved") or approval.status != ApprovalStatus.PENDING:
            return None

        try:
            from app.services.sales_order_pdf_service import sales_order_attachment
            from app.services.stock_visibility_service import approval_step_sees_stock

            return sales_order_attachment(
                approval.document_id,
                db,
                include_stock=approval_step_sees_stock(approval),
            )
        except Exception:  # noqa: BLE001 - the mail still goes without it
            logger.exception("Could not attach the sales order to approval %s", approval.id)
            return None

    @staticmethod
    def _notify_in_app(
        approval: SalesApproval,
        db: Session,
        *,
        heading: str,
        link: str,
        actor: str | None,
    ) -> None:
        """Ring the bell for the people this concerns.

        Pending goes to whoever is holding it up; a decision goes back to
        the person who raised it and their managers, so the outcome lands
        with the people waiting on it rather than only in an inbox.
        """

        module = (
            "quotation"
            if approval.document_type == ApprovalDocument.QUOTATION
            else "sales_order"
        )

        if approval.status == ApprovalStatus.PENDING:
            recipients = [
                approver.id
                for approver in ApprovalService.approvers_for_step(approval, db)
            ]
            action = "Approval Needed"
        else:
            recipients = [approval.requested_by] if approval.requested_by else []
            recipients += [
                manager.id
                for manager in ApprovalService._managers_of(approval.requested_by, db)
            ]
            action = (
                "Approved"
                if approval.status == ApprovalStatus.APPROVED
                else "Not Approved"
            )

        notify_users(
            db,
            recipients,
            module=module,
            entity_id=approval.document_id,
            action=action,
            message=heading,
            link=link or None,
            actor_name=actor,
        )


def serialize_approval(approval: SalesApproval, db=None) -> dict:
    waiting_on = (
        approval.steps[approval.current_step]["role"]
        if approval.status == ApprovalStatus.PENDING and approval.steps
        else None
    )

    return {
        "id": approval.id,
        "document_type": approval.document_type,
        "document_id": approval.document_id,
        "document_number": approval.document_number,
        "price_type": approval.price_type,
        "discount_percent": approval.discount_percent,
        "discount_amount": approval.discount_amount,
        "orc_percent": approval.orc_percent,
        "orc_amount": approval.orc_amount,
        "document_value": approval.document_value,
        "status": approval.status,
        "current_step": approval.current_step,
        "waiting_on": waiting_on,
        "steps": approval.steps or [],
        "requested_by": str(approval.requested_by) if approval.requested_by else None,
        "requested_by_name": approval.requested_by_name,
        "requested_at": iso(approval.requested_at) if approval.requested_at else None,
        "decided_at": iso(approval.decided_at) if approval.decided_at else None,
        "remarks": approval.remarks,
        # Described from the request's own steps, so the sentence always
        # names the people on the chips beside it. Recomputing the chain
        # in general said "it goes to the AVP" on an order the AVP had
        # raised and the CEO was holding.
        "reason": describe_chain(
            approval.price_type,
            approval.discount_percent,
            db,
            approval.document_type,
            [step["role"] for step in (approval.steps or [])],
            approval.requested_by_name,
            bool(approval.above_list_price),
            **_basis(approval),
        ),
        "above_list_price": bool(approval.above_list_price),
    }
