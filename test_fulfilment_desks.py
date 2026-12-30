"""The accounts, production and logistics desks, and who may do what at them.

An approved order stops being the salesperson's to push. It goes to
accounts, who confirm the money; then to production, who confirm the stock
and get it ready; then to logistics, who send it out; and everyone above
them watches the tracking board. This
checks all of that, including the parts that should be refused:

  * a desk sees only its own queue, and is refused the other one;
  * a salesperson is refused every stage the desks own;
  * an approval moves the order exactly one step, a rejection holds it;
  * a rejection with no reason is refused;
  * the queue's numbers agree with the queue;
  * the stock figures come from what is actually on the shelf;
  * a super admin's notifications cover everybody, and nobody else's do.

Run seed_sales_team.py and seed_fulfilment_roles.py first. Everything it
creates is removed again.

    docker exec -w /app backend_app python test_fulfilment_desks.py
"""

import sys
import uuid
from datetime import datetime, timezone

from seed_sales_team import (
    TEAM_PASSWORD,
    api,
    coordinate_order,
    email_for,
    login,
    rows,
    sign_off_order,
)

ADMIN = ("superadmin@mailinator.com", "password123")
ACCOUNTS = "accounts@mailinator.com"
INVENTORY = "inventory@mailinator.com"
PRODUCTION = "production@mailinator.com"
LOGISTICS = "logistics@mailinator.com"

TAG = uuid.uuid4().hex[:6]
#: Units of our own, so production have real serials to issue when the
#: order is marked ready.
UNITS = [f"DESK-{TAG.upper()}-{n}" for n in (1, 2)]
#: A second pair, for the order that also carries software and a warranty.
SOFTWARE_ORDER_UNITS = [f"DESK-{TAG.upper()}-{n}" for n in (3, 4)]

passed, failed = [], []

#: What accounts enter as the day the money arrived.
TODAY = datetime.now(timezone.utc).date().isoformat()
section = ""


def check(name, condition, detail=""):
    (passed if condition else failed).append(f"{section}: {name}")
    print(
        ("  PASS  " if condition else "  FAIL  ")
        + name
        + (f"   [{detail}]" if detail and not condition else "")
    )


def banner(title):
    global section
    section = title
    print(f"\n{title}")


token = {}
created_orders = []
created_invoices = []
created_keys: list[str] = []
#: serial -> what was on the shelf before this suite touched it. Dispatching
#: an order really does take stock off, so the run has to put it back.
stock_before_run: dict[str, float] = {}

try:
    admin = login(*ADMIN)

    for key in ("ceo", "avp", "am_north_1"):
        token[key] = login(email_for(key), TEAM_PASSWORD)

    token["accounts"] = login(ACCOUNTS, TEAM_PASSWORD)
    token["inventory"] = login(INVENTORY, TEAM_PASSWORD)
    token["production"] = login(PRODUCTION, TEAM_PASSWORD)
    token["logistics"] = login(LOGISTICS, TEAM_PASSWORD)

    print("Signed in as the super admin, the sales team, the desks and the catalogue.")

    owner = token["am_north_1"]
    now = datetime.now(timezone.utc)

    def shelf(serial):
        """What the catalogue says is on the shelf, right now."""

        for row in rows(api("get", "/inventory/items", token["inventory"])):
            if str(row.get("serial_number") or "").upper() == serial.upper():
                return float((row.get("attributes") or {}).get("instock") or 0)
        return None

    def remember_stock(serial):
        if serial not in stock_before_run:
            stock_before_run[serial] = shelf(serial)

    def raise_order(label, sku="SG-IFP-75-SPX-3576", qty=2, invoiced=True, panel=None, extra=()):
        remember_stock(sku)

        created = api("post", "/orders", owner, json={
            "customer_name": f"{label} {TAG}",
            "company_name": "Synergy North Agro",
            "state": "Delhi",
            "order_date": now.isoformat(),
            "items": [{
                "product": "Interactive Flat Panel 75in",
                "sku": sku,
                "qty": qty,
                "rate": 185000,
                "tax_rate": 18,
                **(panel or {}),
            }, *extra],
        })

        order = created.json()["data"]
        created_orders.append(order["id"])

        # The approval chain stands in front of confirming now, whatever
        # the discount. This suite is about the desks that come after, so
        # the chain is cleared rather than restated here.
        sign_off_order(order, owner)

        api("put", f"/orders/{order['id']}/status", owner, json={"status": "CONFIRMED"})

        if invoiced:
            invoice_order(order)
            # The business coordinator accepts the advance and processes
            # it before accounts see it; this suite starts at accounts.
            coordinate_order(order["id"])

        return order

    def invoice_order(order, paid=True):
        """Raise the proforma invoice, and record the advance on it.

        Accounts are asked to confirm the advance *against the invoice*,
        and are now refused if there is no invoice or nothing has been
        received - so an order that is meant to get past that desk needs
        both.
        """

        raised = api("post", "/proforma-invoices", owner, json={
            "sales_order_id": order["id"],
            "status": "DRAFT",
            "advance_percent": 30,
        })

        invoice = raised.json()["data"]
        created_invoices.append(invoice["id"])

        if paid:
            api("put", f"/proforma-invoices/{invoice['id']}", owner, json={
                "amount_paid": round(float(invoice["grand_total"]) * 0.3, 2),
            })

        return invoice

    def status_of(order_id):
        return api("get", f"/orders/{order_id}", admin).json()["data"]["status"]

    # ============================================= who may open which desk
    for serial in UNITS:
        api("post", "/inventory/items", admin, json={
            "name": f"Desk Panel {TAG}",
            "serial_number": serial,
            "product_type_code": "DISPLAY",
            "category": "Interactive Panels",
            "attributes": {
                "rate": 185000, "unit": "Nos", "instock": 1, "case_size": 1,
                "model_number": "SG-IFP-75-SPX-3576", "specification": "Test unit",
            },
        })

    banner("1. Each desk is its own")

    check(
        "accounts open the accounts desk",
        api("get", "/fulfilment/accounts", token["accounts"]).status_code == 200,
    )
    check(
        "production open the production desk",
        api("get", "/fulfilment/production", token["production"]).status_code == 200,
    )
    check(
        "and the old procurement path still answers them",
        api("get", "/fulfilment/procurement", token["production"]).status_code == 200,
    )
    check(
        "logistics open the logistics desk",
        api("get", "/fulfilment/logistics", token["logistics"]).status_code == 200,
    )
    check(
        "production and logistics are refused each other's desk",
        api("get", "/fulfilment/logistics", token["production"]).status_code == 403
        and api("get", "/fulfilment/production", token["logistics"]).status_code == 403,
    )
    check(
        "accounts are refused the production desk",
        api("get", "/fulfilment/production", token["accounts"]).status_code == 403,
    )
    check(
        "inventory keep the catalogue and work no desk",
        api("get", "/inventory/items", token["inventory"]).status_code == 200
        and all(
            api("get", f"/fulfilment/{desk}", token["inventory"]).status_code == 403
            for desk in ("accounts", "production", "logistics")
        ),
    )
    check(
        "the catalogue is not production's or logistics'",
        api("get", "/inventory/items", token["production"]).status_code == 403
        and api("get", "/inventory/items", token["logistics"]).status_code == 403,
    )
    check(
        "an Area Manager is refused every desk",
        all(
            api("get", f"/fulfilment/{desk}", token["am_north_1"]).status_code == 403
            for desk in ("accounts", "production", "logistics")
        ),
    )
    check(
        "the CEO is refused them too - it is not their job",
        api("get", "/fulfilment/accounts", token["ceo"]).status_code == 403,
    )
    check(
        "a super admin stands in at any desk",
        all(
            api("get", f"/fulfilment/{desk}", admin).status_code == 200
            for desk in ("accounts", "production", "logistics")
        ),
    )

    # ================================================ the accounts queue
    banner("2. The accounts queue")

    # Left uninvoiced on purpose: the queue should show the advance as
    # outstanding, and section 4 uses it to check the desk refuses to
    # verify money that was never recorded.
    order = raise_order("Desk Test", invoiced=False)

    # An approved order goes to the business coordinator first. Put in
    # front of accounts by the super admin, unpaid, so section 4 can check
    # accounts still refuse money that was never recorded.
    check(
        "an approved order is not on the accounts desk yet",
        order["id"] not in {
            r["id"] for r in api("get", "/fulfilment/accounts", token["accounts"]).json()["data"]["orders"]
        },
    )

    # The super admin, who stands in at any desk, puts it there.
    for stage in ("ADVANCE_ACCEPTED", "ORDER_PROCESSED"):
        api("put", f"/orders/{order['id']}/status", admin, json={"status": stage})

    queue = api("get", "/fulfilment/accounts", token["accounts"]).json()["data"]
    mine = [row for row in queue["orders"] if row["id"] == order["id"]]

    check("a processed order lands on the accounts desk", len(mine) == 1)

    if mine:
        row = mine[0]
        check("it says what accounts are being asked", bool(row["asks"]), str(row["asks"]))
        check(
            "and where approving sends it",
            row["approves_to"] == "PAYMENT_VERIFIED",
            str(row["approves_to"]),
        )
        check(
            "the advance is shown as not yet settled",
            row["advance_settled"] is False,
            str(row["advance_received"]),
        )

    kpis = {k["key"]: k["value"] for k in queue["kpis"]}
    waiting = [r for r in queue["orders"] if r["status"] == "ORDER_PROCESSED"]

    check(
        "the Awaiting Verification figure matches the queue",
        kpis["awaiting_verification"] == len(waiting),
        f"{kpis['awaiting_verification']} vs {len(waiting)}",
    )
    check(
        "the Value Pending figure matches the queue",
        abs(kpis["value_pending"] - sum(r["grand_total"] for r in waiting)) < 1,
        str(kpis["value_pending"]),
    )

    # ============================================== who may move it along
    banner("3. Only the desk holding it may move it")

    blocked = api("put", f"/orders/{order['id']}/status", owner, json={
        "status": "PAYMENT_VERIFIED",
    })
    check("the salesperson cannot verify their own payment", blocked.status_code == 403, f"got {blocked.status_code}")
    check(
        "and is told whose desk it is",
        "Accounts" in blocked.text,
        blocked.text[:120],
    )

    blocked = api("put", f"/fulfilment/orders/{order['id']}/decide", token["production"], json={
        "approve": True,
    })
    check("production cannot decide an accounts step", blocked.status_code == 403, f"got {blocked.status_code}")

    empty = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": False, "remarks": "  ",
    })
    check("a rejection with no reason is refused", empty.status_code == 400, f"got {empty.status_code}")

    # A salesperson may still put their own order on hold or cancel it -
    # that is a business call, not a desk's confirmation.
    held = api("put", f"/orders/{order['id']}/status", owner, json={
        "status": "ON_HOLD", "remarks": "Client asked us to pause.",
    })
    check("the salesperson can still hold their own order", held.status_code == 200, f"{held.status_code} {held.text[:120]}")

    api("put", f"/orders/{order['id']}/status", admin, json={"status": "ORDER_PROCESSED"})

    # ================================================== the decision
    banner("4. Accounts decide - and only on money that exists")

    # An order used to reach the warehouse with nothing recorded against
    # it at all: the desk asked accounts to confirm the advance "against
    # the proforma invoice" while never requiring one to exist.
    nothing = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Says he has paid.", "received_date": TODAY,
    })
    check("an order with no proforma invoice cannot be verified", nothing.status_code == 400, f"got {nothing.status_code}")
    check(
        "and the refusal says to raise one",
        "proforma invoice" in nothing.text.lower(),
        nothing.text[:140],
    )

    # An invoice is raised before the coordinator's step, so the order is
    # held while it is raised and put back in front of accounts after.
    api("put", f"/orders/{order['id']}/status", admin, json={"status": "ON_HOLD", "remarks": "Raising the invoice."})
    invoice = invoice_order(order, paid=False)
    api("put", f"/orders/{order['id']}/status", admin, json={"status": "ORDER_PROCESSED"})

    unpaid = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Says he has paid.", "received_date": TODAY,
    })
    check("an invoice with nothing received on it cannot be verified either", unpaid.status_code == 400, f"got {unpaid.status_code}")
    check(
        "and the refusal names the invoice",
        "PI-" in unpaid.text,
        unpaid.text[:140],
    )

    undated = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "No date.",
    })
    check(
        "with an advance asked and nothing paid, leaving out the date still does not let it through",
        undated.status_code == 400 and "Nothing has been received" in undated.text,
        f"{undated.status_code} {undated.text[:140]}",
    )

    api("put", f"/proforma-invoices/{invoice['id']}", owner, json={
        "amount_paid": round(float(invoice["grand_total"]) * 0.3, 2),
    })

    undated = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "No date.",
    })
    check(
        "an advance that was paid needs the date it came in",
        undated.status_code == 400 and "date the payment was received" in undated.text,
        f"{undated.status_code} {undated.text[:140]}",
    )

    approved = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Advance received in full.", "received_date": TODAY,
    })
    check("accounts approve it", approved.status_code == 200, f"{approved.status_code} {approved.text[:160]}")
    check("it moves exactly one step", status_of(order["id"]) == "PAYMENT_VERIFIED", status_of(order["id"]))

    history = rows(api("get", f"/orders/{order['id']}/activities", admin))
    check(
        "the reason is on the record",
        any("Advance received in full." in (e.get("description") or "") for e in history),
        str([e.get("description") for e in history][:3]),
    )

    check(
        "it has left the accounts queue",
        order["id"] not in {
            r["id"]
            for r in api("get", "/fulfilment/accounts", token["accounts"]).json()["data"]["orders"]
        },
    )

    # Terms with no advance (100% against delivery): ₹0 received, so no
    # day it came in - verified without a date.
    from sqlalchemy import text as sql_text

    from app.database.postgres import SessionLocal as Db

    free = raise_order("No Advance", invoiced=False)
    invoice_order(free, paid=False)
    with Db() as db:
        db.execute(sql_text("update sales_order set advance_percent = 0 where id = :o"), {"o": free["id"]})
        db.commit()
    for stage in ("ADVANCE_ACCEPTED", "ORDER_PROCESSED"):
        api("put", f"/orders/{free['id']}/status", admin, json={"status": stage})

    verified = api("put", f"/fulfilment/orders/{free['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "No advance on these terms.",
    })
    check(
        "an order with no advance is verified without a received date",
        verified.status_code == 200 and status_of(free["id"]) == "PAYMENT_VERIFIED",
        f"{verified.status_code} {verified.text[:160]}",
    )
    check(
        "and no received date is put on it",
        api("get", f"/orders/{free['id']}", admin).json()["data"].get("advance_received_date") is None,
    )

    # Paise left over from rounding (₹0.1 to ₹0.9) count as nothing
    # received, so no date is needed.
    paise = raise_order("Paise Advance", invoiced=False)
    paise_invoice = invoice_order(paise, paid=False)
    with Db() as db:
        db.execute(sql_text("update sales_order set advance_percent = 0 where id = :o"), {"o": paise["id"]})
        db.execute(sql_text("update sales_proforma_invoice set amount_paid = 0.9 where id = :i"), {"i": paise_invoice["id"]})
        db.commit()
    for stage in ("ADVANCE_ACCEPTED", "ORDER_PROCESSED"):
        api("put", f"/orders/{paise['id']}/status", admin, json={"status": stage})

    verified = api("put", f"/fulfilment/orders/{paise['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Rounding only.",
    })
    check(
        "₹0.9 received counts as ₹0: verified without a received date",
        verified.status_code == 200 and status_of(paise["id"]) == "PAYMENT_VERIFIED",
        f"{verified.status_code} {verified.text[:160]}",
    )

    rupee = raise_order("Rupee Advance", invoiced=False)
    rupee_invoice = invoice_order(rupee, paid=False)
    with Db() as db:
        db.execute(sql_text("update sales_order set advance_percent = 0 where id = :o"), {"o": rupee["id"]})
        db.execute(sql_text("update sales_proforma_invoice set amount_paid = 1 where id = :i"), {"i": rupee_invoice["id"]})
        db.commit()
    for stage in ("ADVANCE_ACCEPTED", "ORDER_PROCESSED"):
        api("put", f"/orders/{rupee['id']}/status", admin, json={"status": stage})

    undated = api("put", f"/fulfilment/orders/{rupee['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "No date.",
    })
    check(
        "₹1 received is money received: it needs the date",
        undated.status_code == 400 and "date the payment was received" in undated.text,
        f"{undated.status_code} {undated.text[:160]}",
    )

    # ============================================== the procurement queue
    banner("5. Production pick it up")

    desk = api("get", "/fulfilment/production", token["production"]).json()["data"]
    mine = [row for row in desk["orders"] if row["id"] == order["id"]]

    check("it arrives on the production desk", len(mine) == 1)

    if mine:
        stock = mine[0]["stock"]
        check("the order's lines are checked against stock", len(stock) == 1, str(stock))

        if stock:
            line = stock[0]
            # Read the catalogue rather than hard-coding a figure: stock
            # moves now, so yesterday's number is not today's.
            # Every unit of the product, as the desk counts it: the line's
            # SKU as a serial or a model number.
            on_hand = sum(
                float((i.get("attributes") or {}).get("instock") or 0)
                for i in rows(api("get", "/inventory/items", token["inventory"], params={"grouped": False}))
                if "SG-IFP-75-SPX-3576" in {
                    str(i.get("serial_number") or "").upper(),
                    str((i.get("attributes") or {}).get("model_number") or "").upper(),
                }
            ) or None

            check("the line is matched to a real item", line["known"] is True, str(line))
            check(
                "it reports what is actually on the shelf",
                line["available"] == on_hand,
                f"desk says {line['available']}, catalogue says {on_hand}",
            )
            check(
                "an order it can cover is not flagged short",
                line["short"] is (line["wanted"] > (on_hand or 0)),
                str(line),
            )

    # An order for something the shelf cannot cover is flagged.
    #
    # The quantity is worked out from what is actually in hand rather than
    # fixed at four. This SKU had thirty on the shelf by the time the
    # catalogue was repriced, so a four-unit order was comfortably covered
    # and the assertion had quietly stopped testing the shortfall warning
    # at all. One more than there is, is short however the shelf moves.
    # The suite's own product, so the shortfall does not depend on what
    # the shared catalogue happens to hold.
    SHORT_SKU = "SG-IFP-75-SPX-3576"

    in_hand = sum(
        float((i.get("attributes") or {}).get("instock") or 0)
        for i in rows(api("get", "/inventory/items", token["inventory"], params={"grouped": False}))
        if SHORT_SKU in {
            str(i.get("serial_number") or "").upper(),
            str((i.get("attributes") or {}).get("model_number") or "").upper(),
        }
    )

    short_order = raise_order("Short Order", sku=SHORT_SKU, qty=int(in_hand) + 1)
    api("put", f"/fulfilment/orders/{short_order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Paid.", "received_date": TODAY,
    })

    desk = api("get", "/fulfilment/production", token["production"]).json()["data"]
    short_row = next((r for r in desk["orders"] if r["id"] == short_order["id"]), None)

    check("an order the shelf cannot cover is flagged", short_row and short_row["stock_short"] is True, str(short_row and short_row["stock"]))

    kpis = {k["key"]: k["value"] for k in desk["kpis"]}
    check("and counted as short", kpis["short"] >= 1, str(kpis["short"]))

    # ============================================ walking it to the end
    banner("6. Out the door")

    blocked = api("put", f"/fulfilment/orders/{order['id']}/decide", token["logistics"], json={
        "approve": True,
    })
    check("logistics cannot take a production step", blocked.status_code == 403, f"got {blocked.status_code}")

    for who, expected in (
        ("production", "PROCUREMENT"),
        ("production", "READY"),
        ("logistics", "DISPATCHED"),
        ("logistics", "OUT_FOR_DELIVERY"),
        ("logistics", "DELIVERED"),
    ):
        if expected == "DISPATCHED":
            blocked = api("put", f"/fulfilment/orders/{order['id']}/decide", token["production"], json={
                "approve": True,
            })
            check("production cannot dispatch it", blocked.status_code == 403, f"got {blocked.status_code}")

            landed = api("get", "/fulfilment/logistics", token["logistics"]).json()["data"]
            check(
                "a ready order lands on the logistics desk",
                order["id"] in {r["id"] for r in landed["orders"]},
            )

        if expected == "DISPATCHED":
            # Logistics cannot dispatch without the three documents.
            uploaded = api(
                "post", "/attachments", token["logistics"],
                files={"file": (f"docket-{TAG}.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
            ).json()["data"]
            created_keys.append(uploaded["key"])

            for kind in ("invoice_copy", "insurance_copy", "docket_slip"):
                api("put", f"/fulfilment/orders/{order['id']}/documents", token["logistics"], json={"kind": kind, **uploaded})

        if expected == "OUT_FOR_DELIVERY":
            # Out for delivery names the vehicle and the driver.
            refused = api("put", f"/fulfilment/orders/{order['id']}/decide", token[who], json={
                "approve": True, "vehicle_number": "DL 01 AB 1234",
            })
            check("out for delivery is refused without the driver",
                  refused.status_code == 400 and "driver name" in refused.text, f"{refused.status_code} {refused.text[:120]}")

        step = api("put", f"/fulfilment/orders/{order['id']}/decide", token[who], json={
            "approve": True, "remarks": f"Moving to {expected.lower()}.",
            # Production name a serial for every unit to mark it ready.
            **({"serials": [{"line": 0, "serial": s} for s in UNITS]} if expected == "READY" else {}),
            **({"vehicle_number": "dl 01  ab 1234", "driver_name": f"Test Driver {TAG}"}
               if expected == "OUT_FOR_DELIVERY" else {}),
        })
        check(
            f"{who} move it to {expected.lower()}",
            step.status_code == 200 and status_of(order["id"]) == expected,
            f"{step.status_code} {status_of(order['id'])}",
        )
        if expected == "OUT_FOR_DELIVERY":
            saved = step.json().get("data", {}) if step.status_code == 200 else {}
            check("the vehicle is kept, tidied, with the driver",
                  saved.get("delivery_vehicle_number") == "DL 01 AB 1234"
                  and saved.get("delivery_driver_name") == f"Test Driver {TAG}", str({k: saved.get(k) for k in ("delivery_vehicle_number", "delivery_driver_name")}))

    # Delivered to installed is the salesperson's: they are the ones on site.
    installed = api("put", f"/orders/{order['id']}/status", owner, json={"status": "INSTALLED"})
    check("the salesperson signs off the installation", installed.status_code == 200, f"{installed.status_code} {installed.text[:120]}")

    back = api("get", "/fulfilment/accounts", token["accounts"]).json()["data"]
    check(
        "an installed order comes back to accounts for the balance",
        order["id"] in {r["id"] for r in back["orders"]},
    )

    closed = api("put", f"/fulfilment/orders/{order['id']}/decide", token["accounts"], json={
        "approve": True, "remarks": "Balance settled.", "received_date": TODAY,
    })
    check("accounts close it", closed.status_code == 200 and status_of(order["id"]) == "COMPLETED", status_of(order["id"]))

    # ======================== software and a warranty take no serial
    banner("6b. Software and a warranty take no serial")

    for serial in SOFTWARE_ORDER_UNITS:
        api("post", "/inventory/items", admin, json={
            "name": f"Desk Panel {TAG}",
            "serial_number": serial,
            "product_type_code": "DISPLAY",
            "category": "Interactive Panels",
            "attributes": {
                "rate": 185000, "unit": "Nos", "instock": 1, "case_size": 1,
                "model_number": "SG-IFP-75-SPX-3576", "specification": "Test unit",
            },
        })

    software = raise_order("Software Order", panel={"ai": True, "warranty_term": "4 Years"}, extra=[
        {"product": "AI", "sku": "ADDON:AI", "qty": 2, "rate": 0, "tax_rate": 18},
        {"product": "4 Years Warranty", "sku": "WARRANTY:4 Years", "qty": 2, "rate": 1000, "tax_rate": 18},
    ])
    decide = f"/fulfilment/orders/{software['id']}/decide"

    api("put", decide, token["accounts"], json={"approve": True, "remarks": "Advance in.", "received_date": TODAY})
    api("put", decide, token["production"], json={"approve": True, "remarks": "Stock confirmed."})
    check("it reaches production", status_of(software["id"]) == "PROCUREMENT", status_of(software["id"]))

    queue = api("get", "/fulfilment/production", token["production"]).json()["data"]["orders"]
    lines = next((r["lines"] for r in queue if r["id"] == software["id"]), [])
    check(
        "only the panel asks for serials",
        [(line["sku"], line.get("needs_serial")) for line in lines]
        == [("SG-IFP-75-SPX-3576", True), ("ADDON:AI", False), ("WARRANTY:4 Years", False)],
        str(lines),
    )

    panels = [{"line": 0, "serial": s} for s in SOFTWARE_ORDER_UNITS]

    refused = api("put", decide, token["production"], json={
        "approve": True, "remarks": "Ready.", "serials": panels + [{"line": 1, "serial": "ANY-1"}],
    })
    check(
        "a serial typed against the AI line is refused",
        refused.status_code == 400 and "takes no serial" in refused.text,
        f"{refused.status_code} {refused.text[:160]}",
    )

    short = api("put", decide, token["production"], json={
        "approve": True, "remarks": "Ready.", "serials": panels[:1],
    })
    check(
        "the panel still needs one for every unit",
        short.status_code == 400 and "needs 2 serials; 1 entered" in short.text,
        f"{short.status_code} {short.text[:160]}",
    )

    ready = api("put", decide, token["production"], json={
        "approve": True, "remarks": "Ready.", "serials": panels,
    })
    check(
        "it is marked ready with the panel serials alone",
        ready.status_code == 200 and status_of(software["id"]) == "READY",
        f"{ready.status_code} {ready.text[:200]}",
    )

    # ==================================================== a rejection
    banner("7. A rejection holds the order")

    rejected_order = raise_order("Rejected Order")

    rejected = api("put", f"/fulfilment/orders/{rejected_order['id']}/decide", token["accounts"], json={
        "approve": False, "remarks": "Nothing has come into the bank.",
    })
    check("accounts reject it", rejected.status_code == 200, f"{rejected.status_code} {rejected.text[:160]}")
    check("it goes on hold", status_of(rejected_order["id"]) == "ON_HOLD", status_of(rejected_order["id"]))

    history = rows(api("get", f"/orders/{rejected_order['id']}/activities", admin))
    check(
        "the rejection names the desk",
        any("Rejected By Accounts" == (e.get("action") or "") for e in history),
        str([e.get("action") for e in history][:3]),
    )

    # ================================================== notifications
    banner("8. Everyone sees their own work")

    def bell(who):
        return api("get", "/notifications", token[who] if who in token else who).json()

    accounts_bell = bell("accounts")
    check(
        "the accounts desk was told about its own queue",
        any("Accounts" in (n.get("action") or "") or "Verify" in (n.get("action") or "")
            for n in accounts_bell["data"]),
        str([n.get("action") for n in accounts_bell["data"]][:4]),
    )
    check(
        "and every row in their bell is theirs",
        all(not n.get("for_user") for n in accounts_bell["data"]),
    )

    avp_bell = bell("avp") if "avp" in token else bell(login(email_for("avp"), TEAM_PASSWORD))
    check(
        "the AVP's bell is their own work only",
        all(not n.get("for_user") for n in avp_bell["data"]),
    )

    admin_bell = api("get", "/notifications", admin).json()
    check(
        "a super admin's bell covers the whole business",
        any(n.get("for_user") for n in admin_bell["data"]),
        str([n.get("for_user") for n in admin_bell["data"]][:4]),
    )
    check(
        "and names whose each one is",
        all(
            n.get("for_user") for n in admin_bell["data"]
        ),
        str([n.get("for_user") for n in admin_bell["data"]][:4]),
    )

except Exception as exc:  # noqa: BLE001 - the report below still has to print
    failed.append(f"{section}: the run stopped - {exc}")
    print(f"\n  STOPPED  {exc}")

finally:
    banner("9. Clearing what the test created, and putting the stock back")

    try:
        # The shelf first. Dispatching an order really does take stock off
        # it, so a suite that does not put it back leaves the catalogue
        # quietly wrong - this one had walked SG-IFP-75-SPX-3576 down from 12
        # to 10 over a handful of runs.
        for serial, was in stock_before_run.items():
            if was is None:
                continue

            item = next(
                (
                    i for i in rows(api("get", "/inventory/items", admin))
                    if str(i.get("serial_number") or "").upper() == serial.upper()
                ),
                None,
            )

            if item is None or float((item.get("attributes") or {}).get("instock") or 0) == was:
                continue

            attributes = dict(item.get("attributes") or {})
            attributes["instock"] = was

            if not str(attributes.get("model_number") or "").strip():
                attributes["model_number"] = item.get("serial_number") or ""

            if not str(attributes.get("specification") or "").strip():
                attributes["specification"] = item.get("name") or ""

            api("put", f"/inventory/items/{item['_id']}", admin, json={
                "name": item.get("name"),
                "serial_number": item.get("serial_number"),
                "product_type_code": item.get("product_type_code"),
                "category": item.get("category"),
                "attributes": attributes,
                "company_id": item.get("company_id"),
            })
            print(f"   {serial} put back to {was:.0f}")

        from sqlalchemy import text

        from app.database.mongodb import sync_mongo_db
        from app.database.postgres import SessionLocal

        if created_orders:
            sync_mongo_db["inventory_movements"].delete_many(
                {"order_id": {"$in": created_orders}}
            )

        from app.services.inventory_service import InventoryService

        InventoryService.items_col.delete_many({"serial_number": {"$in": UNITS + SOFTWARE_ORDER_UNITS}})

        session = SessionLocal()

        def run(sql, **params):
            try:
                session.execute(text(sql), params)
            except Exception as exc:
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_invoices:
            run("delete from notifications where module = 'proforma_invoice' and entity_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice_activity where proforma_invoice_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice where id = any(:ids)", ids=created_invoices)

        if created_orders:
            # Every stage rings the bell, so those rows go too - otherwise a
            # test run leaves stale orders in real people's notifications.
            run("delete from notifications where module = 'sales_order' and entity_id = any(:ids)", ids=created_orders)
            run("delete from sales_approval where document_type = 'SALES_ORDER' and document_id = any(:ids)", ids=created_orders)
            run("delete from sales_order_activity where sales_order_id = any(:ids)", ids=created_orders)
            from seed_sales_team import drop_customers_from

            drop_customers_from(created_orders)
            run("delete from sales_order where id = any(:ids)", ids=created_orders)

        if created_keys:
            run("delete from sales_attachment where key = any(:keys)", keys=created_keys)

        session.commit()

        left = session.execute(
            text("select count(*) from sales_order where id = any(:ids)"),
            {"ids": created_orders or [0]},
        ).scalar()

        print(f"   removed {len(created_orders)} orders")
        print(f"   left behind: {left}")

        session.close()
    except Exception as exc:  # noqa: BLE001
        print("   could not clear up:", exc)

    print(f"\n{len(passed)} passed, {len(failed)} failed")

    for name in failed:
        print(f"  FAILED  {name}")

    sys.exit(1 if failed else 0)
