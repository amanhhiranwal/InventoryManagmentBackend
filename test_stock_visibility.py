"""Stock is shown to the CEO and the Founder, and to nobody else.

The Add Product pickers on the opportunity and the proposal never show
stock, to anyone. On the sales order page the CEO, the Founder and a super
admin are shown "N available" beside what is being ordered; an Area Manager,
a Zonal Head and an AVP pick any product and are never told how many there
are. The sales order PDF follows the same line: the copy asked of the CEO or
the Founder, and the one a CEO, a Founder or a super admin downloads, carries
an In Stock column; every other copy - the AVP's, Accounts', the
coordinator's, the stage letters - does not.

All of it is decided on the server, so this checks the responses and the
documents themselves, not what a page would draw:

  * who may be shown stock (read from the account, not from the token);
  * the pickers' catalogue: no stock key at all unless the caller may see it
    AND asked for the sales order page - and every product still listed, a
    zero-stock one included;
  * the PDF: the In Stock column, short-by, a line with no product, a stock
    read that fails (said on the page, never drawn as an empty shelf);
  * the approval mail: stock only on the CEO's and the Founder's asks;
  * the download: stock only for the CEO, the Founder and a super admin;
  * the letters after approval go out without it, as they did;
  * the desk's own view of one order: the shelf only for those who may see it and
    the two desks that work from it (production, logistics).

It runs on a throwaway in-memory database with the inventory read replaced
by a stand-in, so the office database and Mongo are never touched, nothing
needs cleaning up, and no mail can leave (the mailer is replaced and SMTP is
made to fail if anything reaches for it). All the addresses are mailinator
ones.

Run with:
    docker exec -w /app backend_app python test_stock_visibility.py
"""

import json
import logging
import re
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import reportlab.rl_config

# Uncompressed, so the words on a page can be read back out of the file.
reportlab.rl_config.pageCompression = 0

from fastapi import HTTPException  # noqa: E402

import app.services.fulfilment_notice as fulfilment_notice  # noqa: E402
from app.core.workflow_status import SalesOrderStatus  # noqa: E402
from app.models.sales_order import SalesOrder  # noqa: E402
from app.routes.inventory import picker_catalogue  # noqa: E402
from app.routes.order import download_order_pdf  # noqa: E402
from app.services import approval_service  # noqa: E402
from app.services.approval_service import ApprovalService  # noqa: E402
from app.services.email_service import EmailService  # noqa: E402
from app.services.inventory_service import InventoryService  # noqa: E402
from app.services.sales_order_pdf_service import (  # noqa: E402
    SalesOrderPDFService,
    sales_order_attachment,
)
from app.controllers.sales_order_controller import SalesOrderController  # noqa: E402
from app.services.stock_visibility_service import (  # noqa: E402
    approval_step_sees_stock,
    line_stock_key,
    lines_with_stock,
    user_sees_stock,
)
from test_email_recipients import World  # noqa: E402

FAILURES: list[str] = []

#: Who may be shown stock, and who may not, among the people World builds.
SEES = ["ceo", "founder", "admin"]
NEVER = ["am", "zonal", "avp", "coordinator", "accounts", "production", "logistics"]

#: What the shelf holds, as the aggregation would hand it back. 4721 is a
#: number nothing else in a response could be: if it turns up, stock leaked.
SHELF = [
    {"_id": "a", "name": '75" Interactive Flat Panel CPX', "model_number": '75" CPX-YS 3576',
     "product_type_code": "IFP", "category": "Display", "rate": 85000, "dtp_rate": 78000,
     "hsn_code": "84714190", "instock": 4721},
    {"_id": "b", "name": "OPS Module", "model_number": "OPS-I5",
     "product_type_code": "OPS", "category": "OPS", "rate": 45000, "dtp_rate": 41000,
     "hsn_code": "84714190", "instock": 4},
    {"_id": "c", "name": "Standee Stand", "model_number": "STANDEE-X",
     "product_type_code": "STANDEE", "category": "Standee", "rate": 99999, "dtp_rate": 90000,
     "hsn_code": "", "instock": 0},
    {"_id": "d", "name": "Cable Without A Model", "model_number": "",
     "product_type_code": "", "category": "General", "rate": 500, "dtp_rate": 400,
     "hsn_code": "", "instock": 12},
]

#: The order the PDFs and the approval asks carry. Quantities set against
#: the shelf above: enough, short, none at all, and a line with no product.
LINES = [
    {"sku": '75" CPX-YS 3576', "product": '75" Interactive Flat Panel CPX', "model": '75" CPX-YS 3576',
     "hsn": "84714190", "qty": 3, "quantity_case": 3, "rate": 85000, "discount": 0, "tax_rate": 18},
    {"sku": "OPS-I5", "product": "OPS Module", "model": "OPS-I5",
     "hsn": "84714190", "qty": 10, "quantity_case": 10, "rate": 45000, "discount": 0, "tax_rate": 18},
    {"sku": "STANDEE-X", "product": "Standee Stand", "model": "STANDEE-X",
     "qty": 1, "quantity_case": 1, "rate": 99999, "discount": 0, "tax_rate": 18},
    {"sku": "WARRANTY:4 Years", "product": "4 Years Warranty", "model": "4 Years Warranty",
     "qty": 3, "quantity_case": 3, "rate": 10000, "discount": 0, "tax_rate": 18},
]


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


#: A model all of whose units have been issued: the picker no longer offers it
#: (so it is not in SHELF), but it is still a product the business sells.
SOLD_OUT_MODEL = "sold-out-model-9"


class FakeShelf:
    """Stands in for the inventory collection: the aggregation's answer.

    The picker's catalogue (the pipeline that starts by dropping issued units)
    is answered with ``rows``; the one that lists every model ever stocked,
    issued or not, with those keys plus the sold-out one.
    """

    def __init__(self, rows):
        self.rows = rows

    def aggregate(self, pipeline):
        if pipeline and "$match" in pipeline[0]:
            return iter([dict(row) for row in self.rows])

        every = [(row["model_number"].strip() or row["name"].strip()).lower() for row in self.rows]
        return iter([{"_id": key} for key in [*every, SOLD_OUT_MODEL]])


def _no_smtp(*args, **kwargs):
    raise AssertionError("a real SMTP connection was attempted")


class Tap:
    def __init__(self):
        self.mails: list[dict] = []
        self.errors: list[str] = []


class _Handler(logging.Handler):
    def __init__(self, tap: Tap):
        super().__init__(level=logging.ERROR)
        self.tap = tap

    def emit(self, record):
        self.tap.errors.append(record.getMessage())


@contextmanager
def tapped(shelf=SHELF):
    """The mailer, the bell and the shelf replaced; SMTP made to fail."""

    tap = Tap()

    def fake_send(to, subject, text_body, html_body=None, cc=None, bcc=None, attachments=None):
        tap.mails.append({
            "to": [to] if isinstance(to, str) else list(to or []),
            "cc": list(cc or []),
            "subject": subject,
            "attachments": list(attachments or []),
        })
        return True

    handler = _Handler(tap)
    loggers = [
        logging.getLogger(approval_service.__name__),
        logging.getLogger(fulfilment_notice.__name__),
        logging.getLogger("app.services.sales_order_pdf_service"),
    ]

    for logger in loggers:
        logger.addHandler(handler)

    try:
        with patch.object(EmailService, "send", staticmethod(fake_send)), \
             patch("smtplib.SMTP", _no_smtp), \
             patch("smtplib.SMTP_SSL", _no_smtp), \
             patch.object(approval_service, "notify_users", lambda *a, **k: None), \
             patch.object(fulfilment_notice, "notify_users", lambda *a, **k: None), \
             patch.object(InventoryService, "items_col", FakeShelf(shelf)), \
             patch.object(ApprovalService, "_apply_to_document", staticmethod(lambda *a, **k: None)):
            yield tap
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def words(pdf: bytes) -> str:
    """Every string drawn on the PDF's pages, in order, joined by spaces."""

    text = pdf.decode("latin-1")
    drawn = re.findall(r"\(((?:[^()\\]|\\.)*)\)\s*Tj", text)

    return " ".join(re.sub(r"\\(.)", r"\1", piece) for piece in drawn)


def attached(mail: dict | None) -> str | None:
    """The words on the sales order PDF a mail carried, or None if it carried none."""

    if not mail or not mail["attachments"]:
        return None

    pdf = mail["attachments"][0]

    return words(pdf["content"]) if pdf.get("mime_type") == "application/pdf" else None


def as_user(world: World, key: str, **extra) -> dict:
    return {"user_id": str(world.id_of(key)), "is_super_admin": key == "admin", **extra}


def add_order(world: World) -> SalesOrder:
    order = SalesOrder(
        id=11,
        order_number="SO-TEST-11",
        customer_name="Test Customer Pvt Ltd",
        customer_type="Corporate",
        status="PENDING_APPROVAL",
        grand_total=900000.0,
        total_amount=900000.0,
        creator_id=world.users["am"].id,
        items=[dict(line) for line in LINES],
    )
    world.db.add(order)
    world.db.commit()
    world.db.refresh(order)

    return order


# ----------------------------------------------------------------------
# 1. Who may be shown stock
# ----------------------------------------------------------------------
def who_may_see_stock() -> None:
    banner("1. Who may be shown stock")

    world = World()

    for key in SEES:
        check(f"the {key} may", user_sees_stock(as_user(world, key), world.db))

    for key in NEVER:
        check(f"the {key} may not", not user_sees_stock(as_user(world, key), world.db))

    # The token is not what decides it: a claim in it is not an account.
    lie = {"user_id": str(world.id_of("am")), "is_super_admin": True, "roles": ["CEO", "Founder"]}
    check("an Area Manager whose token claims super admin and CEO may not", not user_sees_stock(lie, world.db))

    check("nobody signed in may not", not user_sees_stock(None, world.db))
    check("a token with no user may not", not user_sees_stock({}, world.db))
    check("a token for a user that does not exist may not",
          not user_sees_stock({"user_id": "00000000-0000-0000-0000-000000000000"}, world.db))

    gone = World(inactive=("ceo", "founder"))
    check("a deactivated CEO may not", not user_sees_stock(as_user(gone, "ceo"), gone.db))
    check("a deactivated Founder may not", not user_sees_stock(as_user(gone, "founder"), gone.db))

    approval = world.approval(["AVP", "CEO", "Founder"])

    for index, expected in ((0, False), (1, True), (2, True)):
        approval.current_step = index
        role = approval.steps[index]["role"]
        check(f"an approval waiting on the {role} step: {'stock' if expected else 'no stock'}",
              approval_step_sees_stock(approval) is expected)

    approval.current_step = 9
    check("a step that is not there: no stock", approval_step_sees_stock(approval) is False)
    check("an approval with no steps: no stock", approval_step_sees_stock(SimpleNamespace(steps=[], current_step=0)) is False)


# ----------------------------------------------------------------------
# 2. The pickers' catalogue
# ----------------------------------------------------------------------
def the_catalogue() -> None:
    banner("2. The pickers' catalogue: stock only where it may go")

    world = World()
    everyone = SEES + NEVER

    with tapped():
        for key in everyone:
            reply = picker_catalogue(purpose=None, current_user=as_user(world, key), db=world.db)
            rows = reply["data"]
            check(f"opportunity / proposal pickers ({key}): no stock key on any row",
                  rows and all("instock" not in row for row in rows), str(rows[:1]))
            check(f"opportunity / proposal pickers ({key}): says stock is not visible", reply["stock_visible"] is False)
            check(f"opportunity / proposal pickers ({key}): no stock number anywhere in the response",
                  "4721" not in json.dumps(reply) and "instock" not in json.dumps(reply))
            check(f"opportunity / proposal pickers ({key}): every product is listed, the empty one too",
                  len(rows) == len(SHELF) and any(row["model_number"] == "STANDEE-X" for row in rows), str(len(rows)))

        for key in SEES:
            reply = picker_catalogue(purpose="order", current_user=as_user(world, key), db=world.db)
            rows = {row["name"]: row for row in reply["data"]}
            check(f"sales order picker ({key}): stock is visible", reply["stock_visible"] is True)
            check(f"sales order picker ({key}): each row carries what the shelf holds",
                  {name: row.get("instock") for name, row in rows.items()}
                  == {row["name"]: row["instock"] for row in SHELF},
                  str({name: row.get("instock") for name, row in rows.items()}))

        for key in NEVER:
            reply = picker_catalogue(purpose="order", current_user=as_user(world, key), db=world.db)
            rows = reply["data"]
            check(f"sales order picker ({key}): no stock key on any row", rows and all("instock" not in row for row in rows))
            check(f"sales order picker ({key}): says stock is not visible", reply["stock_visible"] is False)
            check(f"sales order picker ({key}): no stock number anywhere in the response",
                  "4721" not in json.dumps(reply) and "instock" not in json.dumps(reply))
            check(f"sales order picker ({key}): the empty product is still listed, so it can be picked",
                  any(row["model_number"] == "STANDEE-X" for row in rows))

        # Asking for it from a token that only claims the role changes nothing.
        lie = {"user_id": str(world.id_of("am")), "is_super_admin": True}
        reply = picker_catalogue(purpose="order", current_user=lie, db=world.db)
        check("a forged super admin claim on an Area Manager's token is sent no stock",
              reply["stock_visible"] is False and all("instock" not in row for row in reply["data"]))

        gone = World(inactive=("ceo",))
        reply = picker_catalogue(purpose="order", current_user=as_user(gone, "ceo"), db=gone.db)
        check("a deactivated CEO is sent no stock", reply["stock_visible"] is False and all("instock" not in r for r in reply["data"]))

        # What each row says apart from stock is what it said before.
        reply = picker_catalogue(purpose="order", current_user=as_user(world, "am"), db=world.db)
        first = reply["data"][0]
        check("each row still carries its name, model, rates and HSN",
              {"name", "model_number", "product_type_code", "category", "rate", "dtp_rate", "hsn_code"} <= set(first), str(first))

        table = {row["model_number"] or row["name"]: row for row in reply["data"]}
        check("a product with no model is listed under its name", "Cable Without A Model" in table)


def the_sku_to_stock_map() -> None:
    banner("3. The shelf, by a line's SKU")

    with tapped():
        held = InventoryService.instock_by_sku()

    check("keyed by model number, lower-cased", held.get('75" cpx-ys 3576') == 4721.0 and held.get("ops-i5") == 4.0, str(held))
    check("a product with no model number is keyed by its name", held.get("cable without a model") == 12.0, str(held))
    check("a product with nothing on the shelf is there, at zero", held.get("standee-x") == 0.0, str(held))
    check("a warranty term is not on the shelf", "warranty:4 years" not in held)
    check("a model with every unit issued is still a product, at zero", held.get(SOLD_OUT_MODEL) == 0.0, str(held.get(SOLD_OUT_MODEL)))
    check("a key nobody ever stocked is not there", "never-stocked" not in held)
    check("and the sold-out one does not change what the others read",
          held.get('75" cpx-ys 3576') == 4721.0 and held.get("ops-i5") == 4.0)


# ----------------------------------------------------------------------
# 4. The PDF
# ----------------------------------------------------------------------
def the_pdf() -> None:
    banner("4. The sales order PDF")

    world = World()
    order = add_order(world)

    with tapped() as tap:
        plain = words(SalesOrderPDFService.render(order, world.db))
        by_default = words(sales_order_attachment(order.id, world.db)[0]["content"])
        shown = words(SalesOrderPDFService.render(order, world.db, include_stock=True))

    check("by default there is no In Stock column", "In Stock" not in plain, plain[-300:])
    check("an attachment made without being told is without stock", "In Stock" not in by_default)
    check("the products and totals are on it as before", "Products & Order Items" in plain and "Sales Order Value:" in plain)
    check("asked for, there is an In Stock column", "In Stock" in shown)
    check("a line the shelf covers shows what it holds", "4721" in shown)
    check("a line the shelf cannot cover says by how many (4 held, 10 ordered)", "short by 6" in shown, shown[-400:])
    check("a product with none on the shelf says by how many (0 held, 1 ordered)", "short by 1" in shown)
    check("the note says what In Stock is", "In Stock is what the shelf held" in shown)
    check("a line that is not a product (the warranty) has no stock figure beside it", shown.count("short by") == 2)
    check("nothing went wrong behind the scenes", tap.errors == [], str(tap.errors))

    for number in ("4721", "short by"):
        check(f"'{number}' is not on the copy without stock", number not in plain)

    # A stock read that fails is said on the page, never drawn as a bare shelf.
    with tapped() as tap, patch.object(InventoryService, "instock_by_sku", classmethod(
            lambda cls: (_ for _ in ()).throw(RuntimeError("inventory is down")))):
        broken = words(SalesOrderPDFService.render(order, world.db, include_stock=True))

    check("when the shelf cannot be read the order is still drawn", "Products & Order Items" in broken)
    check("and every line says n/a rather than 0", "n/a" in broken and "short by" not in broken, broken[-300:])
    check("and the page says stock could not be read", "Stock could not be read" in broken)
    check("and the failure is in the log, not swallowed", any("Could not read stock" in e for e in tap.errors), str(tap.errors))


# ----------------------------------------------------------------------
# 5. The approval asks
# ----------------------------------------------------------------------
def the_approval_asks() -> None:
    banner("5. The approval ask carries stock on the CEO's and the Founder's steps only")

    world = World()
    add_order(world)
    approval = world.approval(["AVP", "CEO", "Founder"])

    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        ask = tap.mails[-1]
        check("AVP's ask: goes to the AVP", world.keys_for_addresses(ask["to"]) == {"avp"}, str(ask["to"]))
        check("AVP's ask: carries the order", attached(ask) is not None and "Products & Order Items" in attached(ask))
        check("AVP's ask: without stock", "In Stock" not in attached(ask) and "4721" not in attached(ask))

        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        ask = tap.mails[-1]
        check("CEO's ask: goes to the CEO", world.keys_for_addresses(ask["to"]) == {"ceo"}, str(ask["to"]))
        check("CEO's ask: carries stock", "In Stock" in (attached(ask) or "") and "4721" in attached(ask), str(attached(ask))[-200:])
        check("CEO's ask: and what falls short", "short by 6" in attached(ask))

        ApprovalService.decide(approval.id, True, None, as_user(world, "ceo"), world.db)
        ask = tap.mails[-1]
        check("Founder's ask: goes to the Founder", world.keys_for_addresses(ask["to"]) == {"founder"}, str(ask["to"]))
        check("Founder's ask: carries stock", "In Stock" in (attached(ask) or ""))

        ApprovalService.decide(approval.id, True, None, as_user(world, "founder"), world.db)
        done = tap.mails[-1]
        check("the final approval notice goes back to the raiser with no order attached", done["attachments"] == [])
        check("nothing went wrong behind the scenes", tap.errors == [], str(tap.errors))

    # The ask goes to a super admin when the step's own person has no address.
    gap = World(no_address=("ceo",))
    add_order(gap)
    approval = gap.approval(["CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, gap.db, event="raised")
        ask = tap.mails[-1]
        check("CEO has no address: the ask goes to the super admin", gap.keys_for_addresses(ask["to"]) == {"admin"}, str(ask["to"]))
        check("... and it is still the CEO's step, so it carries stock", "In Stock" in (attached(ask) or ""))

    gap = World(no_address=("avp",))
    add_order(gap)
    approval = gap.approval(["AVP", "CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, gap.db, event="raised")
        ask = tap.mails[-1]
        check("AVP has no address: the ask goes to the super admin", gap.keys_for_addresses(ask["to"]) == {"admin"}, str(ask["to"]))
        check("... but it is the AVP's step, so it carries no stock - whoever reads it",
              attached(ask) is not None and "In Stock" not in attached(ask))

    # A dealer order is the Founder's alone.
    dealer = World()
    add_order(dealer)
    approval = dealer.approval(["Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, dealer.db, event="raised")
        check("a Founder-only order's ask carries stock", "In Stock" in (attached(tap.mails[-1]) or ""))


# ----------------------------------------------------------------------
# 6. The download
# ----------------------------------------------------------------------
def the_download() -> None:
    banner("6. The downloaded PDF")

    world = World()
    order = add_order(world)

    def fetch(key: str):
        # The token carries the id as text and Postgres reads it as such; the
        # in-memory database wants the UUID itself, which changes nothing here.
        who = {**as_user(world, key), "user_id": world.id_of(key)}

        return download_order_pdf(order_id=order.id, db=world.db, current_user=who)

    with tapped() as tap:
        for key in ("ceo", "founder", "admin"):
            reply = fetch(key)
            text = words(reply.body)
            check(f"the {key} downloads it, with stock", reply.status_code == 200 and "In Stock" in text and "4721" in text)

        for key in ("avp", "accounts", "coordinator"):
            reply = fetch(key)
            text = words(reply.body)
            check(f"the {key} downloads it, without stock",
                  reply.status_code == 200 and "Products & Order Items" in text and "In Stock" not in text and "4721" not in text)

        for key in ("am", "zonal", "production", "logistics"):
            try:
                fetch(key)
                refused = False
            except HTTPException as refusal:
                refused = refusal.status_code == 403
            check(f"the {key} is still refused", refused)

        check("nothing went wrong behind the scenes", tap.errors == [], str(tap.errors))


# ----------------------------------------------------------------------
# 7. What comes after approval is as it was
# ----------------------------------------------------------------------
def after_approval_is_unchanged() -> None:
    banner("7. The letters after approval go out without stock, as before")

    world = World()
    add_order(world)
    invoice = SimpleNamespace(id=3, pi_number="PI-TEST-3", advance_percent=40.0, payment_terms="40% advance")

    def real_order(status):
        return SimpleNamespace(
            id=11, order_number="SO-TEST-11", customer_name="Test Customer Pvt Ltd", grand_total=900000,
            outstanding_balance=450000, creator_id=world.users["am"].id, status=status,
        )

    with tapped() as tap:
        fulfilment_notice.announce_stage(real_order(SalesOrderStatus.CONFIRMED), world.db, previous="PENDING_APPROVAL")
        confirmed = tap.mails[-1] if tap.mails else None
        check("the Confirmed letter carries the order", attached(confirmed) is not None and "Products & Order Items" in attached(confirmed))
        check("the Confirmed letter carries no stock", "In Stock" not in attached(confirmed) and "4721" not in attached(confirmed))

        fulfilment_notice.announce_processing(real_order(SalesOrderStatus.ORDER_PROCESSED), invoice, world.db, "Test Actor")
        processing = tap.mails[-1]
        check("the Ready to process letter to Accounts carries the order", attached(processing) is not None)
        check("the Ready to process letter carries no stock", "In Stock" not in attached(processing) and "4721" not in attached(processing))
        check("nothing went wrong behind the scenes", tap.errors == [], str(tap.errors))


# ----------------------------------------------------------------------
# 8. The order page's own lines
# ----------------------------------------------------------------------
def reader(world: World, key: str) -> dict:
    return {**as_user(world, key), "user_id": _IdText(world.id_of(key))}


class _IdText(str):
    """A user id as the token carries it (text), which the in-memory database,
    stricter than Postgres about UUID columns, will also accept in a query."""

    @property
    def hex(self) -> str:
        return self.replace("-", "")


def the_order_page() -> None:
    banner("8. Reading one order: stock beside its lines for the people who may see it")

    world = World()
    order = add_order(world)

    with tapped():
        shown, unread = lines_with_stock(LINES)

    check("each product line gets what the shelf holds",
          [line.get("instock") for line in shown[:3]] == [4721.0, 4.0, 0.0], str([line.get("instock") for line in shown]))
    check("a line with no product behind it gets none", "instock" not in shown[3], str(shown[3]))
    check("and the stock was read", unread is False)
    check("the lines it was given are not changed", all("instock" not in line for line in LINES))
    check("each line it hands back is its own copy", all(a is not b for a, b in zip(shown, LINES)))

    # How a line finds its shelf: its SKU, else its model, spacing and case ignored.
    check("the key is the SKU, trimmed and lower-cased", line_stock_key({"sku": "  OPS-I5 "}) == "ops-i5")
    check("with no SKU it is the model", line_stock_key({"model": "OPS-I5"}) == "ops-i5")
    check("the SKU wins over the model", line_stock_key({"sku": "A", "model": "B"}) == "a")
    check("a line with neither has no key", line_stock_key({}) == "" and line_stock_key({"sku": None, "model": ""}) == "")

    odd_lines = [
        {"sku": "  OPS-I5 ", "qty": 1},
        {"model": "STANDEE-X", "qty": 1},
        {"sku": SOLD_OUT_MODEL.upper(), "qty": 3},
        {"sku": "NEVER-STOCKED", "qty": 1},
        {"product": "typed by hand", "qty": 1},
    ]

    with tapped():
        odd, _ = lines_with_stock(odd_lines)

    check("a SKU with stray spaces and capitals still finds its product", odd[0].get("instock") == 4.0, str(odd[0]))
    check("a line with only a model finds it", odd[1].get("instock") == 0.0, str(odd[1]))
    check("a sold-out product reads 0, so the page can say how short it is", odd[2].get("instock") == 0.0, str(odd[2]))
    check("a product nobody ever stocked, and a line typed by hand, get no figure",
          "instock" not in odd[3] and "instock" not in odd[4], str([odd[3], odd[4]]))

    with tapped():
        for key in SEES:
            data = SalesOrderController.get_by_id(order.id, world.db, reader(world, key))["data"]
            held = [line.get("instock") for line in data["items"]]
            check(f"{key} is shown stock against the order's lines",
                  data["stock_visible"] is True and data["stock_unread"] is False and held[:3] == [4721.0, 4.0, 0.0] and held[3] is None, str(held))

        for key in ("am", "zonal", "avp"):
            body = SalesOrderController.get_by_id(order.id, world.db, reader(world, key))
            data = body["data"]
            check(f"{key} reads the same order with no stock - not hidden by the page, absent from the response",
                  data["stock_visible"] is False and "stock_unread" not in data and "4721" not in json.dumps(body) and "instock" not in json.dumps(data["items"]), str(data["stock_visible"]))

    def broken():
        raise RuntimeError("the inventory database is down")

    tap = Tap()
    handler = _Handler(tap)
    logging.getLogger("app.services.stock_visibility_service").addHandler(handler)

    try:
        with tapped(), patch.object(InventoryService, "instock_by_sku", staticmethod(broken)):
            data = SalesOrderController.get_by_id(order.id, world.db, reader(world, "ceo"))["data"]
    finally:
        logging.getLogger("app.services.stock_visibility_service").removeHandler(handler)

    check("with the shelf unreadable the order still opens", data["id"] == order.id and len(data["items"]) == len(LINES))
    check("and says stock could not be read, rather than drawing an empty shelf",
          data["stock_visible"] is True and data["stock_unread"] is True and all("instock" not in line for line in data["items"]), str(data.get("stock_unread")))
    check("and the failure is logged", any("Could not read stock" in m for m in tap.errors), str(tap.errors))


def the_desk_order_view() -> None:
    banner("9. The desk's view of one order: the shelf for those who may see it, and the desks that work from it")

    from app.services.fulfilment_desk_service import FulfilmentDeskService

    world = World()

    def may(key: str, **extra) -> bool:
        return FulfilmentDeskService.may_read_stock(as_user(world, key, **extra), world.db)

    for key in ("ceo", "founder", "admin"):
        check(f"the {key} may be sent the shelf behind an order", may(key) is True)

    for key in ("am", "zonal", "avp", "coordinator", "accounts"):
        check(f"the {key} may not - opening the order is not being told the shelf", may(key) is False)

    lie = {"user_id": str(world.id_of("am")), "is_super_admin": True, "roles": ["Production Tech Head", "CEO"]}
    check("an Area Manager whose token claims super admin and a desk may not", FulfilmentDeskService.may_read_stock(lie, world.db) is False)
    check("a token with no user may not", FulfilmentDeskService.may_read_stock({}, world.db) is False)

    gone = World(inactive=("production", "logistics", "ceo"))
    check("a deactivated production, logistics or CEO account may not",
          not any(FulfilmentDeskService.may_read_stock(as_user(gone, key), gone.db) for key in ("production", "logistics", "ceo")))

    # The desk's tick on Roles & Access as well as its role: untick it and the shelf stops.
    from unittest.mock import patch

    from app.repositories.rbac_repository import RBACRepository

    def with_ticks(*ticks):
        return patch.object(RBACRepository, "permission_names_for_user", staticmethod(lambda db, user_id: set(ticks)))

    with with_ticks("production_desk.read", "logistics_desk.read"):
        check("with its tick on, the production and the logistics desk are sent the shelf",
              may("production") is True and may("logistics") is True)

    with with_ticks():
        check("with the tick taken off, neither is", may("production") is False and may("logistics") is False)

    with with_ticks("logistics_desk.read"):
        check("the other desk's tick does not stand in for it", may("production") is False and may("logistics") is True)


def main() -> int:
    who_may_see_stock()
    the_catalogue()
    the_sku_to_stock_map()
    the_pdf()
    the_approval_asks()
    the_download()
    after_approval_is_unchanged()
    the_order_page()
    the_desk_order_view()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
