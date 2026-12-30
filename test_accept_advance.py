"""The business coordinator's advance check, at its edges.

FulfilmentDeskService.accept_advance takes the figure the coordinator typed and
holds it to the order's payment terms:

    advance above 0%  ->  at least the calculated amount (value x percent),
                          never nothing, however small the order; more is
                          taken, up to what the order is worth
    advance of 0%     ->  nothing is asked, so 0 is taken; anything received
                          is recorded
    legacy (no %)     ->  the standard 30%

Fifty paise either side of a figure is rounding, not a decision. A number that
is not a number (NaN, infinity, text) or is below 0 is refused, and a refusal
writes nothing.

This runs the function itself on a throwaway in-memory database, with the
proforma invoice lookup and the write to the invoice replaced so that what is
recorded can be read back. The same rule, end to end through the API and the
desks that follow, is in test_access_rules.py section 6.

Run with:
    docker exec -w /app backend_app python test_accept_advance.py
"""

import sys
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import text

import app.services.fulfilment_desk_service as desk
from app.models.sales_order import SalesOrder
from app.services.fulfilment_desk_service import FulfilmentDeskService
from app.services.proforma_invoice_service import ProformaInvoiceService
from test_email_recipients import World

FAILURES: list[str] = []
INVOICE = SimpleNamespace(pi_number="PI-TEST-1")


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


def order_of(world: World, *, total, percent) -> SalesOrder:
    order = SalesOrder(
        order_number="SO-ADV-1",
        customer_name="Probe",
        status="CONFIRMED",
        grand_total=total,
        advance_percent=percent,
        creator_id=world.users["am"].id,
        items=[],
    )
    world.db.add(order)
    world.db.commit()
    world.db.refresh(order)
    return order


def accept(world: World, order, amount, *, invoice=INVOICE):
    """(outcome, what was written to the invoice): the note it returned, or the
    status and text of the refusal."""

    written: list[float] = []

    def record(inv, value, current_user, db):
        written.append(value)
        return inv

    with patch.object(desk, "_latest_invoice", lambda o, d: invoice), \
         patch.object(ProformaInvoiceService, "record_advance", staticmethod(record)):
        try:
            outcome = FulfilmentDeskService.accept_advance(order, amount, {"user_id": str(world.id_of("coordinator"))}, world.db)
        except HTTPException as refused:
            outcome = (refused.status_code, str(refused.detail))
        except Exception as crash:  # noqa: BLE001 - a crash is a failed check, not the end of the run
            outcome = ("crashed", repr(crash))

    return outcome, written


def refused(outcome) -> bool:
    return isinstance(outcome, tuple) and outcome[0] == 400


def thirty_percent() -> None:
    banner("1. Terms of 30% on an order of 10,000: 3,000 is the advance")

    world = World()
    order = order_of(world, total=10000.0, percent=30)

    outcome, written = accept(world, order, 3000)
    check("the calculated amount is accepted and written to the invoice", isinstance(outcome, str) and written == [3000.0], f"{outcome} {written}")
    check("and the note says what the terms ask", "30%" in outcome, str(outcome))

    for label, amount in (("more than asked", 3500), ("the whole order", 10000), ("50 paise short, which is rounding", 2999.60)):
        outcome, written = accept(world, order, amount)
        check(f"{label} is accepted", isinstance(outcome, str) and written == [float(amount)], f"{outcome} {written}")

    for label, amount in (("60 paise short", 2999.40), ("a hundred short", 2900), ("one rupee short", 2999), ("nothing", 0), ("no figure at all", None)):
        outcome, written = accept(world, order, amount)
        check(f"{label} is refused with what the terms ask, and nothing is written",
              refused(outcome) and "30%" in outcome[1] and "does not go on to Accounts" in outcome[1] and written == [], f"{outcome} {written}")

    outcome, _ = accept(world, order, 0)
    check("nothing says to enter the advance received", "Enter the advance received" in outcome[1], str(outcome))
    outcome, _ = accept(world, order, 2900)
    check("a short figure says it is short of the amount", "short of that" in outcome[1], str(outcome))

    for label, amount in (("negative", -5), ("not a number", float("nan")), ("infinity", float("inf")), ("text", "three thousand"), ("text that reads as nan", "nan")):
        outcome, written = accept(world, order, amount)
        check(f"{label} is refused, nothing written", refused(outcome) and written == [], f"{outcome} {written}")

    outcome, written = accept(world, order, 10000.40)
    check("50 paise over the order's worth is rounding and is accepted", isinstance(outcome, str) and written == [10000.40], f"{outcome} {written}")
    outcome, written = accept(world, order, 10000.60)
    check("60 paise over is more than the order is worth", refused(outcome) and "more than the order" in outcome[1] and written == [], f"{outcome} {written}")

    outcome, written = accept(world, order, 3000, invoice=None)
    check("with the proforma invoice missing it is refused, whatever the amount",
          refused(outcome) and "no proforma invoice" in outcome[1] and written == [], f"{outcome} {written}")


def no_percent_recorded() -> None:
    banner("2. An order from before the terms were recorded is on the standard 30%")

    world = World()
    order = order_of(world, total=10000.0, percent=30)

    # The model fills in 30 on insert; a row from before the terms were recorded
    # has NULL, which is what is being tested.
    world.db.execute(text("update sales_order set advance_percent = NULL where id = :i"), {"i": order.id})
    world.db.commit()
    world.db.refresh(order)
    check("the order really has no percent recorded", order.advance_percent is None, str(order.advance_percent))

    outcome, written = accept(world, order, 0)
    check("nothing is refused", refused(outcome) and written == [], str(outcome))
    outcome, written = accept(world, order, 2000)
    check("2,000 is short of 30%", refused(outcome) and "30%" in outcome[1] and written == [], str(outcome))
    outcome, written = accept(world, order, 3000)
    check("3,000 is accepted", isinstance(outcome, str) and written == [3000.0], f"{outcome} {written}")


def zero_percent() -> None:
    banner("3. Terms of 0%: nothing is asked, so 0 is accepted")

    world = World()
    order = order_of(world, total=10000.0, percent=0)

    outcome, written = accept(world, order, 0)
    check("0 is accepted", isinstance(outcome, str), str(outcome))
    check("and says that nothing was asked for", "No advance asked for" in outcome and "0%" in outcome, str(outcome))
    check("and nothing is written to the invoice", written == [], str(written))

    outcome, written = accept(world, order, None)
    check("no figure at all is the same as 0", isinstance(outcome, str) and written == [], f"{outcome} {written}")

    outcome, written = accept(world, order, 500)
    check("money that arrived anyway is recorded", isinstance(outcome, str) and written == [500.0], f"{outcome} {written}")

    for label, amount in (("negative", -1), ("not a number", float("nan")), ("more than the order is worth", 10001)):
        outcome, written = accept(world, order, amount)
        check(f"{label} is still refused", refused(outcome) and written == [], f"{outcome} {written}")

    outcome, written = accept(world, order, 0, invoice=None)
    check("0 with no proforma invoice is refused: accounts need the invoice either way",
          refused(outcome) and "no proforma invoice" in outcome[1] and written == [], f"{outcome} {written}")


def tiny_order() -> None:
    banner("4. An order worth a rupee: the tolerance must not let nothing through")

    world = World()
    order = order_of(world, total=1.0, percent=30)

    outcome, written = accept(world, order, 0)
    check("0 is refused on 30% terms even though 30 paise is inside the tolerance",
          refused(outcome) and written == [], f"{outcome} {written}")
    outcome, written = accept(world, order, 0.30)
    check("the calculated 30 paise is accepted", isinstance(outcome, str) and written == [0.30], f"{outcome} {written}")


def main() -> int:
    thirty_percent()
    no_percent_recorded()
    zero_percent()
    tiny_order()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All advance checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
