"""A dealer order is the founder's alone, however it is priced or raised.

Dealer price is a transfer price, so the question on a dealer order is not
how much has been given away but whether the business sells through the
channel at all - which is the founder's call. "Dealer" is every customer
type but an End Customer: distributor, OEM and corporate are bought through
at the transfer price too.

A line sold above its list price climbs by the raiser's rank on an end
customer's order. It used to do the same on a dealer's, which sent a dealer
order to the AVP, the CEO and the founder (or the CEO and the founder) when
nothing about the price was the AVP's or the CEO's to decide. This holds the
dealer rule ahead of the marked-up one and keeps the marked-up rule exactly
as it was for end customers.

The first half asks the rule directly. The second raises real approvals
through ApprovalService against a throwaway in-memory database - no office
database, no mail (the announcement is replaced), nothing to clean up.

Run with:
    docker exec -w /app backend_app python test_dealer_approval_chain.py
"""

import sys
from unittest.mock import patch

from app.core.approvals import FOUNDER, PriceType, chain_for_raiser, describe_chain
from app.models.sales_order import SalesOrder
from app.services.approval_service import ApprovalService
from test_email_recipients import World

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


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


def chain(price_type, raiser, *, discount=0.0, marked_up=False):
    roles, is_super_admin = RAISERS[raiser]

    return chain_for_raiser(
        price_type, discount, roles, is_super_admin, None, SALES_ORDER, above_list_price=marked_up
    )


# ----------------------------------------------------------------------
# 1. The rule
# ----------------------------------------------------------------------
def dealer_price_is_the_founders() -> None:
    banner("1. Dealer price: the founder alone, marked up or not")

    for raiser in RAISERS:
        expected = [] if raiser in ("Founder", "super admin") else [FOUNDER]

        for discount in (0.0, 8.0, 100.0):
            for marked_up in (False, True):
                got = chain(PriceType.DP, raiser, discount=discount, marked_up=marked_up)
                check(
                    f"{raiser}, {discount:g}% discount, {'marked up' if marked_up else 'not marked up'}: {expected or 'nobody'}",
                    got == expected,
                    f"got {got}",
                )


def end_customer_price_is_unchanged() -> None:
    banner("2. End customer price: by rank when marked up, by band otherwise, as before")

    marked = {
        "Area Manager": ["AVP", "CEO", "Founder"],
        "Zonal Head": ["AVP", "CEO", "Founder"],
        "AVP": ["CEO", "Founder"],
        "CEO": ["Founder"],
        "Founder": [],
        "super admin": [],
    }

    for raiser, expected in marked.items():
        got = chain(PriceType.ECP, raiser, marked_up=True)
        check(f"{raiser} marked up: {expected or 'nobody'}", got == expected, f"got {got}")

    check("an Area Manager's 8% goes up the whole line", chain(PriceType.ECP, "Area Manager", discount=8) == ["AVP", "CEO", "Founder"])
    check("an Area Manager at list price needs nobody", chain(PriceType.ECP, "Area Manager") == [])
    check("an AVP's 8% is their own to give", chain(PriceType.ECP, "AVP", discount=8) == [])
    check("an AVP's 15% goes to the CEO and the founder", chain(PriceType.ECP, "AVP", discount=15) == ["CEO", "Founder"])


def reason_follows_the_chain() -> None:
    banner("3. The reason given says what actually decided it")

    dealer = describe_chain(PriceType.DP, 0.0, None, SALES_ORDER, [FOUNDER], "Sidhartha", True)
    check("a marked-up dealer order: it is the founder's call", "founder's call" in dealer, dealer)
    check("and does not blame the list price", "list price" not in dealer, dealer)

    plain = describe_chain(PriceType.DP, 0.0, None, SALES_ORDER, [FOUNDER], "Sidhartha", False)
    check("a dealer order at list price: the same reason", "founder's call" in plain, plain)

    legacy = describe_chain(PriceType.DP, 0.0, None, SALES_ORDER, ["CEO", FOUNDER], "Lucky", True)
    check(
        "an approval already raised with rungs below the founder is still described as the marked-up order it was",
        "above its list price" in legacy and "CEO" in legacy,
        legacy,
    )

    end_customer = describe_chain(PriceType.ECP, 0.0, None, SALES_ORDER, ["AVP", "CEO", FOUNDER], "Sidhartha", True)
    check("an end customer's marked-up order: above its list price", "above its list price" in end_customer, end_customer)


# ----------------------------------------------------------------------
# 2. Real approvals
# ----------------------------------------------------------------------
def make_order(world: World, customer_type, *, marked_up: bool) -> SalesOrder:
    order = SalesOrder(
        customer_name="Probe",
        customer_type=customer_type,
        status="DRAFT",
        grand_total=202960.0,
        discount_amount=0.0,
        items=[{
            "sku": "HAND-PANEL", "rate": 90000, "price": 90000, "qty": 2, "quantity_case": 2,
            "discount": 0, "marked_up": marked_up, "list_price": 85000,
        }],
    )
    world.db.add(order)
    world.db.commit()
    world.db.refresh(order)
    return order


def raise_it(world: World, order, raiser: str, *, price_type="ECP"):
    """Send it up the way the form does: it always posts ECP."""

    with patch.object(ApprovalService, "_announce", lambda *a, **k: None), \
         patch.object(ApprovalService, "_hold_document", lambda *a, **k: None):
        return ApprovalService.request(
            SALES_ORDER, order.id, document_number="SO-X", price_type=price_type,
            discount_percent=0.0, discount_amount=None, orc_percent=None, orc_amount=None,
            document_value=None, remarks=None,
            current_user={"user_id": str(world.users[raiser].id)}, db=world.db,
        )


def steps_of(approval):
    return None if approval is None else (approval.price_type, [s["role"] for s in approval.steps])


def real_approvals() -> None:
    banner("4. Raised for real: the stored chain")

    cases = [
        # (customer type, raiser key, marked up, price type, steps)
        ("Dealer", "am", True, "DP", ["Founder"]),
        ("Dealer", "avp", True, "DP", ["Founder"]),
        ("Dealer", "ceo", True, "DP", ["Founder"]),
        ("Dealer", "am", False, "DP", ["Founder"]),
        ("Corporate", "am", True, "DP", ["Founder"]),
        ("Corporate", "avp", True, "DP", ["Founder"]),
        ("Distributor", "avp", True, "DP", ["Founder"]),
        ("End Customer", "am", True, "ECP", ["AVP", "CEO", "Founder"]),
        ("End Customer", "avp", True, "ECP", ["CEO", "Founder"]),
        ("End Customer", "ceo", True, "ECP", ["Founder"]),
    ]

    for customer_type, raiser, marked_up, price_type, steps in cases:
        world = World()
        order = make_order(world, customer_type, marked_up=marked_up)
        got = steps_of(raise_it(world, order, raiser))
        label = f"{customer_type}, raised by the {raiser}, {'marked up' if marked_up else 'at list price'}"
        check(f"{label}: {price_type} {steps}", got == (price_type, steps), f"got {got}")

    # The founder's own dealer order has nobody above them.
    world = World()
    order = make_order(world, "Dealer", marked_up=True)
    check("the founder's own marked-up dealer order needs nobody", raise_it(world, order, "founder") is None)

    # And the founder is the only one who can decide it.
    world = World()
    order = make_order(world, "Dealer", marked_up=True)
    approval = raise_it(world, order, "avp")
    check("it waits on the founder", approval is not None and approval.steps[approval.current_step]["role"] == FOUNDER)
    check("and the approval records the marked-up line", approval is not None and bool(approval.above_list_price))


def main() -> int:
    dealer_price_is_the_founders()
    end_customer_price_is_unchanged()
    reason_follows_the_chain()
    real_approvals()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All dealer approval checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
