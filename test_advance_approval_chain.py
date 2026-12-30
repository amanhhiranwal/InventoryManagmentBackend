"""Who signs a sales order follows from its advance payment, and from nothing else.

  * an advance of more than 0%: the AVP, then the CEO. The Founder is not asked;
  * no advance (0%): the Founder, directly.

Whatever the customer type, however deep the discount, and whether or not a
line is sold above its list price. It replaced a rule that sent every order
that was not an End Customer's to the Founder alone, and read the discount
(and a marked-up line) to decide who else had to sign.

Whoever raised the order is taken off the list for what they already own: an
AVP's own order goes to the CEO alone, the CEO's own order with an advance
needs nobody, the Founder's and a super admin's need nobody.

The two lists of approvers are kept in a setting, edited on Masters > Sales
Order Approval by whoever holds sales_approval.manage. The last sections
check that orders already waiting for approval are moved onto the rule when it
goes live, that a change is followed, that a bad one is refused whole, that a bad
stored value is said and not swallowed, that an approval already raised keeps
its steps and its explanation, and that the permission is enforced.

The first half asks the rule directly. The second raises real approvals
through ApprovalService, decides them, runs the guard that stops an order
being confirmed and edits an approved order's advance - all on a throwaway
in-memory database with the mailer replaced, so the office database is never
touched, nothing needs cleaning up and no mail can leave.

Run with:
    docker exec -w /app backend_app python test_advance_approval_chain.py
"""

import sys
from types import SimpleNamespace
from unittest.mock import patch

from datetime import datetime

from fastapi import HTTPException

from app.core.approvals import (
    FOUNDER,
    PriceType,
    approval_chain,
    chain_for_raiser,
    describe_chain,
    effective_advance,
)
from app.core.workflow_status import SalesOrderStatus
from app.models.approval import ApprovalStatus, SalesApproval
from app.models.sales_order import SalesOrder
from app.core.approvals import APPROVAL_RULES_SETTING, MAX_APPROVERS, approval_rules
from app.middleware.permission_middleware import require_permission
from app.models.app_setting import AppSetting
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.routes.approval import RulesRequest, get_rules, save_rules
from app.services import approval_rules_service, sales_order_service
from app.services.approval_service import ApprovalService, serialize_approval
from app.services.email_service import EmailService
from app.services.menu_service import DEFAULT_MENUS_DATA as DEFAULT_MENUS, REKEYED_DEFAULT_CHILDREN
from app.services.sales_order_service import SalesOrderService
from test_email_recipients import World, as_user, tapped

FAILURES: list[str] = []

SALES_ORDER = "SALES_ORDER"

#: Raiser -> the roles they hold. A super admin holds none and is flagged.
RAISERS = {
    "Area Manager": ({"Area Manager"}, False),
    "Zonal Head": ({"Zonal Head"}, False),
    "AVP": ({"AVP"}, False),
    "CEO": ({"CEO"}, False),
    "Founder": ({"Founder"}, False),
    "super admin": (set(), True),
    "no role": (set(), False),
}

#: What an advance of more than 0% asks of each raiser, and what none asks.
WITH_ADVANCE = {
    "Area Manager": ["AVP", "CEO"],
    "Zonal Head": ["AVP", "CEO"],
    "AVP": ["CEO"],
    "CEO": [],
    "Founder": [],
    "super admin": [],
    "no role": ["AVP", "CEO"],
}
WITHOUT_ADVANCE = {
    "Area Manager": [FOUNDER],
    "Zonal Head": [FOUNDER],
    "AVP": [FOUNDER],
    "CEO": [FOUNDER],
    "Founder": [],
    "super admin": [],
    "no role": [FOUNDER],
}

#: Everything the old rule read, in every combination. None of it may matter.
DISCOUNTS = (0.0, 8.0, 15.0, 25.0, 100.0)
PRICE_TYPES = (PriceType.ECP, PriceType.DP)
MARKED_UP = (False, True)


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


def chain(raiser, advance, *, price_type=PriceType.ECP, discount=0.0, marked_up=False):
    roles, is_super_admin = RAISERS[raiser]

    return chain_for_raiser(
        price_type, discount, roles, is_super_admin, None, SALES_ORDER,
        above_list_price=marked_up, advance_percent=advance,
    )


# ----------------------------------------------------------------------
# 1. The rule
# ----------------------------------------------------------------------
def the_advance_decides() -> None:
    banner("1. The advance decides; the customer type, the discount and a marked-up line do not")

    for advance in (30.0, 0.01, 50.0, 100.0, None):
        for raiser, expected in WITH_ADVANCE.items():
            wrong = [
                (price_type, discount, marked_up, got)
                for price_type in PRICE_TYPES
                for discount in DISCOUNTS
                for marked_up in MARKED_UP
                if (got := chain(raiser, advance, price_type=price_type, discount=discount, marked_up=marked_up)) != expected
            ]
            label = "no advance stated (the standard split)" if advance is None else f"{advance:g}% advance"
            check(f"{raiser}, {label}: {expected or 'nobody'}, in all 20 price / discount / marked-up cases", not wrong, str(wrong[:2]))

    for advance in (0.0, -5.0):
        for raiser, expected in WITHOUT_ADVANCE.items():
            wrong = [
                (price_type, discount, marked_up, got)
                for price_type in PRICE_TYPES
                for discount in DISCOUNTS
                for marked_up in MARKED_UP
                if (got := chain(raiser, advance, price_type=price_type, discount=discount, marked_up=marked_up)) != expected
            ]
            check(f"{raiser}, {advance:g}% advance: {expected or 'nobody'}, in all 20 cases", not wrong, str(wrong[:2]))

    check("the Founder is never asked when there is an advance",
          all(FOUNDER not in chain(r, 30.0) for r in RAISERS))
    check("the AVP and the CEO are never asked when there is none",
          all(not {"AVP", "CEO"} & set(chain(r, 0.0)) for r in RAISERS))

    check("a proposal is never signed, whatever the advance",
          chain_for_raiser(PriceType.ECP, 0.0, {"Area Manager"}, False, None, "QUOTATION", advance_percent=0.0) == []
          and chain_for_raiser(PriceType.ECP, 0.0, {"Area Manager"}, False, None, "QUOTATION", advance_percent=50.0) == [])

    check("an order that does not say is on the standard split, not on no advance",
          effective_advance(None) == 30.0 and effective_advance(0.0) == 0.0 and effective_advance(70.0) == 70.0)

    check("the general question: an advance means AVP then CEO",
          approval_chain(PriceType.DP, 40.0, None, SALES_ORDER, 30.0) == ["AVP", "CEO"])
    check("the general question: no advance means the Founder",
          approval_chain(PriceType.ECP, 0.0, None, SALES_ORDER, 0.0) == [FOUNDER])
    check("the general question for a proposal: nobody", approval_chain(PriceType.ECP, 0.0, None, "QUOTATION", 0.0) == [])


# ----------------------------------------------------------------------
# 2. The reason given
# ----------------------------------------------------------------------
def the_reason_says_so() -> None:
    banner("2. The reason says what actually decided it")

    text = describe_chain(PriceType.DP, 25.0, None, SALES_ORDER, ["AVP", "CEO"], "Amit", True, advance_percent=30.0)
    check("an advance: names the advance and who signs", "30% advance" in text and "AVP, then the CEO" in text, text)
    check("and does not blame the customer type, the discount or the list price",
          not any(word in text.lower() for word in ("dealer", "discount", "list price", "founder")), text)

    text = describe_chain(PriceType.ECP, 0.0, None, SALES_ORDER, [FOUNDER], "Amit", False, advance_percent=0.0)
    check("no advance: says so and sends it to the Founder", "No advance" in text and "Founder" in text, text)

    text = describe_chain(PriceType.ECP, 0.0, None, SALES_ORDER, ["CEO"], "Meera", False, advance_percent=30.0)
    check("an AVP's own order: only the CEO is named", "goes to the CEO" in text and "AVP" not in text, text)

    text = describe_chain(PriceType.ECP, 0.0, None, SALES_ORDER, [], "Arjun", False, advance_percent=30.0)
    check("nobody to ask: says it is their own authority", "needs no approval" in text and "Arjun's own authority" in text, text)

    text = describe_chain(PriceType.ECP, 0.0, None, "QUOTATION", [], None, False, advance_percent=30.0)
    check("a proposal: not signed off", "not signed off" in text, text)

    # Approvals raised under the old rule keep their steps, and read as they did.
    legacy = describe_chain(PriceType.DP, 0.0, None, SALES_ORDER, [FOUNDER], "Sidhartha", False, by_advance=False)
    check("an old dealer approval (Founder alone) is still the dealer rule's", "founder's call" in legacy, legacy)

    legacy = describe_chain(PriceType.DP, 0.0, None, SALES_ORDER, ["CEO", FOUNDER], "Lucky", True, by_advance=False)
    check("an old marked-up approval is still described as the marked-up order it was",
          "above its list price" in legacy and "CEO" in legacy, legacy)

    legacy = describe_chain(PriceType.ECP, 18.0, None, SALES_ORDER, ["AVP", "CEO", FOUNDER], "Amit", False, by_advance=False)
    check("an old discount approval (AVP, CEO, Founder) is still described by its discount", "18% is past" in legacy, legacy)

    # Through a stored approval: one raised before the advance rule has steps with no advance on them.
    world = World()
    old = world.approval(["AVP", "CEO", FOUNDER])
    old.discount_percent = 18.0
    reason = serialize_approval(old, world.db)["reason"]
    check("an approval already in the database from before is explained as it always was",
          "18% is past" in reason and "advance" not in reason, reason)


# ----------------------------------------------------------------------
# 3. Real approvals
# ----------------------------------------------------------------------
ORDER_NUMBERS = iter(range(1, 100000))


def make_order(world: World, customer_type, *, advance, marked_up=False, discount=0.0, creator="am", status="DRAFT"):
    order = SalesOrder(
        order_number=f"SO-T{next(ORDER_NUMBERS):05d}",
        customer_name="Probe",
        customer_type=customer_type,
        status=status,
        grand_total=202960.0,
        discount_amount=0.0,
        advance_percent=advance,
        creator_id=world.users[creator].id,
        items=[{
            "sku": "HAND-PANEL", "rate": 90000, "price": 90000, "qty": 2, "quantity_case": 2,
            "discount": discount, "marked_up": marked_up, "list_price": 85000,
        }],
    )
    world.db.add(order)
    world.db.commit()
    world.db.refresh(order)
    return order


def raise_it(world: World, order, raiser: str, *, price_type="ECP", discount_percent=0.0):
    """Send it up the way the form does: it always posts ECP and its own figures."""

    with patch.object(ApprovalService, "_announce", lambda *a, **k: None), \
         patch.object(ApprovalService, "_hold_document", lambda *a, **k: None):
        return ApprovalService.request(
            SALES_ORDER, order.id, document_number="SO-X", price_type=price_type,
            discount_percent=discount_percent, discount_amount=None, orc_percent=None, orc_amount=None,
            document_value=None, remarks=None,
            current_user={"user_id": str(world.users[raiser].id)}, db=world.db,
        )


def steps_of(approval):
    return None if approval is None else [s["role"] for s in approval.steps]


def real_approvals() -> None:
    banner("3. Raised for real: the stored chain follows the advance")

    for customer_type in ("End Customer", "Dealer", "Distributor", "OEM", "Corporate", "Other", None):
        for advance, expected in ((30.0, ["AVP", "CEO"]), (100.0, ["AVP", "CEO"]), (0.0, [FOUNDER])):
            world = World()
            order = make_order(world, customer_type, advance=advance)
            approval = raise_it(world, order, "am")
            check(f"{customer_type!r}, {advance:g}% advance, raised by an Area Manager: {expected}",
                  steps_of(approval) == expected, str(steps_of(approval)))

    world = World()
    approval = raise_it(world, make_order(world, "Dealer", advance=30.0), "am")
    check("a dealer order is still priced as one (the price list is the customer type's)", approval.price_type == "DP", approval.price_type)

    world = World()
    approval = raise_it(world, make_order(world, "End Customer", advance=30.0), "am", price_type="DP")
    check("and an end customer's is priced as one, whatever the form posts", approval.price_type == "ECP", approval.price_type)

    # A deep discount and a marked-up line change nothing.
    world = World()
    order = make_order(world, "End Customer", advance=30.0, marked_up=True, discount=45.0)
    approval = raise_it(world, order, "am", discount_percent=45.0)
    check("a 45% discount on a marked-up line, with an advance: still AVP then CEO", steps_of(approval) == ["AVP", "CEO"], str(steps_of(approval)))
    check("and the discount is still recorded on the approval for the approvers to see", approval is not None and approval.discount_percent == 45.0, str(approval and approval.discount_percent))
    check("and so is the marked-up line", approval is not None and bool(approval.above_list_price))

    world = World()
    approval = raise_it(world, make_order(world, "End Customer", advance=0.0, marked_up=True, discount=45.0), "am", discount_percent=45.0)
    check("the same order with no advance: the Founder", steps_of(approval) == [FOUNDER], str(steps_of(approval)))

    world = World()
    approval = raise_it(world, make_order(world, "Corporate", advance=None), "am")
    check("an order that states no advance is on the standard split: AVP then CEO", steps_of(approval) == ["AVP", "CEO"], str(steps_of(approval)))

    # Whoever raised it is taken off the list for what they own.
    for raiser, advance, expected in (
        ("avp", 30.0, ["CEO"]),
        ("avp", 0.0, [FOUNDER]),
        ("ceo", 30.0, None),
        ("ceo", 0.0, [FOUNDER]),
        ("founder", 30.0, None),
        ("founder", 0.0, None),
        ("admin", 30.0, None),
        ("admin", 0.0, None),
        ("zonal", 30.0, ["AVP", "CEO"]),
        ("zonal", 0.0, [FOUNDER]),
    ):
        world = World()
        order = make_order(world, "Dealer", advance=advance, creator=raiser)
        got = steps_of(raise_it(world, order, raiser))
        check(f"raised by the {raiser}, {advance:g}% advance: {expected or 'nobody'}", got == expected, f"got {got}")

    # The reason an approver is shown.
    world = World()
    approval = raise_it(world, make_order(world, "Dealer", advance=30.0), "am")
    reason = serialize_approval(approval, world.db)["reason"]
    check("the approval's reason names the advance", "30% advance" in reason and "AVP, then the CEO" in reason, reason)

    world = World()
    approval = raise_it(world, make_order(world, "Dealer", advance=0.0), "am")
    reason = serialize_approval(approval, world.db)["reason"]
    check("and for no advance, the Founder", "No advance" in reason and "Founder" in reason, reason)


# ----------------------------------------------------------------------
# 4. Deciding it
# ----------------------------------------------------------------------
def deciding() -> None:
    banner("4. Deciding: only the people the advance names can sign")

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    approval = raise_it(world, order, "am")

    def may(key):
        return ApprovalService.can_decide(approval, world.users[key], world.db)

    check("with an advance, the AVP's step: the AVP may sign", may("avp"))
    check("the CEO may not sign before the AVP", not may("ceo"))
    check("the Founder may not sign the AVP's step", not may("founder"))
    check("the Area Manager who raised it may not sign it", not may("am"))

    with tapped():
        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        check("the AVP signs: it moves to the CEO", approval.status == ApprovalStatus.PENDING and approval.steps[approval.current_step]["role"] == "CEO")
        check("and the advance it was raised on is still on every step, so it is still explained by it",
              all(step.get("advance_percent") == 30.0 for step in approval.steps)
              and "30% advance" in serialize_approval(approval, world.db)["reason"],
              str(approval.steps))
        check("the Founder may not sign the CEO's step either", not may("founder"))
        ApprovalService.decide(approval.id, True, None, as_user(world, "ceo"), world.db)

    check("the CEO signs: the order is approved - the Founder is never asked", approval.status == ApprovalStatus.APPROVED, approval.status)
    check("and the Founder's name is on none of its steps", all(s["role"] != FOUNDER for s in approval.steps))

    world = World()
    order = make_order(world, "End Customer", advance=0.0)
    approval = raise_it(world, order, "am")

    def may0(key):
        return ApprovalService.can_decide(approval, world.users[key], world.db)

    check("with no advance, the Founder may sign", may0("founder"))
    check("the AVP may not", not may0("avp"))
    check("the CEO may not", not may0("ceo"))

    with tapped():
        ApprovalService.decide(approval.id, True, None, as_user(world, "founder"), world.db)

    check("the Founder signs: approved in one step", approval.status == ApprovalStatus.APPROVED, approval.status)

    # A rejection anywhere ends it.
    world = World()
    approval = raise_it(world, make_order(world, "Dealer", advance=30.0), "am")

    with tapped():
        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        ApprovalService.decide(approval.id, False, "No", as_user(world, "ceo"), world.db)

    check("a rejection by the CEO ends it", approval.status == ApprovalStatus.REJECTED, approval.status)


# ----------------------------------------------------------------------
# 5. The guard that stops an order being confirmed
# ----------------------------------------------------------------------
def refused(order, target, db, previous):
    try:
        SalesOrderService._assert_discount_signed_off(order, target, db, previous)
    except HTTPException as refusal:
        return refusal.status_code, str(refusal.detail)

    return None


def the_guard() -> None:
    banner("5. The guard: an order is not confirmed before the advance's signatures are on it")

    confirmed = SalesOrderStatus.CONFIRMED

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    got = refused(order, confirmed, world.db, SalesOrderStatus.DRAFT)
    check("an order with an advance, not sent up: refused, asking for the AVP then the CEO",
          got is not None and got[0] == 409 and "AVP then the CEO" in got[1] and FOUNDER not in got[1], str(got))

    world = World()
    order = make_order(world, "End Customer", advance=0.0)
    got = refused(order, confirmed, world.db, SalesOrderStatus.DRAFT)
    check("an order with no advance, not sent up: refused, asking for the Founder",
          got is not None and got[0] == 409 and "Founder" in got[1] and "AVP" not in got[1], str(got))

    world = World()
    order = make_order(world, "Corporate", advance=None)
    got = refused(order, confirmed, world.db, SalesOrderStatus.DRAFT)
    check("an order that states no advance is refused the same way as a 30% one",
          got is not None and "AVP then the CEO" in got[1], str(got))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    approval = raise_it(world, order, "am")
    got = refused(order, confirmed, world.db, SalesOrderStatus.PENDING_APPROVAL)
    check("while it waits on the AVP: refused, naming the AVP",
          got is not None and got[0] == 409 and "waiting on the AVP" in got[1], str(got))

    with tapped():
        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        ApprovalService.decide(approval.id, True, None, as_user(world, "ceo"), world.db)

    check("once the AVP and the CEO have signed: allowed", refused(order, confirmed, world.db, SalesOrderStatus.PENDING_APPROVAL) is None)

    for raiser in ("ceo", "founder"):
        world = World()
        order = make_order(world, "Dealer", advance=30.0, creator=raiser)
        check(f"an order the {raiser} raised themselves, with an advance, needs nobody",
              refused(order, confirmed, world.db, SalesOrderStatus.DRAFT) is None)

    world = World()
    order = make_order(world, "Dealer", advance=0.0, creator="founder")
    check("the Founder's own order with no advance needs nobody", refused(order, confirmed, world.db, SalesOrderStatus.DRAFT) is None)

    world = World()
    order = make_order(world, "Dealer", advance=0.0, creator="avp")
    check("an AVP's own order with no advance still needs the Founder",
          (refused(order, confirmed, world.db, SalesOrderStatus.DRAFT) or (0, ""))[1].count("Founder") == 1)

    # Orders already in flight when the rule changed are not stopped at their next desk.
    for previous, target in (
        (SalesOrderStatus.CONFIRMED, SalesOrderStatus.PAYMENT_VERIFIED),
        (SalesOrderStatus.PAYMENT_VERIFIED, SalesOrderStatus.READY),
        (SalesOrderStatus.ON_HOLD, SalesOrderStatus.CONFIRMED),
    ):
        world = World()
        order = make_order(world, "Dealer", advance=30.0, status=previous)
        check(f"an unsigned order already at {previous} moves on to {target}: the rule is for the step that commits",
              refused(order, target, world.db, previous) is None)

    # Through the status endpoint itself, so it is its own call that is checked: an unsigned order
    # already at Confirmed moves on, an unsigned draft does not.
    def through_status(world, order, target):
        import app.routes.customer as customer_routes

        with patch.object(SalesOrderService, "assert_can_edit", staticmethod(lambda *a, **k: None)), \
             patch.object(sales_order_service, "record_stage_change", lambda *a, **k: None), \
             patch.object(customer_routes, "record_delivered_customer", lambda *a, **k: None), \
             patch.object(sales_order_service.NotificationService, "notify_activity", staticmethod(lambda *a, **k: None)):
            try:
                SalesOrderService.update_status(
                    order.id, SimpleNamespace(status=target, remarks=None),
                    {"user_id": str(world.users["admin"].id), "is_super_admin": True}, world.db)
                return None
            except HTTPException as refusal:
                return refusal.status_code, str(refusal.detail)

    world = World()
    order = make_order(world, "Dealer", advance=30.0, status=SalesOrderStatus.CONFIRMED)
    got = through_status(world, order, SalesOrderStatus.ADVANCE_ACCEPTED)
    check("through the status endpoint: an unsigned order already with the desks moves on to its next stage", got is None, str(got))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    got = through_status(world, order, SalesOrderStatus.CONFIRMED)
    check("through the status endpoint: an unsigned draft is refused", got is not None and got[0] == 409, str(got))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    check("Draft, Pending Approval and Cancelled stay reachable without a signature",
          all(refused(order, t, world.db, SalesOrderStatus.DRAFT) is None
              for t in (SalesOrderStatus.DRAFT, SalesOrderStatus.PENDING_APPROVAL, SalesOrderStatus.CANCELLED)))


# ----------------------------------------------------------------------
# 6. Changing the advance after approval
# ----------------------------------------------------------------------
def editing_the_advance() -> None:
    banner("6. Changing the advance on an approved order sends it back up")

    def edited(world, order, **fields):
        with tapped(), \
             patch.object(SalesOrderService, "assert_can_edit", staticmethod(lambda *a, **k: None)), \
             patch.object(sales_order_service.NotificationService, "notify_activity", staticmethod(lambda *a, **k: None)):
            return SalesOrderService.update(order.id, SimpleNamespace(**fields), {"user_id": str(world.users["am"].id)}, world.db)

    def approved_order(world, advance, status=SalesOrderStatus.CONFIRMED):
        order = make_order(world, "Dealer", advance=advance, status=status)
        row = SalesApproval(
            document_type=SALES_ORDER, document_id=order.id, document_number="SO-X", price_type="DP",
            discount_percent=0.0, status=ApprovalStatus.APPROVED, current_step=1,
            steps=[{"role": r, "approver_id": None, "approver_name": None, "decision": "APPROVED",
                    "remarks": None, "decided_at": None} for r in (["AVP", "CEO"] if advance else [FOUNDER])],
            requested_by=world.users["am"].id, requested_by_name="Amit Verma",
        )
        world.db.add(row)
        world.db.commit()
        return order, row

    world = World()
    order, row = approved_order(world, 30.0)
    edited(world, order, advance_percent=0.0)
    world.db.refresh(order); world.db.refresh(row)
    check("30% to 0% on an approved order: back to Draft", order.status == SalesOrderStatus.DRAFT, order.status)
    check("its approval is withdrawn", row.status == ApprovalStatus.WITHDRAWN, row.status)
    check("so it must be sent up again, and now asks for the Founder",
          steps_of(raise_it(world, order, "am")) == [FOUNDER])

    world = World()
    order, row = approved_order(world, 0.0)
    edited(world, order, advance_percent=50.0)
    world.db.refresh(order); world.db.refresh(row)
    check("0% to 50% on an approved order: back to Draft, approval withdrawn",
          order.status == SalesOrderStatus.DRAFT and row.status == ApprovalStatus.WITHDRAWN, f"{order.status} {row.status}")

    world = World()
    order, row = approved_order(world, 30.0)
    edited(world, order, advance_percent=70.0)
    world.db.refresh(order); world.db.refresh(row)
    check("30% to 70% on an approved order: both mean the AVP then the CEO, but it is still a change to what was signed",
          order.status == SalesOrderStatus.DRAFT and row.status == ApprovalStatus.WITHDRAWN, f"{order.status} {row.status}")

    world = World()
    order, row = approved_order(world, 30.0)
    edited(world, order, advance_percent=30.0)
    world.db.refresh(order); world.db.refresh(row)
    check("the same advance posted back again changes nothing",
          order.status == SalesOrderStatus.CONFIRMED and row.status == ApprovalStatus.APPROVED, f"{order.status} {row.status}")

    world = World()
    order, row = approved_order(world, 30.0)
    edited(world, order, remarks="called the customer")
    world.db.refresh(order); world.db.refresh(row)
    check("an edit that does not touch the advance or the figures changes nothing",
          order.status == SalesOrderStatus.CONFIRMED and row.status == ApprovalStatus.APPROVED, f"{order.status} {row.status}")

    # Whoever signed, signed for the order as it stood: change any of it and it goes back up.
    changes = [
        ("the customer type", {"customer_type": "End Customer"}),
        ("the customer's name", {"customer_name": "Somebody Else Ltd"}),
        ("the PO number", {"po_number": "PO-CHANGED"}),
        ("the PO date", {"po_date": datetime(2026, 12, 1)}),
        ("the billing address", {"billing_address": {"street": "9 New Road", "city": "Pune"}}),
        ("the shipping address", {"shipping_address": {"street": "9 New Road", "city": "Pune"}}),
        ("the customer information (the PAN)", {"customer_information": {"registration": "Registered", "pan": "AAACQ7899Q"}}),
        ("the payment terms", {"payment_terms": "50% advance against Proforma Invoice."}),
        ("the commercial conditions", {"commercial_terms": ["Delivery in two weeks."]}),
        ("the technical notes", {"technical_notes": "Wall mount in two rooms."}),
        ("the state", {"state": "Karnataka"}),
        ("the lines", {"items": [{"sku": "HAND-PANEL", "product": "Panel", "qty": 3, "rate": 90000, "tax_rate": 18}]}),
        ("a charge", {"freight_charges": 500.0}),
    ]

    for label, fields in changes:
        world = World()
        order, row = approved_order(world, 30.0)
        order.customer_information = {"registration": "Unregistered"}
        world.db.commit()
        edited(world, order, **fields)
        world.db.refresh(order); world.db.refresh(row)
        check(f"changing {label} on an approved order sends it back to Draft and withdraws the approval",
              order.status == SalesOrderStatus.DRAFT and row.status == ApprovalStatus.WITHDRAWN, f"{order.status} {row.status}")

    # Every field the approval is given for, not just the ones named above, and the edit really landed.
    from app.services.sales_order_service import COMMITMENT_FIELDS

    named = {field for _, fields in changes for field in fields}
    generated = {
        "company_name": "Another Organisation Pvt Ltd",
        "order_date": datetime(2026, 11, 20),
        "aging_0_30": 10.0, "aging_31_60": 10.0, "aging_61_90": 10.0,
        "aging_91_120": 10.0, "aging_121_180": 10.0, "aging_above_180": 10.0,
        "advance_percent": 70.0,
    }
    #: Both read the database for the record they point at; the guard on them is the same loop's.
    needs_a_record = {"opportunity_id", "quotation_id"}
    unnamed = [f for f in COMMITMENT_FIELDS if f not in named and f not in needs_a_record]
    check("every commitment field is exercised by name or by a generated change",
          not [f for f in unnamed if f not in generated], str([f for f in unnamed if f not in generated]))

    for field in unnamed:
        world = World()
        order, row = approved_order(world, 30.0)
        edited(world, order, **{field: generated[field]})
        world.db.refresh(order); world.db.refresh(row)
        check(f"changing {field.replace('_', ' ')} sends an approved order back to Draft",
              order.status == SalesOrderStatus.DRAFT and row.status == ApprovalStatus.WITHDRAWN, f"{order.status} {row.status}")

    for label, fields in changes:
        if "items" in fields or "freight_charges" in fields:
            continue

        world = World()
        order, row = approved_order(world, 30.0)
        edited(world, order, **fields)
        world.db.refresh(order)
        check(f"and the edit to {label} was applied, not lost in the reopen",
              all(_same(getattr(order, key), value) for key, value in fields.items()), str({k: getattr(order, k) for k in fields}))

    # Once a desk has the order, correcting a field is allowed as it always was; the lines and charges still send it back.
    for stage in (SalesOrderStatus.ADVANCE_ACCEPTED, SalesOrderStatus.PAYMENT_VERIFIED, SalesOrderStatus.DISPATCHED):
        world = World()
        order, row = approved_order(world, 30.0, status=stage)
        edited(world, order, po_number="PO-CORRECTED", shipping_address={"street": "Corrected PIN", "pin": "110001"})
        world.db.refresh(order); world.db.refresh(row)
        check(f"an address and PO correction at {stage} is saved and leaves it where the desks have it",
              order.status == stage and row.status == ApprovalStatus.APPROVED and order.po_number == "PO-CORRECTED", f"{order.status} {row.status}")

        world = World()
        order, row = approved_order(world, 30.0, status=stage)
        edited(world, order, items=[{"sku": "HAND-PANEL", "product": "Panel", "qty": 9, "rate": 90000, "tax_rate": 18}])
        world.db.refresh(order); world.db.refresh(row)
        check(f"but a change to the lines at {stage} sends it back, as it always did",
              order.status == SalesOrderStatus.DRAFT and row.status == ApprovalStatus.WITHDRAWN, f"{order.status} {row.status}")

    # Nothing and an empty value are the same, and a missing advance is the standard 30%.
    world = World()
    order, row = approved_order(world, 30.0)
    order.advance_percent = None
    order.technical_notes = None
    order.commercial_terms = None
    world.db.commit()
    edited(world, order, advance_percent=30.0, technical_notes="", commercial_terms=[])
    world.db.refresh(order); world.db.refresh(row)
    check("posting 30 to an order that states no advance, and empty notes and conditions to ones that had none, changes nothing",
          order.status == SalesOrderStatus.CONFIRMED and row.status == ApprovalStatus.APPROVED, f"{order.status} {row.status}")

    # The approval is given on the order as it stood, whichever route moves it.
    world = World()
    order = make_order(world, "Dealer", advance=30.0)

    def through_activities(world, order, status):
        with patch.object(SalesOrderService, "assert_can_edit", staticmethod(lambda *a, **k: None)), \
             patch.object(sales_order_service.NotificationService, "notify_activity", staticmethod(lambda *a, **k: None)), \
             patch.object(sales_order_service, "record_stage_change", lambda *a, **k: None):
            try:
                SalesOrderService.log_activity(order.id, SimpleNamespace(status=status, remarks=None, action=None),
                                               {"user_id": str(world.users["am"].id)}, world.db)
                return None
            except HTTPException as refusal:
                return refusal.status_code, str(refusal.detail)

    got = through_activities(world, order, "CONFIRMED")
    check("the activity log cannot confirm an order that needs approval and has none", got is not None and got[0] == 409, str(got))
    world.db.refresh(order)
    check("and the order stays a draft", order.status == SalesOrderStatus.DRAFT, order.status)

    world = World()
    order = make_order(world, "Dealer", advance=30.0, creator="ceo")
    got = through_activities(world, order, "CONFIRMED")
    check("but it still confirms one that needs nobody - the CEO's own, with an advance - as the New Sales Order screen does",
          got is None, str(got))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    approval = raise_it(world, order, "am")
    order.status = SalesOrderStatus.PENDING_APPROVAL
    world.db.commit()
    got = through_activities(world, order, "CONFIRMED")
    check("nor one that is waiting on its approvers", got is not None and got[0] == 409 and "waiting on the AVP" in got[1], str(got))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    got = through_activities(world, order, "PENDING_APPROVAL")
    check("it can still move a draft to Pending Approval", got is None, str(got))

    # ... and one still waiting on its approvers is pulled back too.
    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    waiting = raise_it(world, order, "am")
    order.status = SalesOrderStatus.PENDING_APPROVAL
    world.db.commit()
    edited(world, order, po_number="PO-EDITED-WHILE-WAITING")
    world.db.refresh(order); world.db.refresh(waiting)
    check("an order waiting on its approvers, edited, is pulled back: Draft, request withdrawn",
          order.status == SalesOrderStatus.DRAFT and waiting.status == ApprovalStatus.WITHDRAWN, f"{order.status} {waiting.status}")
    fresh = raise_it(world, order, "am")
    check("and sent up again it is a new request for the same people", fresh is not None and fresh.id != waiting.id and steps_of(fresh) == ["AVP", "CEO"], str(steps_of(fresh)))

    # What is not a change to what was agreed.
    for label, fields in (
        ("a note", {"remarks": "Called the customer."}),
        ("a change of who it is assigned to", {"assigned_to": "Amit Verma", "sales_executive": "Someone Else"}),
        ("an annexure", {"attachments": [{"name": "site-photo.pdf"}]}),
        ("the same customer name posted back", {"customer_name": "Probe"}),
        ("the same PO date posted back with a clock time on it", {"po_date": datetime(2026, 11, 3, 17, 45)}),
        ("the same conditions posted back", {"commercial_terms": ["Same."]}),
    ):
        world = World()
        order, row = approved_order(world, 30.0)
        order.po_date = datetime(2026, 11, 3, 0, 0)
        order.commercial_terms = ["Same."]
        world.db.commit()
        edited(world, order, **fields)
        world.db.refresh(order); world.db.refresh(row)
        check(f"{label} leaves an approved order approved",
              order.status == SalesOrderStatus.CONFIRMED and row.status == ApprovalStatus.APPROVED, f"{order.status} {row.status}")

    world = World()
    order, row = approved_order(world, 30.0)
    edited(world, order, customer_type="End Customer")
    activity = [a for a in activities_of(world, order) if a.action == "Reopened For Approval"]
    check("the history says what was changed", activity and "customer type" in activity[0].description, str([a.description for a in activity]))

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    edited(world, order, advance_percent=0.0)
    world.db.refresh(order)
    check("a draft stays a draft", order.status == SalesOrderStatus.DRAFT and order.advance_percent == 0.0, f"{order.status} {order.advance_percent}")


# ----------------------------------------------------------------------
# 7. The lists are set on Masters
# ----------------------------------------------------------------------
def stored(world: World):
    row = world.db.query(AppSetting).filter(AppSetting.key == APPROVAL_RULES_SETTING).first()
    return None if row is None else row.value


def refused_save(world: World, payload):
    try:
        approval_rules_service.save(payload, world.db)
    except HTTPException as refusal:
        return refusal.status_code, str(refusal.detail)

    return None


def configurable() -> None:
    banner("7. The two lists are set on Masters, and followed")

    world = World()
    world.db.add(Role(role_name="Super Admin"))
    world.db.commit()
    shown = approval_rules_service.describe(world.db)
    check("nothing saved yet: the starting point stands",
          approval_rules(world.db) == {"with_advance": ["AVP", "CEO"], "without_advance": [FOUNDER]}, str(approval_rules(world.db)))
    check("the screen is given both lists, titled", [r["key"] for r in shown["rules"]] == ["with_advance", "without_advance"]
          and all(r["title"] and r["when"] for r in shown["rules"]), str(shown["rules"]))
    check("and the roles to pick from, never the super admin (a role of that name exists here)",
          "AVP" in shown["options"] and "Super Admin" not in shown["options"], str(shown["options"]))

    world.db.add(Role(role_name="Regional Head"))
    world.db.commit()

    saved = approval_rules_service.save({"with_advance": ["AVP"], "without_advance": ["CEO", FOUNDER]}, world.db)
    check("a change is saved and handed back", [r["steps"] for r in saved["rules"]] == [["AVP"], ["CEO", FOUNDER]], str(saved["rules"]))
    check("and kept in the setting", stored(world) is not None and "CEO" in stored(world))

    check("an Area Manager's order with an advance now goes to the AVP alone",
          chain_for_raiser(PriceType.ECP, 0.0, {"Area Manager"}, False, world.db, SALES_ORDER, advance_percent=30.0) == ["AVP"])
    check("and with no advance, the CEO then the founder",
          chain_for_raiser(PriceType.ECP, 0.0, {"Area Manager"}, False, world.db, SALES_ORDER, advance_percent=0.0) == ["CEO", FOUNDER])
    check("the AVP's own order with an advance needs nobody now",
          chain_for_raiser(PriceType.ECP, 0.0, {"AVP"}, False, world.db, SALES_ORDER, advance_percent=30.0) == [])
    check("the CEO's own order with no advance goes to the founder alone",
          chain_for_raiser(PriceType.ECP, 0.0, {"CEO"}, False, world.db, SALES_ORDER, advance_percent=0.0) == [FOUNDER])
    check("the founder's and a super admin's still need nobody",
          chain_for_raiser(PriceType.ECP, 0.0, {FOUNDER}, False, world.db, SALES_ORDER, advance_percent=0.0) == []
          and chain_for_raiser(PriceType.ECP, 0.0, set(), True, world.db, SALES_ORDER, advance_percent=0.0) == [])
    check("a proposal still needs nobody",
          chain_for_raiser(PriceType.ECP, 0.0, {"Area Manager"}, False, world.db, "QUOTATION", advance_percent=0.0) == [])

    # A role that is not on the usual AVP / CEO / Founder ladder.
    approval_rules_service.save({"with_advance": ["Regional Head", "CEO"], "without_advance": [FOUNDER]}, world.db)
    chain = lambda roles, advance=30.0: chain_for_raiser(PriceType.ECP, 0.0, roles, False, world.db, SALES_ORDER, advance_percent=advance)  # noqa: E731
    check("a role picked on Masters is asked, in order", chain({"Area Manager"}) == ["Regional Head", "CEO"], str(chain({"Area Manager"})))
    check("whoever holds it is taken off for it, and asked only for what is above", chain({"Regional Head"}) == ["CEO"], str(chain({"Regional Head"})))
    check("the CEO, higher on the ladder, owns both", chain({"CEO"}) == [], str(chain({"CEO"})))
    check("an AVP is not thereby the Regional Head", chain({"AVP"}) == ["Regional Head", "CEO"], str(chain({"AVP"})))

    # Raised for real, then the lists change again.
    approval_rules_service.save({"with_advance": ["AVP", "CEO"], "without_advance": [FOUNDER]}, world.db)
    order = make_order(world, "Dealer", advance=30.0)
    approval = raise_it(world, order, "am")
    check("an order raised now follows the lists as they stand", steps_of(approval) == ["AVP", "CEO"], str(steps_of(approval)))
    check("and records the advance it was worked out from", all(s.get("advance_percent") == 30.0 for s in approval.steps), str(approval.steps))
    before = serialize_approval(approval, world.db)["reason"]

    approval_rules_service.save({"with_advance": ["Regional Head"], "without_advance": ["CEO"]}, world.db)
    check("the approval already raised keeps its steps", steps_of(approval) == ["AVP", "CEO"])
    after = serialize_approval(approval, world.db)["reason"]
    check("and is still explained as it was raised, whatever the lists say now",
          after == before and "30% advance" in after and "AVP, then the CEO" in after, f"{before} / {after}")

    check("the next order follows the new lists",
          steps_of(raise_it(world, make_order(world, "Corporate", advance=30.0), "am")) == ["Regional Head"])
    check("and no advance goes to the CEO",
          steps_of(raise_it(world, make_order(world, "OEM", advance=0.0), "am")) == ["CEO"])

    # The guard asks the same question of the same lists.
    gate = make_order(world, "Dealer", advance=30.0)
    got = refused(gate, SalesOrderStatus.CONFIRMED, world.db, SalesOrderStatus.DRAFT)
    check("the guard asks for whoever is set now", got is not None and "Regional Head" in got[1], str(got))

    # An approval still open holds the order, whatever the lists say now.
    held_world = World()
    held_world.db.add(Role(role_name="Regional Head"))
    held_world.db.commit()
    held_order = make_order(held_world, "Dealer", advance=0.0, creator="ceo")
    asked = old_approval(held_world, held_order, [(FOUNDER, False)], requester="ceo")
    approval_rules_service.save({"with_advance": ["AVP", "CEO"], "without_advance": ["CEO"]}, held_world.db)
    got = refused(held_order, SalesOrderStatus.CONFIRMED, held_world.db, SalesOrderStatus.PENDING_APPROVAL)
    check("an order waiting on the Founder stays held after the lists are changed so that the CEO's own order needs nobody",
          got is not None and got[0] == 409 and "waiting on the Founder" in got[1], str(got))

    # The preview.
    from app.routes.approval import preview_chain

    answer = preview_chain(price_type=None, discount_percent=0.0, customer_type="Dealer", document_type=SALES_ORDER,
                           advance_percent=0.0, db=world.db, current_user={**as_user(world, "am"), "user_id": world.id_of("am")})["data"]
    check("the preview follows them too", answer["chain"] == ["CEO"] and "No advance" in answer["reason"], str(answer))


def refusing_a_bad_list() -> None:
    banner("8. A bad list is refused whole, and nothing is saved")

    world = World()
    world.db.add(Role(role_name="Regional Head"))
    world.db.add(Role(role_name="Super Admin"))
    world.db.commit()
    good = {"with_advance": ["AVP", "CEO"], "without_advance": [FOUNDER]}
    approval_rules_service.save(good, world.db)
    kept = stored(world)

    cases = [
        ("an empty list for an advance", {"with_advance": [], "without_advance": [FOUNDER]}, "at least one"),
        ("an empty list for no advance", {"with_advance": ["AVP"], "without_advance": []}, "at least one"),
        ("a list left out", {"with_advance": ["AVP"]}, "at least one"),
        ("a list that is not a list", {"with_advance": "AVP", "without_advance": [FOUNDER]}, "at least one"),
        ("a role that does not exist", {"with_advance": ["AVP", "Wizard"], "without_advance": [FOUNDER]}, "'Wizard'"),
        ("a role nobody can pick (the super admin)", {"with_advance": ["Super Admin"], "without_advance": [FOUNDER]}, "'Super Admin'"),
        ("a name with different capitals", {"with_advance": ["avp"], "without_advance": [FOUNDER]}, "'avp'"),
        ("the same approver twice", {"with_advance": ["AVP", "AVP"], "without_advance": [FOUNDER]}, "twice"),
        ("a blank approver", {"with_advance": ["AVP", "  "], "without_advance": [FOUNDER]}, "has to be a role"),
        ("an approver that is not text", {"with_advance": ["AVP", 7], "without_advance": [FOUNDER]}, "has to be a role"),
        ("too many approvers", {"with_advance": [f"R{i}" for i in range(MAX_APPROVERS + 1)], "without_advance": [FOUNDER]}, "no more than"),
        ("something that is not even the two lists", ["AVP", "CEO"], "two lists"),
        ("a good first list and a bad second", {"with_advance": ["AVP"], "without_advance": ["Nobody"]}, "'Nobody'"),
        ("the CEO listed before the AVP", {"with_advance": ["CEO", "AVP"], "without_advance": [FOUNDER]}, "in that order"),
        ("the Founder listed before the CEO", {"with_advance": ["AVP"], "without_advance": [FOUNDER, "CEO"]}, "in that order"),
    ]

    for label, payload, words in cases:
        got = refused_save(world, payload)
        check(f"{label}: refused with 400, saying what is wrong",
              got is not None and got[0] == 400 and words in got[1], str(got))
        check(f"{label}: and nothing was saved", stored(world) == kept)

    check("the screen is told when the stored lists could not be read",
          approval_rules_service.describe(world.db).get("warning") is None)

    check("a role that is not on the ladder may go where the business wants it",
          refused_save(world, {"with_advance": ["Regional Head", "AVP", "Accounts", "CEO"], "without_advance": ["Accounts", FOUNDER]}) is None)
    check("and the ladder roles still read in order afterwards",
          approval_rules(world.db)["with_advance"] == ["Regional Head", "AVP", "Accounts", "CEO"], str(approval_rules(world.db)))
    approval_rules_service.save(good, world.db)
    kept = stored(world)

    check("a list of the most allowed is accepted", refused_save(world, {
        "with_advance": ["AVP", "CEO", FOUNDER, "Regional Head", "Accounts", "Logistics"][:MAX_APPROVERS],
        "without_advance": [FOUNDER]}) is None)

    # The route wrapper checks again whatever the screen sent.
    reply = save_rules(RulesRequest(with_advance=["AVP"], without_advance=[FOUNDER]), world.db, {"is_super_admin": True})
    check("through the route: saved, with a message", reply["success"] and "Saved" in reply["message"], str(reply))

    try:
        save_rules(RulesRequest(with_advance=["Wizard"], without_advance=[FOUNDER]), world.db, {"is_super_admin": True})
        refused = False
    except HTTPException as refusal:
        refused = refusal.status_code == 400

    check("through the route: a bad list is a 400", refused)

    # A stored value nobody can read is said, not swallowed.
    for label, value in (("not JSON", "this is not json"), ("a list, not a mapping", '["AVP"]'),
                         ("a list missing", '{"with_advance": ["AVP"]}'), ("an empty list", '{"with_advance": [], "without_advance": ["Founder"]}'),
                         ("a non-text step", '{"with_advance": [3], "without_advance": ["Founder"]}'),
                         ("out of ladder order", '{"with_advance": ["CEO", "AVP"], "without_advance": ["Founder"]}')):
        world = World()
        world.db.add(AppSetting(key=APPROVAL_RULES_SETTING, value=value))
        world.db.commit()

        with tapped() as tap:
            import logging

            captured = []

            class Grab(logging.Handler):
                def emit(self, record):
                    captured.append(record.getMessage())

            handler = Grab(level=logging.ERROR)
            logging.getLogger("app.core.approvals").addHandler(handler)
            try:
                got = approval_rules(world.db)
            finally:
                logging.getLogger("app.core.approvals").removeHandler(handler)

        check(f"a stored value that is {label}: the starting point stands", got == {"with_advance": ["AVP", "CEO"], "without_advance": [FOUNDER]}, str(got))
        check(f"a stored value that is {label}: and it is logged as an error, not swallowed", any("not readable" in m for m in captured), str(captured))
        check(f"a stored value that is {label}: and the Masters screen is told, not shown the standard lists as if saved",
              "could not be read" in (approval_rules_service.describe(world.db).get("warning") or ""), str(approval_rules_service.describe(world.db).get("warning")))

    world = World()
    world.db.add(AppSetting(key=APPROVAL_RULES_SETTING, value="   "))
    world.db.commit()
    check("a blank stored value is the same as none", approval_rules(world.db) == {"with_advance": ["AVP", "CEO"], "without_advance": [FOUNDER]})


def roles_and_access() -> None:
    banner("9. Roles & Access: the permission opens and saves it, and nothing else does")

    world = World()
    checker = require_permission("sales_approval.manage")

    def actor(key):
        # The token carries the id as text and Postgres reads it as such; the
        # in-memory database wants the UUID itself, which changes nothing here.
        return {"user_id": world.id_of(key), "is_super_admin": key == "admin"}

    def check_access(key):
        try:
            return checker(current_user=actor(key) if key else None, db=world.db)
        except HTTPException as refusal:
            return refusal.status_code

    for key in ("am", "zonal", "avp", "ceo", "founder", "accounts", "coordinator"):
        check(f"the {key} has no access by default", check_access(key) == 403, str(check_access(key)))

    check("a super admin always has it", isinstance(check_access("admin"), dict))
    check("nobody signed in: refused", check_access(None) == 401, str(check_access(None)))

    # Roles & Access hands it out like any tick.
    permission = Permission(permission_name="sales_approval.manage", module="approval", description="x")
    world.db.add(permission)
    world.db.flush()
    role = world.db.query(Role).filter(Role.role_name == "Accounts").first()
    world.db.add(RolePermission(role_id=role.id, permission_id=permission.id))
    world.db.commit()

    check("a role that has been given it may (Accounts)", isinstance(check_access("accounts"), dict), str(check_access("accounts")))
    check("and it is that role's holders only - the other Accounts holder too, nobody else",
          isinstance(check_access("accounts2"), dict) and check_access("am") == 403 and check_access("ceo") == 403)

    # Taking it away takes the access away.
    world.db.query(RolePermission).filter(RolePermission.role_id == role.id).delete()
    world.db.commit()
    check("and when the tick is taken off the role, the access goes with it", check_access("accounts") == 403, str(check_access("accounts")))

    # The screen's menu entry sits on the same permission, and moves existing rows to it.
    entry = next(
        (child for menu in DEFAULT_MENUS for child in menu.get("children", []) if child.get("path") == "/quotation-approval"),
        None,
    )
    check("the sidebar entry is gated by it", entry is not None and entry["permission_key"] == "sales_approval.manage", str(entry))
    check("an existing sidebar row still on the old key is moved to it",
          REKEYED_DEFAULT_CHILDREN.get(("Sales Order Approval", "/quotation-approval")) == ("company.read", "sales_approval.manage"))

    # The routes carry the guard: a user without it is refused before anything is read or written.
    import app.routes.approval as approval_routes

    rules_routes = [r for r in approval_routes.router.routes if getattr(r, "path", "") == "/approvals/rules"]
    check("both /approvals/rules routes exist", {m for r in rules_routes for m in r.methods} == {"GET", "PUT"}, str(rules_routes))

    for route in rules_routes:
        guards = [d.call for d in route.dependant.dependencies if getattr(d.call, "__name__", "") == "permission_checker"]
        check(f"{sorted(route.methods)[0]} /approvals/rules is behind a permission check, on the route itself",
              len(guards) == 1, str([getattr(d.call, "__name__", d.call) for d in route.dependant.dependencies]))

        # And the check it carries is this permission's: the closure holds the name.
        named = [cell.cell_contents for guard in guards for cell in (guard.__closure__ or []) if isinstance(cell.cell_contents, str)]
        check(f"{sorted(route.methods)[0]} /approvals/rules asks for sales_approval.manage and nothing broader",
              "sales_approval.manage" in named, str(named))

    reply = get_rules(db=world.db, current_user={"is_super_admin": True})
    check("reading it as someone allowed", reply["success"] and len(reply["data"]["rules"]) == 2)


# ----------------------------------------------------------------------
# 10. Orders already waiting for approval
# ----------------------------------------------------------------------
@__import__("contextlib").contextmanager
def mail_only():
    """The mailer and the bell replaced, SMTP made to fail, and nothing else:
    unlike tapped(), an approval that completes really releases its order."""

    sent = []

    def fake_send(to, subject, text_body, html_body=None, cc=None, bcc=None, attachments=None):
        sent.append({"to": [to] if isinstance(to, str) else list(to or []), "cc": list(cc or []), "subject": subject, "text": text_body})
        return True

    def no_smtp(*args, **kwargs):
        raise AssertionError("a real SMTP connection was attempted")

    with patch.object(EmailService, "send", staticmethod(fake_send)), \
         patch("smtplib.SMTP", no_smtp), patch("smtplib.SMTP_SSL", no_smtp), \
         patch("app.services.approval_service.notify_users", lambda *a, **k: None), \
         patch("app.services.sales_order_pdf_service.sales_order_attachment", lambda *a, **k: None), \
         patch.object(sales_order_service.NotificationService, "notify_activity", staticmethod(lambda *a, **k: None)):
        yield sent


def old_approval(world: World, order, spec, requester="am"):
    """An approval raised under the old rule: ``spec`` is [(role, signed?)], in order."""

    steps = [
        {
            "role": role, "approver_id": None, "approver_name": "Meera Rao" if signed else None,
            "decision": "APPROVED" if signed else None, "remarks": None,
            "decided_at": "2026-12-20T10:00:00" if signed else None,
        }
        for role, signed in spec
    ]
    row = SalesApproval(
        document_type=SALES_ORDER, document_id=order.id, document_number=order.order_number, price_type="ECP",
        discount_percent=25.0, status=ApprovalStatus.PENDING,
        current_step=next((i for i, (_, signed) in enumerate(spec) if not signed), len(spec) - 1),
        steps=steps, requested_by=world.users[requester].id, requested_by_name="Amit Verma",
    )
    order.status = SalesOrderStatus.PENDING_APPROVAL
    world.db.add(row)
    world.db.commit()
    world.db.refresh(row)
    return row


def activities_of(world: World, order):
    from app.models.sales_order_activity import SalesOrderActivity

    return [a for a in world.db.query(SalesOrderActivity).filter(SalesOrderActivity.sales_order_id == order.id).all()]


def _same(stored, posted) -> bool:
    return (stored.date() == posted.date()) if isinstance(posted, datetime) and isinstance(stored, datetime) else stored == posted


def realigning_pending() -> None:
    banner("10. Orders already waiting for approval move onto the advance rule")

    cases = [
        # label, creator, advance, old steps, expected roles after, waiting on, status, mail goes to
        ("old AVP, CEO, Founder, nothing signed, 30% advance: the Founder is dropped",
         "am", 30.0, [("AVP", False), ("CEO", False), (FOUNDER, False)], ["AVP", "CEO"], "AVP", ApprovalStatus.PENDING, set()),
        ("AVP signed, CEO and Founder waiting, 30% advance: the AVP's signature stays, the Founder goes",
         "am", 30.0, [("AVP", True), ("CEO", False), (FOUNDER, False)], ["AVP", "CEO"], "CEO", ApprovalStatus.PENDING, set()),
        ("AVP and CEO signed, waiting on the Founder, 30% advance: everything asked for is signed - approved, the raiser and the coordinator desk are written to",
         "am", 30.0, [("AVP", True), ("CEO", True), (FOUNDER, False)], ["AVP", "CEO"], None, ApprovalStatus.APPROVED, {"am", "coordinator"}),
        ("a dealer order waiting on the Founder alone, 30% advance: now the AVP then the CEO",
         "am", 30.0, [(FOUNDER, False)], ["AVP", "CEO"], "AVP", ApprovalStatus.PENDING, {"avp"}),
        ("AVP signed, waiting on the CEO, NO advance: the Founder alone - and the Founder is written to",
         "am", 0.0, [("AVP", True), ("CEO", False), (FOUNDER, False)], [FOUNDER], FOUNDER, ApprovalStatus.PENDING, {"founder"}),
        ("waiting on the Founder alone, no advance: already right, nobody is written to",
         "am", 0.0, [(FOUNDER, False)], [FOUNDER], FOUNDER, ApprovalStatus.PENDING, set()),
        ("an AVP's own order, old AVP-less CEO, Founder, 30% advance: the CEO alone",
         "avp", 30.0, [("CEO", False), (FOUNDER, False)], ["CEO"], "CEO", ApprovalStatus.PENDING, set()),
    ]

    for label, creator, advance, spec, roles, waiting_on, status, mailed in cases:
        world = World()
        order = make_order(world, "Dealer", advance=advance, creator=creator)
        approval = old_approval(world, order, spec, requester=creator)

        with mail_only() as sent:
            report = ApprovalService.realign_pending(world.db)

        world.db.refresh(approval)
        world.db.refresh(order)
        got_roles = [step["role"] for step in approval.steps]
        got_waiting = approval.steps[approval.current_step]["role"] if approval.status == ApprovalStatus.PENDING else None
        check(f"{label}: steps {roles}", got_roles == roles, str(got_roles))
        check(f"{label}: waiting on {waiting_on}", got_waiting == waiting_on and approval.status == status, f"{got_waiting} {approval.status}")
        recipients = {key for mail in sent for key in world.keys_for_addresses(mail["to"] + mail["cc"])}
        check(f"{label}: written to {sorted(mailed) or 'nobody'}", recipients == mailed, str(recipients))
        check(f"{label}: and reported", len(report) == 1 and report[0]["approval_id"] == approval.id, str(report))

        signed_before = {role for role, signed in spec if signed}
        check(f"{label}: nobody's signature is lost for what is still asked",
              {s["role"] for s in approval.steps if s.get("decision") == "APPROVED"} == signed_before & set(roles), str(approval.steps))

        if status == ApprovalStatus.APPROVED:
            check(f"{label}: the order is released", order.status == SalesOrderStatus.CONFIRMED, order.status)
        else:
            check(f"{label}: the order stays held", order.status == SalesOrderStatus.PENDING_APPROVAL, order.status)

        reason = serialize_approval(approval, world.db)["reason"]
        check(f"{label}: now explained by the advance", "advance" in reason.lower(), reason)

    # A signature the new chain no longer asks for is kept on record.
    world = World()
    order = make_order(world, "Dealer", advance=0.0)
    old_approval(world, order, [("AVP", True), ("CEO", False), (FOUNDER, False)])

    with mail_only():
        ApprovalService.realign_pending(world.db)

    trail = [a for a in activities_of(world, order) if a.action == "Approval Re-aligned"]
    check("an entry is made on the order's Activity History", len(trail) == 1, str([a.action for a in activities_of(world, order)]))
    check("it says where the order is now, and the signature that is no longer asked for",
          trail and "Founder (waiting)" in trail[0].description and "AVP - Meera Rao on 2026-12-20" in trail[0].description,
          trail and trail[0].description)

    # Nobody to ask: the CEO's own order, with an advance.
    world = World()
    order = make_order(world, "Dealer", advance=30.0, creator="ceo")
    approval = old_approval(world, order, [(FOUNDER, False)], requester="ceo")

    with mail_only() as sent:
        report = ApprovalService.realign_pending(world.db)

    world.db.refresh(approval)
    world.db.refresh(order)
    check("the CEO's own order with an advance asks nobody: the request is withdrawn", approval.status == ApprovalStatus.WITHDRAWN, approval.status)
    check("and the order is released", order.status == SalesOrderStatus.CONFIRMED, order.status)
    check("without writing to the Founder", not any(world.keys_for_addresses(m["to"]) & {"founder"} for m in sent), str(sent))
    check("and it can move on: the guard asks nothing of it", refused(order, SalesOrderStatus.PAYMENT_VERIFIED, world.db, SalesOrderStatus.CONFIRMED) is None)

    # Only orders waiting on approval are touched.
    world = World()
    waiting_order = make_order(world, "Dealer", advance=30.0)
    done_order = make_order(world, "Dealer", advance=30.0)
    rejected_order = make_order(world, "Dealer", advance=30.0)
    waiting = old_approval(world, waiting_order, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    approved = old_approval(world, done_order, [("AVP", True), ("CEO", True), (FOUNDER, True)])
    approved.status = ApprovalStatus.APPROVED
    rejected = old_approval(world, rejected_order, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    rejected.status = ApprovalStatus.REJECTED
    proposal = SalesApproval(
        document_type="QUOTATION", document_id=99, document_number="QT-1", price_type="ECP", discount_percent=25.0,
        status=ApprovalStatus.PENDING, current_step=0,
        steps=[{"role": r, "approver_id": None, "approver_name": None, "decision": None, "remarks": None, "decided_at": None} for r in ("AVP", "CEO", FOUNDER)],
        requested_by=world.users["am"].id, requested_by_name="Amit Verma",
    )
    orphan = SalesApproval(
        document_type=SALES_ORDER, document_id=424242, document_number="SO-GONE", price_type="ECP", discount_percent=0.0,
        status=ApprovalStatus.PENDING, current_step=0,
        steps=[{"role": FOUNDER, "approver_id": None, "approver_name": None, "decision": None, "remarks": None, "decided_at": None}],
        requested_by=world.users["am"].id, requested_by_name="Amit Verma",
    )
    world.db.add_all([proposal, orphan])
    world.db.commit()
    before = {row.id: (row.status, [dict(s) for s in row.steps]) for row in (approved, rejected, proposal, orphan)}

    with mail_only():
        report = ApprovalService.realign_pending(world.db)

    for row in (approved, rejected, proposal, orphan):
        world.db.refresh(row)

    check("an approved request is left as it was", (approved.status, approved.steps) == before[approved.id])
    check("a rejected one too", (rejected.status, rejected.steps) == before[rejected.id])
    check("a proposal's is not an order's: left alone", (proposal.status, proposal.steps) == before[proposal.id])
    check("an approval whose order is gone is skipped, and said", (orphan.status, orphan.steps) == before[orphan.id]
          and any(line["approval_id"] == orphan.id and line["outcome"].startswith("skipped") for line in report), str(report))
    check("only the order waiting on approval moved", [step["role"] for step in waiting.steps] == ["AVP", "CEO"], str(waiting.steps))

    # Looking before acting changes nothing; acting twice changes nothing more.
    world = World()
    order = make_order(world, "Dealer", advance=0.0)
    approval = old_approval(world, order, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    snapshot = (approval.status, approval.current_step, [dict(s) for s in approval.steps], order.status)

    with mail_only() as sent:
        looked = ApprovalService.realign_pending(world.db, apply=False)

    world.db.refresh(approval)
    world.db.refresh(order)
    check("a look-only run reports what it would do", looked and looked[0]["outcome"] == "now with the Founder", str(looked))
    check("and changes nothing, writes to nobody", (approval.status, approval.current_step, approval.steps, order.status) == snapshot and sent == [])

    with mail_only() as sent:
        ApprovalService.realign_pending(world.db)
        again = ApprovalService.realign_pending(world.db)

    check("run again, everything is already right", [line["outcome"] for line in again] == ["unchanged"], str(again))
    check("and the Founder was written to once, not twice", sum(1 for m in sent if "founder" in world.keys_for_addresses(m["to"])) == 1, str(len(sent)))
    check("one Activity History entry, not two", len([a for a in activities_of(world, order) if a.action == "Approval Re-aligned"]) == 1)

    # One failing order does not stop the rest, and is said.
    world = World()
    bad = make_order(world, "Dealer", advance=0.0)
    good = make_order(world, "Dealer", advance=0.0)
    bad_approval = old_approval(world, bad, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    good_approval = old_approval(world, good, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    real = SalesOrderService.record_activity

    def flaky(db, order, *args, **kwargs):
        if order.id == bad.id:
            raise RuntimeError("the activity table is down")
        return real(db, order, *args, **kwargs)

    with mail_only(), patch.object(SalesOrderService, "record_activity", staticmethod(flaky)):
        report = ApprovalService.realign_pending(world.db)

    world.db.refresh(bad_approval)
    world.db.refresh(good_approval)
    outcomes = {line["approval_id"]: line["outcome"] for line in report}
    check("the one that failed is reported as failed", outcomes[bad_approval.id].startswith("FAILED"), str(outcomes))
    check("and left as it was", [s["role"] for s in bad_approval.steps] == ["AVP", "CEO", FOUNDER])
    check("the next one was still moved", [s["role"] for s in good_approval.steps] == [FOUNDER], str(good_approval.steps))

    # A failure after the new steps were saved is said to be exactly that.
    world = World()
    order = make_order(world, "Dealer", advance=0.0)
    approval = old_approval(world, order, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    import app.services.approval_service as approval_module

    with mail_only(), patch.object(approval_module.ApprovalService, "_announce", staticmethod(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the mail queue is down")))):
        report = ApprovalService.realign_pending(world.db)

    world.db.refresh(approval)
    check("a follow-up that fails after the save is reported as failed AFTER saving, not as 'left as it was'",
          report[0]["outcome"].startswith("FAILED after saving"), str(report))
    check("and the saved steps stand", [s["role"] for s in approval.steps] == [FOUNDER], str(approval.steps))

    # An approval whose raiser has been deleted is still moved, for nobody in particular.
    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    approval = old_approval(world, order, [("AVP", False), ("CEO", False), (FOUNDER, False)])
    approval.requested_by = None
    world.db.commit()

    with mail_only():
        report = ApprovalService.realign_pending(world.db)

    world.db.refresh(approval)
    check("an approval whose raiser is gone is still moved onto the rule", [s["role"] for s in approval.steps] == ["AVP", "CEO"], str(report))

    # The deploy step: once only, and not marked done if anything failed.
    import apply_release_setup as release

    world = World()
    order = make_order(world, "Dealer", advance=30.0)
    approval = old_approval(world, order, [("AVP", False), ("CEO", False), (FOUNDER, False)])

    with mail_only():
        first = release.pending_sales_approvals(world.db)
        approval_roles = [s["role"] for s in approval.steps]
        second = release.pending_sales_approvals(world.db)

    check("the release step moves it", "1 pending order(s) looked at, 1 moved" in first and approval_roles == ["AVP", "CEO"], f"{first} {approval_roles}")
    check("and does nothing the second time", second == "already done", second)

    world = World()
    order = make_order(world, "Dealer", advance=0.0)
    old_approval(world, order, [("AVP", False), (FOUNDER, False)])

    try:
        with mail_only(), patch.object(SalesOrderService, "record_activity", staticmethod(lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))):
            release.pending_sales_approvals(world.db)

        failed_run = None
    except RuntimeError as failure:
        failed_run = str(failure)

    check("a failure makes the step fail, so the release script counts it and does not end on 'all applied'",
          failed_run is not None and "could not be moved" in failed_run and "Not marked done" in failed_run, str(failed_run))
    check("and the step is not marked done, so the next run tries again",
          world.db.query(AppSetting).filter(AppSetting.key == "pending_sales_approvals_realigned").first() is None)


def main() -> int:
    the_advance_decides()
    the_reason_says_so()
    real_approvals()
    deciding()
    the_guard()
    editing_the_advance()
    configurable()
    refusing_a_bad_list()
    roles_and_access()
    realigning_pending()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All advance approval checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
