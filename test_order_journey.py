"""An approved order from the business coordinator to delivery.

    Approved -> the coordinator records the advance and accepts it
             -> the coordinator processes it (nobody else can)
             -> accounts verify it, and the balance is kept on the order
             -> production name a serial for every unit; each is checked
                against the shelf and issued when the order is ready
             -> logistics upload the invoice, insurance and docket copies,
                dispatch it, mark it out for delivery, then delivered

Before that, a rejected order resent at list price: its rejection shows
while it is a draft and not once it is approved. After it, the
coordinator's view - every approved order on the Sales Order pages, to
read and track, never to change.

It checks the refusals too: the wrong role, an advance of nothing, the
wrong number of serials, a serial twice, one not on the shelf, dispatch
without the documents - and that holding an order after its units were
issued puts them back on the shelf.

Run seed_sales_team.py and seed_fulfilment_roles.py first. Everything it
creates is removed again, catalogue units included.

    docker exec -w /app backend_app python test_order_journey.py
"""

import sys
import uuid
from datetime import datetime, timezone

import requests

from seed_sales_team import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    BASE,
    TEAM_PASSWORD,
    api,
    email_for,
    login,
    rows,
    sign_off_order,
)

TAG = uuid.uuid4().hex[:6].upper()
MODEL = f"JRN-{TAG}"
SERIALS = [f"JRN-{TAG}-{n}" for n in (1, 2, 3)]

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
created_orders: list[int] = []
created_invoices: list[int] = []
created_keys: list[str] = []

try:
    admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    token["owner"] = login(email_for("am_north_1"), TEAM_PASSWORD)
    token["ceo"] = login(email_for("ceo"), TEAM_PASSWORD)

    for key in ("coordinator", "accounts", "production", "logistics"):
        token[key] = login(f"{key}@mailinator.com", TEAM_PASSWORD)

    owner = token["owner"]
    now = datetime.now(timezone.utc)

    print("Signed in as the super admin, a salesperson and the four desks.")

    # A product of our own, three units with their own serials, so the
    # shelf this test counts down is one nobody else is using.
    for serial in SERIALS:
        made = api("post", "/inventory/items", admin, json={
            "name": f"Journey Panel {TAG}",
            "serial_number": serial,
            "product_type_code": "DISPLAY",
            "category": "Interactive Panels",
            "attributes": {
                "rate": 1000,
                "unit": "Nos",
                "instock": 1,
                "case_size": 1,
                "model_number": MODEL,
                "specification": "Test unit",
            },
        })

        if made.status_code >= 400:
            raise RuntimeError(f"could not stock {serial}: {made.text[:160]}")

    def raise_order(label, qty, rate=1000, product=None, sku=None):
        created = api("post", "/orders", owner, json={
            "customer_name": f"{label} {TAG}",
            "company_name": "Journey Test School",
            "state": "Uttar Pradesh",
            "order_date": now.isoformat(),
            "shipping_address": {
                "street": "1 Test Road", "city": "Noida",
                "state": "Uttar Pradesh", "pin": "201301",
            },
            "items": [{
                "product": product or f"Journey Panel {TAG}",
                "sku": sku or MODEL,
                "qty": qty,
                "rate": rate,
                "tax_rate": 18,
            }],
        })

        order = created.json()["data"]
        created_orders.append(order["id"])

        sign_off_order(order, owner)
        api("put", f"/orders/{order['id']}/status", owner, json={"status": "CONFIRMED"})

        raised = api("post", "/proforma-invoices", owner, json={
            "sales_order_id": order["id"],
            "status": "DRAFT",
            "advance_percent": 30,
        })
        created_invoices.append(raised.json()["data"]["id"])

        return api("get", f"/orders/{order['id']}", admin).json()["data"]

    def status_of(order_id):
        return api("get", f"/orders/{order_id}", admin).json()["data"]["status"]

    def decide(who, order_id, **body):
        return api("put", f"/fulfilment/orders/{order_id}/decide", token[who], json={
            "approve": True, **body,
        })

    def on_desk(desk, who, order_id):
        queue = api("get", f"/fulfilment/{desk}", token[who]).json()["data"]
        return next((o for o in queue["orders"] if o["id"] == order_id), None), queue

    # ======================================== 0. a rejection, superseded
    banner("0. A rejection shows while the order is a draft, not once it is approved")

    rejected = api("post", "/orders", owner, json={
        "customer_name": f"Rejected {TAG}",
        "company_name": "Journey Test School",
        "state": "Uttar Pradesh",
        "order_date": now.isoformat(),
        "items": [{"product": f"Journey Panel {TAG}", "sku": MODEL, "qty": 1, "rate": 1000, "tax_rate": 18}],
    }).json()["data"]
    created_orders.append(rejected["id"])

    def send_up(order, discount):
        return api("post", "/approvals", owner, json={
            "document_type": "SALES_ORDER",
            "document_id": order["id"],
            "document_number": order.get("order_number"),
            "price_type": "ECP",
            "discount_percent": discount,
            "document_value": order.get("grand_total") or 0,
        })

    raised = send_up(rejected, 12).json()["data"]
    api("put", f"/approvals/{raised['id']}/decide", admin, json={"approve": False, "remarks": "Too much off."})

    standing = api("get", f"/approvals/document/SALES_ORDER/{rejected['id']}", owner).json()["data"]
    check("a rejected order goes back to draft", status_of(rejected["id"]) == "DRAFT", status_of(rejected["id"]))
    check("and the draft shows the rejection", bool(standing) and standing["status"] == "REJECTED", str(standing and standing["status"]))

    resent = send_up(rejected, 0)
    check("resent at list price, it needs no signature", (resent.json() or {}).get("data") is None, resent.text[:120])
    api("put", f"/orders/{rejected['id']}/status", owner, json={"status": "CONFIRMED"})
    check("so it is approved", status_of(rejected["id"]) == "CONFIRMED", status_of(rejected["id"]))

    standing = api("get", f"/approvals/document/SALES_ORDER/{rejected['id']}", owner).json()["data"]
    check("and the old rejection no longer shows on it", standing is None, str(standing and standing["status"]))

    # ============================================ 1. the coordinator's desk
    banner("1. An approved order goes to the business coordinator")

    order = raise_order("Journey", qty=2)
    oid = order["id"]

    check("the order is approved", status_of(oid) == "CONFIRMED", status_of(oid))

    mine, queue = on_desk("coordination", "coordinator", oid)
    check("it lands on the coordinator's desk", mine is not None)
    check("not on the accounts desk", on_desk("accounts", "accounts", oid)[0] is None)
    check(
        "the desk shows the payment terms",
        bool(mine and mine.get("payment_terms") is not None or mine and mine.get("advance_percent")),
        str(mine and mine.get("payment_terms")),
    )
    check(
        "the desk has its own numbers",
        {"awaiting_check", "ready_to_process", "short_of_terms"} <= {k["key"] for k in queue["kpis"]},
        str([k["key"] for k in queue["kpis"]]),
    )

    for who in ("accounts", "production", "logistics", "owner"):
        check(
            f"{who} cannot open the coordinator's desk",
            api("get", "/fulfilment/coordination", token[who]).status_code == 403,
        )

    # ===================================== 1b. the Sales Order pages
    banner("1b. The coordinator reads every approved order on the Sales Order pages")

    listed = api("get", "/orders", token["coordinator"], params={"page": 1, "size": 500}).json()["data"]
    listed = listed.get("items", listed) if isinstance(listed, dict) else listed
    statuses = {o["status"] for o in listed}
    check("the list holds this order, raised by somebody else", oid in {o["id"] for o in listed})
    # Orders waiting on approval are listed when the role holds the
    # order.pending_approval.read tick (on by default) and hidden without
    # it - test_coordinator_pending_view.py covers both. Drafts never are.
    check("and no draft or cancelled order", not statuses & {"DRAFT", "CANCELLED"}, str(statuses))

    draft = api("post", "/orders", owner, json={
        "customer_name": f"Draft {TAG}",
        "order_date": now.isoformat(),
        "items": [{"product": "Panel", "qty": 1, "rate": 1000, "tax_rate": 18}],
    }).json()["data"]
    created_orders.append(draft["id"])
    check("a draft cannot be opened", api("get", f"/orders/{draft['id']}", token["coordinator"]).status_code == 403)

    opened = api("get", f"/orders/{oid}", token["coordinator"])
    check("the approved order opens", opened.status_code == 200, f"{opened.status_code}")
    check("with its sales order PDF", bool(opened.json()["data"].get("can_download_pdf")))
    check("and its proforma invoice", len(rows(api("get", "/proforma-invoices", token["coordinator"], params={"sales_order_id": oid}))) == 1)
    check("and its history", api("get", f"/orders/{oid}/activities", token["coordinator"]).status_code == 200)

    edited = api("put", f"/orders/{oid}", token["coordinator"], json={"remarks": "Changed by the coordinator."})
    check("but the coordinator cannot change it", edited.status_code == 403, f"{edited.status_code} {edited.text[:100]}")

    # ======================================== 2. only they can process it
    banner("2. Process Order is the coordinator's, and only after the advance")

    r = api("post", f"/orders/{oid}/process", token["ceo"])
    check("the CEO cannot process it", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    r = api("post", f"/orders/{oid}/process", owner)
    check("the salesperson cannot process it", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    r = api("post", f"/orders/{oid}/process", token["accounts"])
    check("accounts cannot process it", r.status_code == 403, f"{r.status_code}")

    r = api("post", f"/orders/{oid}/process", token["coordinator"])
    check("the coordinator cannot process it before the advance", r.status_code == 409, f"{r.status_code} {r.text[:100]}")

    # ================================================ 3. the advance
    banner("3. The coordinator records the advance and accepts it")

    r = api("put", f"/orders/{oid}/status", token["coordinator"], json={"status": "ADVANCE_ACCEPTED"})
    check("the coordinator cannot skip the advance through the status endpoint", r.status_code == 409, f"{r.status_code}")

    r = decide("coordinator", oid, advance_amount=0)
    check("an advance of nothing is refused", r.status_code == 400, f"{r.status_code}")

    r = decide("accounts", oid, advance_amount=100)
    check("accounts cannot accept it for them", r.status_code == 403, f"{r.status_code}")

    advance = round(float(order["grand_total"]) * 0.3, 2)
    r = decide("coordinator", oid, advance_amount=advance, remarks="NEFT received.")
    check("the coordinator accepts it", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    check("the order moves to advance accepted", status_of(oid) == "ADVANCE_ACCEPTED", status_of(oid))

    invoice = api("get", f"/proforma-invoices/{created_invoices[0]}", admin).json()["data"]
    check(
        "the advance is on the proforma invoice",
        abs(float(invoice["amount_paid"]) - advance) < 1,
        str(invoice["amount_paid"]),
    )

    # ================================================ 4. processing it
    banner("4. The coordinator processes it to accounts")

    r = api("post", f"/orders/{oid}/process", token["coordinator"])
    check("the coordinator processes it", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    check("the order is with accounts", status_of(oid) == "ORDER_PROCESSED", status_of(oid))

    mine, _ = on_desk("accounts", "accounts", oid)
    check("it lands on the accounts desk", mine is not None)
    check(
        "accounts see the advance received, not nothing",
        bool(mine and abs(mine["advance_received"] - advance) < 1),
        str(mine and mine["advance_received"]),
    )

    # ============================================= 5. accounts verify
    banner("5. Accounts verify, and the balance is kept")

    r = decide("accounts", oid, remarks="In the bank.")
    check("verifying with no received date is refused", r.status_code == 400 and "date" in r.text, f"{r.status_code} {r.text[:160]}")

    r = decide("accounts", oid, remarks="In the bank.", received_date="2999-01-01")
    check("a received date in the future is refused", r.status_code == 400 and "future" in r.text, f"{r.status_code} {r.text[:160]}")

    r = decide("accounts", oid, remarks="In the bank.", received_date="not a date")
    check("a received date that is not a date is refused", r.status_code == 422, f"{r.status_code}")
    check("and the order has not moved", status_of(oid) == "ORDER_PROCESSED", status_of(oid))

    r = decide("accounts", oid, remarks="In the bank.", received_date=TODAY)
    check("accounts verify the payment", r.status_code == 200, f"{r.status_code} {r.text[:160]}")

    from sqlalchemy import text as sql

    from app.database.postgres import SessionLocal

    session = SessionLocal()
    stored = session.execute(
        sql("select advance_received_date, balance_received_date from sales_order where id = :i"), {"i": oid}
    ).one()
    session.close()
    check("the received date is kept on the order", str(stored[0]) == TODAY and stored[1] is None, str(stored))

    history = rows(api("get", f"/orders/{oid}/activities", admin))
    check(
        "and written into the history",
        any("Received on" in (e.get("description") or "") for e in history),
    )
    check("the order is payment verified", status_of(oid) == "PAYMENT_VERIFIED", status_of(oid))

    now_order = api("get", f"/orders/{oid}", admin).json()["data"]
    check(
        "the balance after the advance is stored on the order",
        abs(float(now_order.get("outstanding_balance") or 0) - (float(order["grand_total"]) - advance)) < 1,
        str(now_order.get("outstanding_balance")),
    )

    # ====================================== 6. production name the units
    banner("6. Production name a serial for every unit")

    r = decide("production", oid, remarks="Taken in.")
    check("production take it into procurement", r.status_code == 200 and status_of(oid) == "PROCUREMENT", status_of(oid))

    found = api("get", "/fulfilment/serials/check", token["production"], params={
        "serial": SERIALS[0], "order_id": oid, "line": 0,
    }).json()["data"]
    check("a serial on the shelf is found and in stock", found["found"] and found["in_stock"], str(found))
    check("and recognised as this line's product", found.get("matches_line") is True, str(found))

    missing = api("get", "/fulfilment/serials/check", token["production"], params={
        "serial": f"NOPE-{TAG}",
    }).json()["data"]
    check("a serial that does not exist is reported", missing["found"] is False, str(missing))

    check(
        "logistics cannot use the serial check",
        api("get", "/fulfilment/serials/check", token["logistics"], params={"serial": SERIALS[0]}).status_code == 403,
    )

    r = api("put", f"/orders/{oid}/status", token["production"], json={"status": "READY"})
    check("production cannot skip the serials through the status endpoint", r.status_code == 409, f"{r.status_code} {r.text[:120]}")

    r = decide("production", oid, serials=[{"line": 0, "serial": SERIALS[0]}])
    check("one serial for two units is refused", r.status_code == 400, f"{r.status_code} {r.text[:120]}")

    r = decide("production", oid, serials=[{"line": 0, "serial": SERIALS[0]}, {"line": 0, "serial": SERIALS[0]}])
    check("the same serial twice is refused", r.status_code == 400, f"{r.status_code}")

    r = decide("production", oid, serials=[{"line": 0, "serial": SERIALS[0]}, {"line": 0, "serial": f"NOPE-{TAG}"}])
    check("a serial not on the shelf is refused", r.status_code == 400 and "not in inventory" in r.text, r.text[:160])
    check("and nothing moved", status_of(oid) == "PROCUREMENT", status_of(oid))

    r = decide("production", oid, serials=[{"line": 0, "serial": SERIALS[0]}, {"line": 0, "serial": SERIALS[1]}])
    check("both serials mark it ready", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    check("the order is ready to dispatch", status_of(oid) == "READY", status_of(oid))

    gone = api("get", "/fulfilment/serials/check", token["production"], params={"serial": SERIALS[0]}).json()["data"]
    check("an issued serial is no longer on the shelf", gone["found"] is False and "issued" in (gone.get("message") or ""), str(gone))

    catalogue = rows(api("get", "/inventory/items", admin, params={"search": MODEL}))
    left = sorted(s for item in catalogue for s in (item.get("serial_numbers") or []))
    check("the catalogue now holds only the unit not issued", left == [SERIALS[2]], str(left))

    detail = api("get", f"/fulfilment/orders/{oid}", token["logistics"]).json()["data"]
    issued = [m for m in detail["stock_movements"] if m["direction"] == "OUT"]
    check("an outgoing record is kept for each unit", sorted(m["serial_number"] for m in issued) == SERIALS[:2], str(issued))
    check("each says who issued it and when", all(m.get("actor") and m.get("created_at") for m in issued), str(issued[:1]))

    from app.database.mongodb import sync_mongo_db

    places = [row.get("place") for row in sync_mongo_db["inventory_movements"].find({"order_id": oid, "direction": "OUT"})]
    check("and where it is going", all(p and "Noida" in p for p in places), str(places))

    # ===================================== 6a. accounts raise the tax invoice
    banner("6a. Accounts raise the tax invoice before logistics see it")

    mine, _ = on_desk("accounts", "accounts", oid)
    check("a ready order lands on the accounts desk", mine is not None)
    check("not on logistics yet", on_desk("logistics", "logistics", oid)[0] is None)

    form = api("get", f"/tax-invoices/orders/{oid}/form", token["accounts"]).json()["data"]
    draft = form.get("draft") or {}
    pis = rows(api("get", "/proforma-invoices", admin, params={"sales_order_id": oid}))
    latest_pi = max(pis, key=lambda p: p["id"]) if pis else {}
    advance = latest_pi.get("advance_percent")
    pi_mode = f"{30 if advance is None else float(advance):g}% Advance"
    check("the form is filled from the latest PI", draft.get("reference", "").startswith("PI-"),
          str({k: draft.get(k) for k in ("reference", "mode_of_payment")}))
    check("Mode/Terms of Payment is as the PI prints it", draft.get("mode_of_payment") == pi_mode,
          f"{draft.get('mode_of_payment')!r} vs PI {pi_mode!r}")
    pi_terms_list = [str(t).strip() for t in (latest_pi.get("commercial_terms") or []) if str(t).strip()]
    check("the PI's terms & conditions come with it", draft.get("terms") == pi_terms_list, str(draft.get("terms"))[:120])
    check("the seller is the PI's: the company is known, nobody is asked", bool(form.get("company_id")),
          str(form.get("company_id")))
    check("the consignee comes filled (the PI's address, else the order's)",
          (draft.get("ship_to") or {}).get("city") == "Noida", str(draft.get("ship_to")))
    check("with the serials production issued", sorted((draft.get("items") or [{}])[0].get("serials") or []) == SERIALS[:2],
          str((draft.get("items") or [{}])[0].get("serials")))
    check("below Rs 50,000 no e-way bill is needed", draft.get("needs_eway_bill") is False)

    r = decide("accounts", oid)
    check("accounts cannot pass it on without a tax invoice", r.status_code == 400 and "tax invoice" in r.text, r.text[:140])
    fields = {k: draft.get(k) for k in ("mode_of_payment", "reference", "buyer_order_no", "other_references",
                                         "dispatched_through", "destination", "terms_of_delivery")}
    # The test's units name no company: Accounts choose it, as on the form.
    fields["company_id"] = form.get("company_id") or (form.get("companies") or [{}])[0].get("id")
    r = api("post", f"/tax-invoices/orders/{oid}", token["accounts"], json={**fields, "vehicle_number": ""})
    check("it is not generated with the vehicle number missing", r.status_code == 400 and "Motor Vehicle" in r.text, r.text[:140])
    r = api("post", f"/tax-invoices/orders/{oid}", token["production"], json={**fields, "vehicle_number": "UP14JT1003"})
    check("production cannot raise it (not ticked in Roles & Access)",
          r.status_code == 403 and "Roles & Access" in r.text, f"{r.status_code} {r.text[:120]}")
    r = api("post", f"/tax-invoices/orders/{oid}", token["accounts"],
            json={**fields, "vehicle_number": "UP14JT1003", "ship_to": {"street": "Elsewhere", "city": "Delhi"}})
    check("changing the ship-to needs its permission", r.status_code == 403, str(r.status_code))
    # As the screen sends it: only the buyer's order and the vehicle.
    screen = {"buyer_order_no": "PO-JOURNEY-1", "vehicle_number": "up 14 jt 1003"}
    if not form.get("company_id"):
        screen["company_id"] = fields["company_id"]
    r = api("post", f"/tax-invoices/orders/{oid}", token["accounts"], json=screen)
    tax = r.json().get("data") or {}
    check("the rest of the voucher is the PI's", tax.get("mode_of_payment") == pi_mode
          and tax.get("reference") == draft.get("reference") and tax.get("dispatched_through") == "By Road"
          and tax.get("buyer_order_no") == "PO-JOURNEY-1", str({k: tax.get(k) for k in ("mode_of_payment", "reference", "dispatched_through", "buyer_order_no")}))
    check("the invoice carries the PI's terms", tax.get("terms") == pi_terms_list, str(tax.get("terms"))[:120])
    check("accounts generate the tax invoice", r.status_code == 200 and tax.get("invoice_number", "").startswith("TI/"),
          r.text[:160])
    check("numbered TI/<n>/<yy-yy>", bool(__import__("re").fullmatch(r"TI/\d+/\d{2}-\d{2}", tax.get("invoice_number", ""))),
          tax.get("invoice_number"))
    check("the vehicle is tidied", tax.get("vehicle_number") == "UP14JT1003", tax.get("vehicle_number"))
    check("the serials are on the invoice", sorted(tax["items"][0]["serials"]) == SERIALS[:2] if tax.get("items") else False)
    r = api("post", f"/tax-invoices/orders/{oid}", token["accounts"], json={**fields, "vehicle_number": "UP14JT1003"})
    check("a second tax invoice for the same order is refused", r.status_code == 409, str(r.status_code))
    pdf = requests.get(f"{BASE}/tax-invoices/{tax.get('id')}/pdf", headers={"Authorization": f"Bearer {token['logistics']}"}, timeout=60)
    check("logistics can download the tax invoice PDF", pdf.status_code == 200 and pdf.content[:4] == b"%PDF", str(pdf.status_code))
    r = decide("accounts", oid)
    check("with the invoice raised, accounts send it to logistics", r.status_code == 200 and status_of(oid) == "INVOICED",
          f"{r.status_code} {status_of(oid)} {r.text[:120]}")

    # A product the shelf does not hold, so moving it on takes no stock.
    big = raise_order("Big", qty=1, rate=60000, product=f"Journey Board {TAG}", sku=f"JRB-{TAG}")
    bid = big["id"]
    decide("coordinator", bid, advance_amount=round(float(big["grand_total"]) * 0.3, 2))
    api("post", f"/orders/{bid}/process", token["coordinator"])
    decide("accounts", bid, received_date=TODAY)
    api("put", f"/orders/{bid}/status", admin, json={"status": "PROCUREMENT"})
    api("put", f"/orders/{bid}/status", admin, json={"status": "READY"})
    # Moved on by the super admin: no units name its company, Accounts choose it.
    big_form = api("get", f"/tax-invoices/orders/{bid}/form", token["accounts"]).json()["data"]["draft"]
    check("Rs 50,000 and above needs an e-way bill", big_form.get("needs_eway_bill") is True, str(big_form.get("grand_total")))
    r = api("post", f"/tax-invoices/orders/{bid}", token["accounts"], json={
        **{k: big_form.get(k) for k in fields if k != "company_id"}, "company_id": fields["company_id"],
        "vehicle_number": "UP14JT1003"})
    big_tax = r.json().get("data") or {}
    r = decide("accounts", bid)
    check("it cannot go to logistics without its e-way bill", r.status_code == 400 and "e-way bill" in r.text, r.text[:140])
    settings = api("get", "/tax-invoices/eway-settings", token["accounts"]).json()["data"]
    if not settings["can_generate"]:
        r = api("post", f"/tax-invoices/{big_tax.get('id')}/eway-bill", token["accounts"], json={"vehicle_number": "UP14JT1003"})
        check("without the API set up, generating says to use the portal", r.status_code == 409 and "ewaybillgst" in r.text, r.text[:140])
    r = api("put", f"/tax-invoices/{big_tax.get('id')}/eway-bill", token["accounts"], json={
        "eway_bill_no": "1234", "eway_bill_date": f"{TODAY}T10:00", "eway_valid_upto": f"{TODAY}T23:59",
        "transport_mode": "1", "distance_km": 20, "vehicle_number": "UP14JT1003"})
    check("an e-way bill number must be 12 digits", r.status_code == 400, r.text[:120])
    r = api("put", f"/tax-invoices/{big_tax.get('id')}/eway-bill", token["accounts"], json={
        "eway_bill_no": "4817 1946 1629", "eway_bill_date": f"{TODAY}T10:00", "eway_valid_upto": f"{TODAY}T23:59",
        "transport_mode": "1", "distance_km": 20, "vehicle_number": "UP14JT1003",
        "transporter_id": "88AAECS4363H1ZA", "transporter_name": "Safexpress"})
    check("accounts record the e-way bill made on the portal",
          r.status_code == 200 and r.json()["data"]["eway_bill_no"] == "481719461629", r.text[:160])
    ewb = requests.get(f"{BASE}/tax-invoices/{big_tax.get('id')}/eway-bill/pdf",
                       headers={"Authorization": f"Bearer {token['accounts']}"}, timeout=60)
    check("the e-way bill downloads as a PDF", ewb.status_code == 200 and ewb.content[:4] == b"%PDF", str(ewb.status_code))
    r = decide("accounts", bid)
    check("with its e-way bill it goes to logistics", r.status_code == 200 and status_of(bid) == "INVOICED", r.text[:140])

    # ============================================ 7. logistics send it
    banner("7. Logistics upload the documents and send it out")

    mine, queue = on_desk("logistics", "logistics", oid)
    check("it lands on the logistics desk", mine is not None)
    check(
        "the desk counts it as missing documents",
        next(k["value"] for k in queue["kpis"] if k["key"] == "documents_pending") >= 1,
    )

    r = api("put", f"/orders/{oid}/status", token["logistics"], json={"status": "DISPATCHED"})
    check("logistics cannot skip the documents through the status endpoint", r.status_code == 409, f"{r.status_code}")

    r = decide("logistics", oid)
    check("it cannot be dispatched without the documents", r.status_code == 400 and "Invoice Copy" in r.text, r.text[:160])

    uploaded = api(
        "post", "/attachments", token["logistics"],
        files={"file": (f"docket-{TAG}.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
    ).json()["data"]
    created_keys.append(uploaded["key"])

    r = api("put", f"/fulfilment/orders/{oid}/documents", token["production"], json={"kind": "invoice_copy", **uploaded})
    check("production cannot upload dispatch documents", r.status_code == 403, f"{r.status_code}")

    for kind in ("invoice_copy", "insurance_copy"):
        r = api("put", f"/fulfilment/orders/{oid}/documents", token["logistics"], json={"kind": kind, **uploaded})
        check(f"logistics upload the {kind.replace('_', ' ')}", r.status_code == 200, f"{r.status_code} {r.text[:120]}")

    r = decide("logistics", oid)
    check("two of three is still refused", r.status_code == 400 and "Docket Slip" in r.text, r.text[:160])

    r = api("put", f"/fulfilment/orders/{oid}/documents", token["logistics"], json={"kind": "docket_slip", **uploaded})
    check("logistics upload the docket slip", r.status_code == 200, f"{r.status_code}")

    for stage in ("DISPATCHED", "OUT_FOR_DELIVERY", "DELIVERED"):
        extra = {}
        r = decide("logistics", oid, **extra)
        check(f"logistics mark it {stage.lower().replace('_', ' ')}", r.status_code == 200 and status_of(oid) == stage, f"{r.status_code} {status_of(oid)} {r.text[:100]}")
        if stage == "OUT_FOR_DELIVERY":
            # No vehicle or driver typed: the vehicle is the tax invoice's.
            got = api("get", f"/orders/{oid}", admin).json()["data"]
            check("out for delivery takes the vehicle from the tax invoice",
                  got.get("delivery_vehicle_number") == "UP14JT1003", str(got.get("delivery_vehicle_number")))
            passes = rows(api("get", "/gate-passes/", admin, params={"sales_order_id": oid}))
            check("the gate pass carries the tax invoice number, not the PI",
                  passes and passes[0].get("dc_invoice_no") == tax.get("invoice_number")
                  and passes[0].get("vehicle_number") == "UP14JT1003", str(passes[:1])[:200])

    # ============================================= 8. the activity log
    banner("8. The sales order's activity log tells the whole story")

    actions = [e.get("action") for e in rows(api("get", f"/orders/{oid}/activities", admin))]

    check(
        "the coordinator still opens it once delivered",
        api("get", f"/orders/{oid}", token["coordinator"]).status_code == 200,
    )

    for expected in (
        "Advance Accepted", "Order Processed", "Payment Verified",
        "Ready To Dispatch", "Tax Invoice Created", "Tax Invoice Generated",
        "Invoice Copy Uploaded", "Docket Slip Uploaded",
        "Order Dispatched", "Out For Delivery", "Order Delivered",
    ):
        check(f"it records {expected}", expected in actions, str(actions[:12]))

    # ======================================== 9. a hold puts units back
    banner("9. Holding an order after its units were issued puts them back")

    held = raise_order("Held", qty=1)
    hid = held["id"]

    decide("coordinator", hid, advance_amount=round(float(held["grand_total"]) * 0.3, 2))
    api("post", f"/orders/{hid}/process", token["coordinator"])
    decide("accounts", hid, received_date=TODAY)
    decide("production", hid)
    r = decide("production", hid, serials=[{"line": 0, "serial": SERIALS[2]}])
    check("the last unit is issued to it", r.status_code == 200 and status_of(hid) == "READY", f"{r.status_code} {r.text[:120]}")

    # A ready order is with accounts for its tax invoice, so they hold it.
    r = api("put", f"/fulfilment/orders/{hid}/decide", token["accounts"], json={
        "approve": False, "remarks": "Customer asked to wait.",
    })
    check("accounts hold it", r.status_code == 200 and status_of(hid) == "ON_HOLD", status_of(hid))

    back = api("get", "/fulfilment/serials/check", token["production"], params={"serial": SERIALS[2]}).json()["data"]
    check("the unit is back on the shelf", back["found"] and back["in_stock"], str(back))

except Exception as exc:  # noqa: BLE001 - the report below still has to print
    failed.append(f"{section}: the run stopped - {exc}")
    print(f"\n  STOPPED  {exc}")

finally:
    banner("10. Clearing what the test created")

    try:
        from sqlalchemy import text

        from app.database.mongodb import sync_mongo_db
        from app.database.postgres import SessionLocal

        from app.services.inventory_service import InventoryService

        removed_units = InventoryService.items_col.delete_many(
            {"serial_number": {"$in": SERIALS}}
        ).deleted_count

        if created_orders:
            sync_mongo_db["inventory_movements"].delete_many(
                {"order_id": {"$in": created_orders}}
            )

        session = SessionLocal()

        def run(sql, **params):
            try:
                session.execute(text(sql), params)
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_orders:
            run("delete from tax_invoice where sales_order_id = any(:ids)", ids=created_orders)
            run("delete from gate_pass where sales_order_id = any(:ids)", ids=created_orders)

        if created_invoices:
            run("delete from notifications where module = 'proforma_invoice' and entity_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice_activity where proforma_invoice_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice where id = any(:ids)", ids=created_invoices)

        if created_orders:
            run("delete from notifications where module = 'sales_order' and entity_id = any(:ids)", ids=created_orders)
            run("delete from sales_approval where document_type = 'SALES_ORDER' and document_id = any(:ids)", ids=created_orders)
            run("delete from sales_order_activity where sales_order_id = any(:ids)", ids=created_orders)
            run("delete from sales_order where id = any(:ids)", ids=created_orders)

        if created_keys:
            run("delete from sales_attachment where key = any(:keys)", keys=created_keys)

        session.commit()

        left = session.execute(
            text("select count(*) from sales_order where id = any(:ids)"),
            {"ids": created_orders or [0]},
        ).scalar()

        session.close()

        import os

        from app.routes.attachment import ATTACHMENT_DIR

        for key in created_keys:
            try:
                os.remove(ATTACHMENT_DIR / key)
            except OSError:
                pass

        print(f"   removed {len(created_orders)} orders, {removed_units} catalogue units")
        print(f"   left behind: {left}")
    except Exception as exc:  # noqa: BLE001
        print("   could not clear up:", exc)

    print(f"\n{len(passed)} passed, {len(failed)} failed")

    for name in failed:
        print(f"  FAILED  {name}")

    sys.exit(1 if failed else 0)
