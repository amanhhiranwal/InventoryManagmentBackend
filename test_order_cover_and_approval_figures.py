"""What an order is worth is what its lines say, and an approval says so too.

A warranty is sold as a line of its own, priced from the Warranty Terms
master. The Warranty on a product line is a label. Products used to carry a
rate per term as well - 4 Years at 5%, 5 Years at 10% - charged on top of
the line, so the same cover was paid for twice, and on SO-00712 the form
showed ₹1,00,300 while the saved order, the list and the approval carried
₹1,09,386. A migration had copied each term's old rate onto every product,
so every item in the live catalogue held them.

This checks, on the numbers of that order:

  * a product line is priced at its price and nothing more, whatever term
    is picked on it and whatever rates the product still holds from before;
  * pricing an order or a proposal drops a cover figure an earlier save left
    on a line, while the proforma invoice still bills what its order agreed;
  * the rates endpoint the forms used to add cover up from is gone;
  * an approval carries the order's own value and discount, whatever the
    form posted with the request;
  * and that a dealer order is priced as one - on the dealer list - even
    when the form posts ECP with it. Who signs it follows from its advance
    payment, like every other order's (see test_advance_approval_chain.py).

It runs against a throwaway in-memory database and a stand-in price
catalogue, so the office database and Mongo are never touched, nothing needs
cleaning up, and no mail can leave.

Run with:
    docker exec -w /app backend_app python test_order_cover_and_approval_figures.py
"""

import sys
import time
from unittest.mock import patch

import app.routes.warranty_term as warranty_term_routes
import app.services.sales_order_service as order_service
from app.models.sales_order import SalesOrder
from app.services.approval_service import ApprovalService
from app.services.quotation_service import compute_totals
from app.services.sales_order_service import compute_order_totals
from test_email_recipients import World

FAILURES: list[str] = []

#: The model number a picked product carries as its SKU, and a serial of one
#: of its units.
MODEL = '75" CPX-YS 3576'
SERIAL = "SN-75-0001"

#: What every product in the live catalogue still holds. Nothing reads it.
LEGACY_RATES = {
    "4 Years": {"mode": "PERCENT", "rate": 5},
    "5 Years": {"mode": "PERCENT", "rate": 10},
}
LEGACY_AMOUNTS = {"3 Years": {"mode": "AMOUNT", "rate": 2500}}

#: Shaped as sales_order_service._catalogue() builds it - plus the stale
#: ``warranty_rates`` the products in the database still carry, which the
#: catalogue no longer reads.
CATALOGUE = {
    SERIAL: {"hsn": "84714190", "dtp": 78000.0, "ecp": 85000.0, "warranty_rates": LEGACY_RATES, "type": "IFP"},
    MODEL.upper(): {"hsn": "84714190", "dtp": 78000.0, "ecp": 85000.0, "warranty_rates": LEGACY_RATES, "type": "IFP"},
    "BRACKET-1": {"hsn": "", "dtp": 0.0, "ecp": 4000.0, "warranty_rates": LEGACY_AMOUNTS, "type": ""},
}

#: SO-00712, with the lines that need no catalogue: the panel at its dealer
#: price with a ₹77,000 selling price (a 1.28% discount, held unrounded as
#: the form holds it), and two lines typed by hand in place of the AI add-on
#: and the warranty term.
SELLING_DISCOUNT = (78000 - 77000) / 78000 * 100


def lines(term: str = "5 Years") -> list[dict]:
    return [
        {"sku": MODEL, "product": "Interactive Flat Panel", "model": MODEL, "rate": 78000, "price": 78000,
         "qty": 1, "quantity_case": 1, "discount": SELLING_DISCOUNT, "tax_rate": 18,
         "warranty_term": term},
        {"sku": "HAND-AI", "product": "AI", "model": "AI", "rate": 700, "price": 700,
         "qty": 1, "quantity_case": 1, "discount": 100, "tax_rate": 18},
        {"sku": "HAND-TERM", "product": "Warranty", "model": "5 Years Warranty", "rate": 10000, "price": 10000,
         "qty": 1, "quantity_case": 1, "discount": 20, "tax_rate": 18},
    ]


def proposal_lines(term: str = "5 Years") -> list[dict]:
    """The same three lines as a proposal holds them (unit_price, quantity)."""

    return [
        {"sku": item["sku"], "unit_price": item["rate"], "quantity": 1,
         "discount": item["discount"], "warranty_term": item.get("warranty_term", "")}
        for item in lines(term)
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


# ----------------------------------------------------------------------
# 1. The total is the lines
# ----------------------------------------------------------------------
def a_product_line_is_priced_at_its_price() -> None:
    banner("1. A product line is priced at its price and nothing more")

    with FakeCatalogue(CATALOGUE):
        totals = compute_order_totals(lines(), price_type="DP")

        check("subtotal is the three lines as priced", near(totals["total_amount"], 88700), str(totals["total_amount"]))
        check("discount is each line's own", near(totals["discount_amount"], 3700), str(totals["discount_amount"]))
        check("taxable amount", near(totals["taxable_amount"], 85000), str(totals["taxable_amount"]))
        check("GST on that", near(totals["gst_amount"], 15300), str(totals["gst_amount"]))
        check(
            "the total is the ₹1,00,300 the form shows",
            near(totals["grand_total"], 100300),
            str(totals["grand_total"]),
        )

        for term in ("3 Years", "4 Years", "5 Years", "", "Standard"):
            again = compute_order_totals(lines(term), price_type="DP")
            check(
                f"picking {term or 'no term'!r} on the panel adds nothing",
                near(again["grand_total"], 100300),
                str(again["grand_total"]),
            )

        bracket = [{"sku": "BRACKET-1", "rate": 4000, "price": 4000, "qty": 2, "quantity_case": 2,
                    "discount": 0, "tax_rate": 18, "warranty_term": "3 Years"}]
        check(
            "a per-unit amount left on the product adds nothing either",
            near(compute_order_totals(bracket, price_type="DP")["grand_total"], 8000 * 1.18),
        )

        check(
            "an end customer's order is priced the same way: the term still adds nothing",
            near(
                compute_order_totals(lines("5 Years"), price_type="ECP")["grand_total"],
                compute_order_totals(lines("Standard"), price_type="ECP")["grand_total"],
            ),
        )


def stored_cover_is_dropped_when_repriced() -> None:
    banner("2. A cover figure an earlier save left on a line goes when it is priced again")

    with FakeCatalogue(CATALOGUE):
        stale = lines()
        stale[0]["warranty_uplift"] = 7800.0

        totals = compute_order_totals(stale, price_type="DP")

        check("an order: the total is the lines", near(totals["grand_total"], 100300), str(totals["grand_total"]))
        check("and the figure is gone from the line", "warranty_uplift" not in stale[0], str(stale[0]))

        # A proposal.
        proposal = proposal_lines()
        proposal[0]["warranty_uplift"] = 7800.0

        quoted = compute_totals(proposal, price_type="DP")

        check("a proposal: the total is the lines", near(quoted["total_payable"], 100300), str(quoted["total_payable"]))
        check("and the figure is gone from its line", "warranty_uplift" not in proposal[0], str(proposal[0]))

        quoted_plain = compute_totals(proposal_lines(), price_type="DP")
        check(
            "a proposal's picked term adds nothing",
            near(quoted_plain["total_payable"], 100300),
            str(quoted_plain["total_payable"]),
        )

        # The proforma invoice bills what its order agreed, with no price
        # list: an order priced before this changed carries a figure, and its
        # proforma has to bill what that order's total included.
        old_order = [{"sku": "HAND-1", "rate": 50000, "price": 50000, "qty": 1, "quantity_case": 1,
                      "discount": 0, "warranty_uplift": 5000.0}]
        billed = compute_order_totals(old_order, price_type=None)

        check("a proforma bills the figure its order carries", near(billed["total_amount"], 55000), str(billed["total_amount"]))
        check("and keeps it on the line", old_order[0].get("warranty_uplift") == 5000.0, str(old_order[0]))

        new_order = [{"sku": "HAND-1", "rate": 50000, "price": 50000, "qty": 1, "quantity_case": 1, "discount": 0}]
        check(
            "an order with none bills none",
            near(compute_order_totals(new_order, price_type=None)["total_amount"], 50000),
        )


def the_rates_endpoint_is_gone() -> None:
    banner("3. The forms no longer fetch per-product cover rates")

    paths = [getattr(route, "path", "") for route in warranty_term_routes.router.routes]

    check("there is no /rates route", not any(path.endswith("/rates") for path in paths), str(paths))
    check(
        "the Warranty Terms master's own routes are still there",
        any(path.rstrip("/") == "/warranty-terms" for path in paths),
        str(paths),
    )


# ----------------------------------------------------------------------
# 4. What the approval carries
# ----------------------------------------------------------------------
def make_order(world: World, customer_type, *, grand_total=100300.0, discount_amount=3700.0, marked_up=False):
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


def raise_it(world: World, order, *, price_type="ECP", document_value=99999.0, discount_amount=1.0):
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
    banner("4. An approval carries the order's own value and discount")

    world = World()
    approval = raise_it(world, make_order(world, "Dealer"))

    check("an approval was raised", approval is not None)
    check(
        "the order value is the order's, not the form's",
        approval is not None and near(approval.document_value, 100300),
        str(approval and approval.document_value),
    )
    check(
        "so is the discount amount",
        approval is not None and near(approval.discount_amount, 3700),
        str(approval and approval.discount_amount),
    )

    world = World()
    approval = raise_it(world, make_order(world, "Dealer"), document_value=None, discount_amount=None)
    check(
        "a form that posted nothing still gets the order's value",
        approval is not None and near(approval.document_value, 100300),
        str(approval and approval.document_value),
    )


# ----------------------------------------------------------------------
# 5. Dealer orders
# ----------------------------------------------------------------------
def dealer_orders() -> None:
    banner("5. A dealer order is priced as one, whatever the form posts")

    for customer_type in ("Dealer", "dealer", " Dealer ", "Distributor"):
        world = World()
        approval = raise_it(world, make_order(world, customer_type), price_type="ECP")
        got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
        check(
            f"{customer_type!r}: dealer price; the 30% advance sends it to the AVP then the CEO, not the founder",
            got == ("DP", ["AVP", "CEO"]),
            str(got),
        )

    world = World()
    approval = raise_it(world, make_order(world, "End Customer"), price_type="DP")
    got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
    check(
        "an end customer is end customer price, even if the form posts DP; same signatures as a dealer",
        got == ("ECP", ["AVP", "CEO"]),
        str(got),
    )

    world = World()
    approval = raise_it(world, make_order(world, None), price_type="DP")
    got = (approval.price_type, [s["role"] for s in approval.steps]) if approval else None
    check(
        "an order with no customer type is treated as an end customer",
        got == ("ECP", ["AVP", "CEO"]),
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
    a_product_line_is_priced_at_its_price()
    stored_cover_is_dropped_when_repriced()
    the_rates_endpoint_is_gone()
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
