"""The figure on the order form, the figure on the saved order, and the
figure an approver is shown, are one figure.

An order's extended warranty cover is charged on the server, at the rate the
product holds for the chosen term. The form adds the same cover up from the
rates the server hands over - but those were keyed by serial number alone,
while a picked product's SKU is its model number. So the form found no rate,
showed a total without the cover, and the saved order (and the list, and the
approval) carried it: ₹1,00,300 typed, ₹1,09,386 stored.

This checks, on the numbers of that order:

  * the rates map offers a rate for every SKU the server charges cover for,
    and for none that it does not;
  * what the form would add up from that map is what the server stores;
  * an approval carries the order's own value and discount, whatever the
    form posted with the request;
  * and, while here, that a dealer order is priced and approved as one -
    the founder's alone - even when the form posts ECP with it.

It runs against a throwaway in-memory database and a stand-in price
catalogue, so the office database and Mongo are never touched, nothing needs
cleaning up, and no mail can leave.

Run with:
    docker exec -w /app backend_app python test_order_cover_and_approval_figures.py
"""

import sys
import time
from unittest.mock import patch

import app.services.sales_order_service as order_service
from app.models.sales_order import SalesOrder
from app.routes.warranty_term import get_warranty_rates
from app.services.approval_service import ApprovalService
from app.services.sales_order_service import (
    compute_order_totals,
    warranty_uplift_for_sku,
)
from test_email_recipients import World

FAILURES: list[str] = []

#: The model number a picked product carries as its SKU, and a serial of one
#: of its units. Inventory holds one record per serial; the catalogue keys
#: both.
MODEL = '75" CPX-YS 3576'
SERIAL = "SN-75-0001"

PANEL_COVER = {"5 Years": {"mode": "PERCENT", "rate": 10}}
BRACKET_COVER = {"3 Years": {"mode": "AMOUNT", "rate": 2500}}

#: Shaped as sales_order_service._catalogue() builds it.
CATALOGUE = {
    SERIAL: {"hsn": "84714190", "dtp": 78000.0, "ecp": 85000.0, "warranty_rates": PANEL_COVER, "type": "IFP"},
    MODEL.upper(): {"hsn": "84714190", "dtp": 78000.0, "ecp": 85000.0, "warranty_rates": PANEL_COVER, "type": "IFP"},
    "BRACKET-1": {"hsn": "", "dtp": 0.0, "ecp": 4000.0, "warranty_rates": BRACKET_COVER, "type": ""},
    "PLAIN-MODEL": {"hsn": "", "dtp": 0.0, "ecp": 9000.0, "warranty_rates": {}, "type": ""},
}

#: SO-00712, with the lines that need no catalogue: the panel at its dealer
#: price with a ₹77,000 selling price (a 1.28% discount, held unrounded as
#: the form holds it), and two lines typed by hand in place of the AI add-on
#: and the warranty term.
SELLING_DISCOUNT = (78000 - 77000) / 78000 * 100


def lines() -> list[dict]:
    return [
        {"sku": MODEL, "product": "Interactive Flat Panel", "model": MODEL, "rate": 78000, "price": 78000,
         "qty": 1, "quantity_case": 1, "discount": SELLING_DISCOUNT, "tax_rate": 18,
         "warranty_term": "5 Years"},
        {"sku": "HAND-AI", "product": "AI", "model": "AI", "rate": 700, "price": 700,
         "qty": 1, "quantity_case": 1, "discount": 100, "tax_rate": 18},
        {"sku": "HAND-TERM", "product": "Warranty", "model": "5 Years Warranty", "rate": 10000, "price": 10000,
         "qty": 1, "quantity_case": 1, "discount": 20, "tax_rate": 18},
    ]


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


def near(a, b, tolerance=0.01) -> bool:
    return abs(float(a) - float(b)) <= tolerance


def browser_total(rates: dict, items: list[dict], gst_percent: float = 18.0) -> float:
    """What the order form adds up: upliftFor() in warrantyTerms.ts and the
    order page's own subtotal, discount, GST and total, in the same order."""

    def uplift(item) -> float:
        entry = (rates.get(str(item["sku"]).upper()) or {}).get(item.get("warranty_term") or "")

        if not entry or not entry.get("rate"):
            return 0.0

        if entry["mode"] == "AMOUNT":
            return entry["rate"] * item["qty"]

        return item["price"] * item["qty"] * entry["rate"] / 100

    lined = [(item["price"] * item["qty"] + uplift(item), item["discount"]) for item in items]
    subtotal = sum(line for line, _ in lined)
    discount = sum(line * percent / 100 for line, percent in lined)
    taxable = subtotal - discount

    return taxable + taxable * gst_percent / 100


class FakeCatalogue:
    """Stand in for the Mongo-backed catalogue, so no database is read."""

    def __init__(self, catalogue):
        self.catalogue = catalogue

    def __enter__(self):
        self._by_sku = patch.object(order_service, "_CATALOGUE_BY_SKU", self.catalogue)
        self._read_at = patch.object(order_service, "_CATALOGUE_READ_AT", time.monotonic())
        self._by_sku.start()
        self._read_at.start()

    def __exit__(self, *exc):
        self._read_at.stop()
        self._by_sku.stop()


def rates_map() -> dict:
    return get_warranty_rates(db=None, current_user=None)["data"]


# ----------------------------------------------------------------------
# 1. The rates the form is given
# ----------------------------------------------------------------------
def rates_follow_the_server() -> None:
    banner("1. The rates map offers what the server charges for")

    with FakeCatalogue(CATALOGUE):
        rates = rates_map()

        check("a serial number is in the map", SERIAL in rates, str(sorted(rates)))
        check("so is the model number a picked product carries as its SKU", MODEL.upper() in rates, str(sorted(rates)))
        check("a product with no cover rates is left out", "PLAIN-MODEL" not in rates, str(sorted(rates)))
        check("as is a SKU the catalogue does not know", "HAND-AI" not in rates)
        check("the rates are handed over as held", rates.get(MODEL.upper()) == PANEL_COVER, str(rates.get(MODEL.upper())))

        for sku in CATALOGUE:
            terms = rates.get(sku) or {}
            charged = {
                term: warranty_uplift_for_sku(sku, term, 1000.0, 2.0)
                for term in ("5 Years", "3 Years")
            }
            offered = {term for term in terms}
            billed = {term for term, amount in charged.items() if amount > 0}

            check(
                f"{sku}: a rate is offered for exactly the terms the server bills",
                offered == billed,
                f"offered {sorted(offered)}, billed {sorted(billed)}",
            )

        check(
            "a percentage rate is the same sum on both sides",
            near(warranty_uplift_for_sku(MODEL, "5 Years", 78000, 1), 7800),
        )
        check(
            "and a per-unit amount is too",
            near(warranty_uplift_for_sku("BRACKET-1", "3 Years", 4000, 2), 5000),
        )

    with FakeCatalogue({}):
        check("with the catalogue unreadable the map is empty, as it was", rates_map() == {})


# ----------------------------------------------------------------------
# 2. The total, typed and stored
# ----------------------------------------------------------------------
def total_typed_is_total_stored() -> None:
    banner("2. The total on the form is the total that is stored")

    with FakeCatalogue(CATALOGUE):
        rates = rates_map()
        shown = browser_total(rates, lines())

        stored_lines = lines()
        totals = compute_order_totals(stored_lines, price_type="DP")

        check("the form adds the cover up", near(shown, 109386, 0.5), f"form {shown:.2f}")
        check("the saved order carries it", near(totals["grand_total"], 109386, 0.5), f"stored {totals['grand_total']}")
        check("so the two agree to the paisa", near(shown, totals["grand_total"]), f"form {shown:.2f} vs stored {totals['grand_total']}")

        check("subtotal includes the panel's cover", near(totals["total_amount"], 96500), str(totals["total_amount"]))
        check("the discount is taken on the line with its cover", near(totals["discount_amount"], 3800), str(totals["discount_amount"]))
        check("taxable amount", near(totals["taxable_amount"], 92700), str(totals["taxable_amount"]))
        check("GST on that", near(totals["gst_amount"], 16686), str(totals["gst_amount"]))

        # What the form showed before: no cover, so 88,700 and ₹1,00,300.
        without_cover = browser_total({}, lines())
        check("without the cover the form showed ₹1,00,300", near(without_cover, 100300, 0.5), f"{without_cover:.2f}")
        check(
            "the gap that was reported is the cover, with its share of discount and GST",
            near(totals["grand_total"] - without_cover, 9086, 0.5),
            f"{totals['grand_total'] - without_cover:.2f}",
        )

        # The same through the line carrying a per-unit amount rate.
        bracket = [{"sku": "BRACKET-1", "rate": 4000, "price": 4000, "qty": 2, "quantity_case": 2,
                    "discount": 0, "tax_rate": 18, "warranty_term": "3 Years"}]
        stored = compute_order_totals(bracket, price_type="DP")["grand_total"]
        check(
            "a per-unit cover agrees too",
            near(browser_total(rates, bracket), stored),
            f"form {browser_total(rates, bracket):.2f} vs stored {stored}",
        )

        # A standard-term line (no cover chosen) is the sum of its lines on both sides.
        plain = [{"sku": "PLAIN-MODEL", "rate": 9000, "price": 9000, "qty": 1, "quantity_case": 1,
                  "discount": 0, "tax_rate": 18, "warranty_term": "Standard"}]
        check(
            "a line with no cover agrees",
            near(browser_total(rates, plain), compute_order_totals(plain, price_type="DP")["grand_total"]),
        )


# ----------------------------------------------------------------------
# 3. What the approval carries
# ----------------------------------------------------------------------
def make_order(world: World, customer_type, *, grand_total=109386.0, discount_amount=3800.0, marked_up=False):
    order = SalesOrder(
        customer_name="Probe",
        customer_type=customer_type,
        status="DRAFT",
        grand_total=grand_total,
        discount_amount=discount_amount,
        items=[{
            "sku": MODEL, "rate": 78000, "price": 78000, "qty": 1, "quantity_case": 1,
            "discount": SELLING_DISCOUNT, "marked_up": marked_up, "list_price": 78000,
        }],
    )
    world.db.add(order)
    world.db.commit()
    world.db.refresh(order)
    return order


def raise_it(world: World, order, *, price_type="ECP", document_value=100300.0, discount_amount=3700.0):
    """Send it up the way the form does: it posts ECP and its own figures."""

    with patch.object(ApprovalService, "_announce", lambda *a, **k: None), \
         patch.object(ApprovalService, "_hold_document", lambda *a, **k: None):
        return ApprovalService.request(
            "SALES_ORDER", order.id, document_number="SO-X", price_type=price_type,
            discount_percent=4.17, discount_amount=discount_amount, orc_percent=None, orc_amount=None,
            document_value=document_value, remarks=None,
            current_user={"user_id": str(world.users["am"].id)}, db=world.db,
        )


def approval_carries_the_order() -> None:
    banner("3. An approval carries the order's own value and discount")

    world = World()
    approval = raise_it(world, make_order(world, "Dealer"))

    check("an approval was raised", approval is not None)
    check(
        "the order value is the order's, not the form's",
        approval is not None and near(approval.document_value, 109386),
        str(approval and approval.document_value),
    )
    check(
        "so is the discount amount",
        approval is not None and near(approval.discount_amount, 3800),
        str(approval and approval.discount_amount),
    )

    world = World()
    approval = raise_it(world, make_order(world, "Dealer"), document_value=None, discount_amount=None)
    check(
        "a form that posted nothing still gets the order's value",
        approval is not None and near(approval.document_value, 109386),
        str(approval and approval.document_value),
    )


# ----------------------------------------------------------------------
# 4. Dealer orders
# ----------------------------------------------------------------------
def dealer_orders() -> None:
    banner("4. A dealer order is priced and approved as one, whatever the form posts")

    for customer_type in ("Dealer", "dealer", " Dealer ", "Distributor"):
        world = World()
        approval = raise_it(world, make_order(world, customer_type), price_type="ECP")
        got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
        check(f"{customer_type!r}: dealer price, the founder alone", got == ("DP", ["Founder"]), str(got))

    world = World()
    approval = raise_it(world, make_order(world, "End Customer"), price_type="DP")
    got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
    check(
        "an end customer is end customer price, up the line, even if the form posts DP",
        got == ("ECP", ["AVP", "CEO", "Founder"]),
        str(got),
    )

    world = World()
    approval = raise_it(world, make_order(world, None), price_type="DP")
    got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
    check(
        "an order with no customer type is treated as an end customer",
        got == ("ECP", ["AVP", "CEO", "Founder"]),
        str(got),
    )

    # The prices themselves come from the dealer list too.
    with FakeCatalogue(CATALOGUE):
        dealer = compute_order_totals(
            [{"sku": MODEL, "rate": 1, "price": 1, "qty": 1, "quantity_case": 1, "discount": 0}],
            price_type="DP",
        )
        end_customer = compute_order_totals(
            [{"sku": MODEL, "rate": 1, "price": 1, "qty": 1, "quantity_case": 1, "discount": 0}],
            price_type="ECP",
        )
    check("a dealer line is priced from the dealer list", near(dealer["total_amount"], 78000), str(dealer["total_amount"]))
    check("an end customer line from the end customer list", near(end_customer["total_amount"], 85000), str(end_customer["total_amount"]))


def main() -> int:
    rates_follow_the_server()
    total_typed_is_total_stored()
    approval_carries_the_order()
    dealer_orders()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All figure checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
