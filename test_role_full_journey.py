"""A real person's whole journey, lead to completed order, for each sales role.

An Area Manager, a Zonal Head, an AVP and the CEO each do what the screens
let them do, with every field filled in as a customer's details really are:

    Lead (all fields) -> contacted -> qualified -> converted to an Opportunity
    -> Proposal (billing and shipping addresses, lines, terms, advance)
    -> Sales Order (customer information, contact, PAN and GST, both
       addresses, PO number and date, payment terms, commercial terms,
       technical notes, a real catalogue product)
    -> Send For Approval -> the approvers the advance asks for sign
    -> proforma invoice -> the business coordinator accepts the advance
    -> processed -> accounts verify -> production name a serial for every
       unit -> logistics upload the three documents, dispatch, name the
       vehicle and driver, deliver -> the salesperson signs off the
       installation -> accounts take the balance -> Completed -> the buyer
       is a customer.

Each runs twice: with an advance (30%), where who signs is the AVP then the
CEO, and with none (0%), where it goes to the Founder - whatever the role,
the customer or the discount. The order's own raiser is taken off the levels
they hold, so an AVP's goes to the CEO alone and the CEO's own needs nobody.

It reads the guarded mail log of the server it is run against
(/tmp/guarded_mail.jsonl, see guarded_server.py) and checks, at each step,
who was written to: the ask goes to the one person the step names, with the
order attached; the decision comes back to the raiser; the desk letters go
to the desk and not to the sales line. Nothing is ever delivered outside
mailinator.

The last section changes who signs on Masters > Sales Order Approval, runs a
journey into it, and checks that the change took effect for the next order,
that mail followed it, and that the lists are put back exactly as found.

Run seed_sales_team.py and seed_fulfilment_roles.py first. Everything it
creates is removed again, stock and customers included.

    docker exec -w /app backend_app python /tmp/run_live.py test_role_full_journey.py
"""

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from seed_sales_team import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    TEAM_PASSWORD,
    api,
    email_for,
    login,
    rows,
)

TAG = uuid.uuid4().hex[:6].upper()
MODEL = f"RJ-{TAG}"
MAIL_LOG = "/tmp/guarded_mail.jsonl"
RULES_KEY = "sales_order_approval_rules"
TODAY = datetime.now(timezone.utc).date().isoformat()

#: A GSTIN and a PAN that pass the server's own checks.
GST = "09AAACQ7899Q1Z6"
PAN = "AAACQ7899Q"
COI = "U74999DL2016PTC123456"

#: Whoever holds each role in the seeded team, for reading the mail log.
ROLE_ADDRESS = {
    "AVP": email_for("avp"),
    "CEO": email_for("ceo"),
    "Founder": email_for("founder"),
    "Accounts": "accounts@mailinator.com",
}
SALES_LINE = {email_for(k) for k in ("zh_north", "avp", "ceo", "founder")}
DESKS = {f"{k}@mailinator.com" for k in ("coordinator", "accounts", "production", "logistics")}

#: Who raises it, how it is described, and what an order of theirs asks.
PEOPLE = [
    ("am_north_1", "Area Manager"),
    ("zh_north", "Zonal Head"),
    ("avp", "AVP"),
    ("ceo", "CEO"),
]
WITH_ADVANCE = {"am_north_1": ["AVP", "CEO"], "zh_north": ["AVP", "CEO"], "avp": ["CEO"], "ceo": []}
WITHOUT_ADVANCE = {key: ["Founder"] for key, _ in PEOPLE}

passed, failed = [], []
section = ""


def check(name, condition, detail=""):
    (passed if condition else failed).append(f"{section}: {name}")
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def banner(title):
    global section
    section = title
    print(f"\n{title}")


def mark() -> int:
    """Where the mail log has got to."""

    if not os.path.exists(MAIL_LOG):
        return 0

    with open(MAIL_LOG) as handle:
        return sum(1 for _ in handle)


def mails_since(start: int) -> list[dict]:
    if not os.path.exists(MAIL_LOG):
        return []

    with open(MAIL_LOG) as handle:
        return [json.loads(line) for line in list(handle)[start:]]


def addressed(mail: dict) -> set[str]:
    return {a.lower() for a in mail["to"] + mail["cc"] + mail["bcc"]}


token: dict[str, str] = {}
created = {"leads": [], "opportunities": [], "quotations": [], "orders": [], "invoices": [], "customers": []}
created_keys: list[str] = []
SERIALS: list[str] = []
#: Not read yet: the lists are only put back if they were actually read first.
UNREAD = object()
rules_before = UNREAD
all_mail_start = 0


def stored_rules():
    from sqlalchemy import text

    from app.database.postgres import SessionLocal

    with SessionLocal() as db:
        return db.execute(text("select value from app_setting where key = :k"), {"k": RULES_KEY}).scalar()


def put_rules_back():
    from sqlalchemy import text

    from app.database.postgres import SessionLocal

    if rules_before is UNREAD:
        return

    with SessionLocal() as db:
        if rules_before is None:
            db.execute(text("delete from app_setting where key = :k"), {"k": RULES_KEY})
        else:
            db.execute(text("update app_setting set value = :v where key = :k"), {"v": rules_before, "k": RULES_KEY})

        db.commit()


try:
    all_mail_start = mark()
    rules_before = stored_rules()

    admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    token["admin"] = admin

    # The journeys expect the standard lists, so they are set (and put back as
    # found at the end) rather than assumed to be what Masters holds today.
    standard = api("put", "/approvals/rules", admin, json={"with_advance": ["AVP", "CEO"], "without_advance": ["Founder"]})
    check("the standard approval lists are set for the run", standard.status_code == 200, f"{standard.status_code} {standard.text[:120]}")

    for key, _ in PEOPLE:
        token[key] = login(email_for(key), TEAM_PASSWORD)

    token["founder"] = login(email_for("founder"), TEAM_PASSWORD)

    for key in ("coordinator", "accounts", "production", "logistics"):
        token[key] = login(f"{key}@mailinator.com", TEAM_PASSWORD)

    print("Signed in as the super admin, the sales line and the four desks.")

    now = datetime.now(timezone.utc)

    # -------------------------------------------------------- master data
    customer_type = next((c for c in rows(api("get", "/customer-types/", admin)) if "corporate" in str(c.get("name")).lower()), None) \
        or rows(api("get", "/customer-types/", admin))[0]
    delhi = next((s for s in rows(api("get", "/states/", admin)) if str(s.get("name")).lower() == "delhi"), None) \
        or rows(api("get", "/states/", admin))[0]
    source = rows(api("get", "/lead-sources/", admin))[0]
    categories = api("get", "/leads/product-categories", token["am_north_1"]).json()
    categories = categories.get("data", categories) if isinstance(categories, dict) else categories
    category = (categories[0] if categories else None)
    category = category.get("name") if isinstance(category, dict) else category

    # ------------------------------------------------ stock to be sold
    # Two units per journey: eleven journeys, and a few spare.
    for n in range(26):
        serial = f"RJ-{TAG}-{n:02d}"
        SERIALS.append(serial)
        made = api("post", "/inventory/items", admin, json={
            "name": f"Journey Panel {TAG}", "serial_number": serial, "product_type_code": "DISPLAY",
            "category": "Interactive Panels",
            "attributes": {"rate": 100000, "unit": "Nos", "instock": 1, "case_size": 1,
                           "model_number": MODEL, "hsn_code": "85285900", "specification": "Test unit"},
        })

        if made.status_code >= 400:
            raise RuntimeError(f"could not stock {serial}: {made.text[:160]}")

    print(f"Stocked {len(SERIALS)} units of {MODEL}.")

    def journey(key: str, role: str, advance: float, expected: list[str], *, label: str | None = None, number: int = 0):
        """One person's whole journey; returns the order, or None if it stopped."""

        who = token[key]
        raiser = email_for(key)
        name = label or f"{role}, {advance:g}% advance"
        organisation = f"Journey School {TAG} {key} {int(advance)}"
        buyer = f"buyer.{key}.{int(advance)}.{TAG.lower()}@mailinator.com".replace("_", ".")
        banner(f"{name}: lead to completed order")
        start = mark()

        # ------------------------------------------------------- lead
        lead = api("post", "/leads/", who, json={
            "title": f"{organisation} - interactive panels",
            "description": "Wants 75 inch interactive panels for 2 classrooms.",
            "status": "new",
            "contact_name": "Ramesh Gupta", "organization_name": organisation, "email": buyer,
            "mobile_number": "+91 9812345670", "website": "www.journeyschool.example",
            "office_address": "12 Ring Road, Lajpat Nagar", "city": "Delhi", "zip_code": "110024", "country": "India",
            "gst_number": GST, "pan_number": PAN, "coi_number": COI, "designation": "Principal",
            "remarks": "Met at the education fair.", "customer_type_id": customer_type["id"],
            "state_id": delhi["id"], "lead_source_id": source["id"], "product_category": category,
        })
        check("the lead is added with every field filled in", lead.status_code == 200, f"{lead.status_code} {lead.text[:200]}")

        if lead.status_code != 200:
            return None

        lead_id = lead.json()["data"]["id"]
        created["leads"].append(lead_id)

        for status in ("CONTACTED", "QUALIFIED"):
            r = api("put", f"/leads/{lead_id}/progress", who, json={"stage": "lead", "status": status, "remarks": f"Marked {status.lower()}."})
            check(f"the lead is marked {status.lower()}", r.status_code == 200, f"{r.status_code} {r.text[:120]}")

        # ------------------------------------------------ opportunity
        opp = api("post", f"/leads/{lead_id}/convert", who, json={
            "title": f"{organisation} expansion", "description": "Two classrooms.", "deal_value": 250000,
            "priority": "High", "expected_closing_date": (now + timedelta(days=30)).isoformat(),
            "shipping_address": "12 Ring Road, Lajpat Nagar", "shipping_city": "Delhi", "shipping_state": "Delhi",
            "shipping_zip_code": "110024", "shipping_country": "India",
            "requirements": "2 x 75 inch panels, wall mounted.", "purchase_timeline": "Immediate (0-15 days)",
            "demo_status": "Completed",
            "product_items": [{"product": f"Journey Panel {TAG}", "model": MODEL, "sku": MODEL, "quantity": 2, "unit_price": 100000}],
        })
        check("the lead becomes an opportunity, details carried over", opp.status_code == 200, f"{opp.status_code} {opp.text[:200]}")

        if opp.status_code != 200:
            return None

        opportunity = opp.json()["data"]
        created["opportunities"].append(opportunity["id"])
        check("and the organisation travelled with it", organisation in json.dumps(opportunity), str(opportunity)[:120])

        # ---------------------------------------------------- proposal
        address = {"street": "12 Ring Road, Lajpat Nagar", "city": "Delhi", "state": "Delhi", "pin": "110024", "country": "India"}
        proposal = api("post", "/quotations/", who, json={
            "opportunity_id": opportunity["id"], "opportunity_name": f"{organisation} expansion",
            "organization_name": organisation, "contact_name": "Ramesh Gupta", "designation": "Principal",
            "email": buyer, "mobile_number": "+91 9812345670", "customer_type": customer_type["name"],
            "quotation_date": now.isoformat(), "validation_date": (now + timedelta(days=30)).isoformat(),
            "billing_address": address, "shipping_address": address, "shipping_same_as_billing": True,
            "items": [{"product": f"Journey Panel {TAG}", "model": MODEL, "sku": MODEL, "hsn": "85285900",
                       "quantity": 2, "unit_price": 100000, "discount": 5, "tax": 18}],
            "freight_charges": 2000, "installation_lumpsum": 5000, "gst_percent": 18, "advance_percent": advance,
            "remarks": "Valid for 30 days.",
        })
        check("a proposal is raised with both addresses and its terms", proposal.status_code == 200, f"{proposal.status_code} {proposal.text[:200]}")

        if proposal.status_code == 200:
            quotation = proposal.json()["data"]
            created["quotations"].append(quotation["id"])
            check("its total is worked out from the lines", float(quotation.get("total_payable") or 0) > 190000, str(quotation.get("total_payable")))
            check("and it needs no approval to go to the customer", quotation.get("status") == "DRAFT", str(quotation.get("status")))
            sent = api("put", f"/quotations/{quotation['id']}/status", who, json={"status": "SENT"})
            check("it is sent to the customer", sent.status_code == 200, f"{sent.status_code} {sent.text[:120]}")

        # ------------------------------------------------- sales order
        from app.core.payment_terms import wording_for

        info = {
            "registration": "Registered", "customer_type": customer_type["name"], "organization_name": organisation,
            "gst": GST, "pan": PAN, "cin": COI,
            "primary_contact": {"name": "Ramesh Gupta", "designation": "Principal", "phone": "+91 9812345670", "email": buyer},
        }
        order_request = {
            "customer_name": organisation, "company_name": organisation, "customer_type": customer_type["name"],
            "state": "Delhi", "opportunity_id": opportunity["id"], "order_date": now.isoformat(),
            "quotation_id": str(created["quotations"][-1]) if created["quotations"] else None,
            "po_number": f"PO-{TAG}-{key}-{int(advance)}", "po_date": (now - timedelta(days=1)).isoformat(),
            "customer_information": info, "billing_address": address, "shipping_address": address,
            "items": [{"product": f"Journey Panel {TAG}", "model": MODEL, "sku": MODEL, "hsn": "85285900",
                       "qty": 2, "rate": 100000, "discount": 5, "tax_rate": 18}],
            "freight_charges": 2000, "installation_lumpsum": 5000, "gst_percent": 18,
            "advance_percent": advance, "payment_terms": wording_for(advance),
            "commercial_terms": ["Prices are inclusive of installation.", "Delivery within 3 weeks of the advance."],
            "technical_notes": "Wall mount, 2 classrooms, power points ready.", "remarks": "Journey test order.",
        }
        placed = api("post", "/orders", who, json=order_request)
        check("the sales order is saved as a draft with every field", placed.status_code == 200 and placed.json()["data"]["status"] == "DRAFT",
              f"{placed.status_code} {placed.text[:200]}")

        if placed.status_code != 200:
            return None

        order = placed.json()["data"]
        oid = order["id"]
        created["orders"].append(oid)
        check("the server priced it from the catalogue and kept the advance",
              float(order["grand_total"]) > 190000 and float(order["advance_percent"]) == advance, f"{order['grand_total']} {order['advance_percent']}")
        check("and it says what was agreed", order.get("payment_terms") == wording_for(advance) and order.get("po_number"), str(order.get("payment_terms")))

        def status_of():
            return api("get", f"/orders/{oid}", admin).json()["data"]["status"]

        # -------------------------------------------------- approval
        if expected:
            early = api("put", f"/orders/{oid}/status", who, json={"status": "CONFIRMED"})
            check("it cannot be confirmed before it has been sent up and signed", early.status_code == 409, f"{early.status_code} {early.text[:100]}")
            before_ask = mark()
            sent_up = api("post", "/approvals", who, json={
                "document_type": "SALES_ORDER", "document_id": oid, "document_number": order.get("order_number"),
                "price_type": "ECP", "discount_percent": 5, "document_value": order.get("grand_total") or 0,
            })
            approval = (sent_up.json() or {}).get("data") if sent_up.status_code == 200 else None
            check("Send For Approval raises the request", approval is not None, f"{sent_up.status_code} {sent_up.text[:160]}")

            if approval is None:
                return order

            steps = [s["role"] for s in approval["steps"]]
            check(f"it asks {' then '.join(expected)} and nobody else", steps == expected, str(steps))
            check("the reason names the advance", ("No advance" if advance == 0 else f"{advance:g}% advance") in (approval.get("reason") or ""), str(approval.get("reason")))
            check("the order is held", status_of() == "PENDING_APPROVAL", status_of())

            for position, role in enumerate(expected):
                asked = [m for m in mails_since(before_ask) if m["subject"].startswith("Approval needed")]
                this = asked[position] if len(asked) > position else None
                check(f"the {role} is asked by email", this is not None, f"{len(asked)} ask(s)")

                if this:
                    check(f"{role}: it goes to them alone, nobody copied", addressed(this) == {ROLE_ADDRESS[role].lower()}, str(addressed(this)))
                    check(f"{role}: and carries the sales order PDF", any(str(f).endswith(".pdf") for f in this["attachments"]), str(this["attachments"]))
                    check(f"{role}: it is delivered (or, on a log-only server, addressed and not blocked)",
                          (this["delivered"] is True) and not this["blocked"], str((this["delivered"], this["blocked"])))

                holder = "founder" if role == "Founder" else role.lower()
                pending = {a["id"] for a in rows(api("get", "/approvals/pending", token[holder]))}
                check(f"the {role} has it in their queue", approval["id"] in pending)

                for other in ("zh_north", "am_north_1", "accounts"):
                    if other != key:
                        check(f"{other} does not", approval["id"] not in {a["id"] for a in rows(api("get", "/approvals/pending", token[other]))})

                decided = api("put", f"/approvals/{approval['id']}/decide", token[holder], json={"approve": True, "remarks": f"{role} approves."})
                check(f"the {role} approves", decided.status_code == 200, f"{decided.status_code} {decided.text[:120]}")

            check("fully approved, the order is confirmed", status_of() == "CONFIRMED", status_of())

            told = [m for m in mails_since(before_ask) if m["subject"].startswith("Approved")]
            check("the raiser is told, alone", len(told) == 1 and addressed(told[0]) == {raiser.lower()}, str([addressed(m) for m in told]))
            check(f"the Founder is {'asked' if 'Founder' in expected else 'never written to for approval'}",
                  ("Founder" in expected) == any(ROLE_ADDRESS["Founder"].lower() in addressed(m) for m in mails_since(before_ask) if m["subject"].startswith("Approval needed")))
        else:
            r = api("put", f"/orders/{oid}/status", who, json={"status": "CONFIRMED"})
            check("it is confirmed straight away - nobody is above them to ask", r.status_code == 200 and status_of() == "CONFIRMED", f"{r.status_code} {r.text[:120]}")
            asked = [m for m in mails_since(start) if m["subject"].startswith("Approval needed")]
            check("and no approval request is mailed", not asked, str([m["subject"] for m in asked]))

        # ------------------------------------------------- the invoice
        invoice = api("post", "/proforma-invoices", who, json={"sales_order_id": oid, "status": "DRAFT", "advance_percent": advance})
        check("a proforma invoice is raised on the confirmed order", invoice.status_code == 200, f"{invoice.status_code} {invoice.text[:160]}")

        if invoice.status_code != 200:
            return order

        created["invoices"].append(invoice.json()["data"]["id"])

        def decide(who_key, **body):
            return api("put", f"/fulfilment/orders/{oid}/decide", token[who_key], json={"approve": True, **body})

        # ---------------------------------------------- the coordinator
        check("it lands on the business coordinator's desk",
              oid in {o["id"] for o in api("get", "/fulfilment/coordination", token["coordinator"]).json()["data"]["orders"]})
        stage_letters = [m for m in mails_since(start) if m["subject"].startswith("Order Approved")]
        check("the coordinator desk is written to when the order is confirmed - whether it was signed or needed nobody",
              len(stage_letters) == 1, str([m["subject"] for m in mails_since(start)]))
        check("and only the desk, not the sales line",
              stage_letters and addressed(stage_letters[0]) and not addressed(stage_letters[0]) & SALES_LINE, str([addressed(m) for m in stage_letters]))

        grand = float(order["grand_total"])

        if advance > 0:
            r = decide("coordinator", advance_amount=0)
            check("an advance of nothing is refused", r.status_code == 400, f"{r.status_code}")
            received = round(grand * advance / 100, 2)
            r = decide("coordinator", advance_amount=received - 100)
            check("so is one short of the terms, and the order stays with the coordinator",
                  r.status_code == 400 and status_of() == "CONFIRMED", f"{r.status_code} {status_of()}")
        else:
            # No advance is asked for, so the coordinator accepts 0.
            received = 0.0

        r = decide("coordinator", advance_amount=received, remarks="Received by NEFT." if received else "Pay against delivery.")
        check("the coordinator accepts what was received", r.status_code == 200 and status_of() == "ADVANCE_ACCEPTED", f"{r.status_code} {r.text[:140]}")

        r = api("post", f"/orders/{oid}/process", token["coordinator"])
        check("the coordinator processes it to accounts", r.status_code == 200 and status_of() == "ORDER_PROCESSED", f"{r.status_code} {r.text[:120]}")

        # ----------------------------------------------------- accounts
        r = decide("accounts", remarks="In the bank.", received_date=TODAY)
        check("accounts verify the payment", r.status_code == 200 and status_of() == "PAYMENT_VERIFIED", f"{r.status_code} {r.text[:140]}")

        # --------------------------------------------------- production
        r = decide("production", remarks="Taken into procurement.")
        check("production take it in", r.status_code == 200 and status_of() == "PROCUREMENT", f"{r.status_code} {r.text[:120]}")
        units = [SERIALS.pop(0), SERIALS.pop(0)]
        r = decide("production", serials=[{"line": 0, "serial": units[0]}])
        check("one serial for two units is refused", r.status_code == 400, f"{r.status_code}")
        r = decide("production", serials=[{"line": 0, "serial": u} for u in units], remarks="Both units checked.")
        check("a serial for every unit marks it ready", r.status_code == 200 and status_of() == "READY", f"{r.status_code} {r.text[:140]}")

        # ---------------------------------------------------- logistics
        file = api("post", "/attachments", token["logistics"], files={"file": (f"docket-{TAG}.pdf", b"%PDF-1.4\n%test\n", "application/pdf")}).json()["data"]
        created_keys.append(file["key"])
        r = decide("logistics")
        check("it is not dispatched without the three documents", r.status_code == 400, f"{r.status_code}")

        for kind in ("invoice_copy", "insurance_copy", "docket_slip"):
            r = api("put", f"/fulfilment/orders/{oid}/documents", token["logistics"], json={"kind": kind, **file})
            check(f"logistics upload the {kind.replace('_', ' ')}", r.status_code == 200, f"{r.status_code}")

        for stage in ("DISPATCHED", "OUT_FOR_DELIVERY", "DELIVERED"):
            extra = {"vehicle_number": "DL 01 AB 1234", "driver_name": "Test Driver"} if stage == "OUT_FOR_DELIVERY" else {}
            r = decide("logistics", **extra)
            check(f"logistics move it to {stage.lower().replace('_', ' ')}", r.status_code == 200 and status_of() == stage, f"{r.status_code} {status_of()} {r.text[:100]}")

        # -------------------------------------------- install, then close
        r = api("put", f"/orders/{oid}/status", who, json={"status": "INSTALLED"})
        check(f"the {role} signs off the installation", r.status_code == 200 and status_of() == "INSTALLED", f"{r.status_code} {r.text[:140]}")

        r = decide("accounts", remarks="Balance settled.", received_date=TODAY)
        check("accounts take the balance and close it", r.status_code == 200 and status_of() == "COMPLETED", f"{r.status_code} {r.text[:140]}")

        # ------------------------------------------------------ afterwards
        activities = [e.get("action") for e in rows(api("get", f"/orders/{oid}/activities", admin))]
        for action in ("Advance Accepted", "Order Processed", "Payment Verified", "Ready To Dispatch", "Order Dispatched",
                       "Order Delivered", "Installation Completed"):
            check(f"the history records {action}", action in activities, str(activities[:14]))

        left = api("get", f"/orders/{oid}", who).json()["data"]
        check("the sales order still opens for its raiser, finished", left["status"] == "COMPLETED")
        listing = api("get", "/customers", admin, params={"search": organisation})
        customers = rows(listing)
        match = [c for c in customers if organisation.lower() in json.dumps(c).lower()]
        check("the buyer is now on the Customers list", bool(match), f"{listing.status_code} {len(customers)} customers {listing.text[:100]}")
        created["customers"] += [c["id"] for c in match if c.get("id")]

        # ---------------------------------------------------------- mail
        journey_mail = mails_since(start)
        simulated = [m for m in journey_mail if m.get("simulated")]

        if simulated:
            print(f"  NOTE  {len(simulated)} of {len(journey_mail)} mails were logged by a log-only server, not handed to SMTP")

        check("every mail of the journey was delivered", all(m["delivered"] for m in journey_mail), str([m["subject"] for m in journey_mail if not m["delivered"]]))
        check("and none was addressed outside mailinator", all(not m["blocked"] for m in journey_mail), str([m["blocked"] for m in journey_mail if m["blocked"]]))
        fulfilment = [m for m in journey_mail if not m["subject"].startswith(("Approval needed", "Approved", "Not approved"))]
        offenders = [(m["subject"], sorted(addressed(m) & (SALES_LINE - {raiser.lower()}))) for m in fulfilment if addressed(m) & (SALES_LINE - {raiser.lower()})]
        check("no fulfilment letter went to the sales line above the raiser", not offenders, str(offenders[:3]))

        return order

    # ----------------------------------------------------------- journeys
    for key, role in PEOPLE:
        journey(key, role, 30.0, WITH_ADVANCE[key])

    for key, role in PEOPLE:
        journey(key, role, 0.0, WITHOUT_ADVANCE[key])

    # ------------------------------------------------- set on Masters
    banner("Masters > Sales Order Approval: a change takes effect, and mail follows it")

    shown = api("get", "/approvals/rules", admin).json()["data"]
    check("the screen reads the two lists", [r["steps"] for r in shown["rules"]] == [["AVP", "CEO"], ["Founder"]], str(shown["rules"]))

    r = api("put", "/approvals/rules", admin, json={"with_advance": ["CEO"], "without_advance": ["AVP", "Founder"]})
    check("the lists are changed: the CEO alone with an advance; the AVP then the Founder with none", r.status_code == 200, f"{r.status_code} {r.text[:140]}")
    check("and read back as saved",
          [x["steps"] for x in api("get", "/approvals/rules", admin).json()["data"]["rules"]] == [["CEO"], ["AVP", "Founder"]])

    journey("am_north_1", "Area Manager", 30.0, ["CEO"], label="Area Manager after Masters change, 30% advance")
    journey("zh_north", "Zonal Head", 0.0, ["AVP", "Founder"], label="Zonal Head after Masters change, no advance")

    r = api("put", "/approvals/rules", admin, json={"with_advance": ["AVP", "CEO"], "without_advance": ["Founder"]})
    check("the lists are changed back from the screen", r.status_code == 200)
    journey("am_north_1", "Area Manager", 30.0, ["AVP", "CEO"], label="Area Manager after changing back, 30% advance")

except Exception as exc:  # noqa: BLE001 - the report below still has to print
    import traceback

    traceback.print_exc()
    failed.append(f"{section}: the run stopped - {exc!r}"[:300])
    print(f"\n  STOPPED  {exc!r}"[:300])

finally:
    banner("Clearing what the journeys created")

    try:
        put_rules_back()
        print("   the approval lists are as they were found:", rules_before is UNREAD or stored_rules() == rules_before)

        from bson import ObjectId
        from sqlalchemy import text

        from app.database.mongodb import sync_mongo_db
        from app.database.postgres import SessionLocal
        from app.services.inventory_service import InventoryService

        removed_units = InventoryService.items_col.delete_many({"serial_number": {"$regex": f"^RJ-{TAG}-"}}).deleted_count

        if created["orders"]:
            sync_mongo_db["inventory_movements"].delete_many({"order_id": {"$in": created["orders"]}})

        session = SessionLocal()

        def run(sql, **params):
            try:
                session.execute(text(sql), params)
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_keys:
            run("delete from sales_attachment where key = any(:keys)", keys=created_keys)

        if created["orders"]:
            from seed_sales_team import drop_customers_from

            drop_customers_from(created["orders"])
            run("delete from sales_proforma_invoice_activity where proforma_invoice_id = any(:ids)", ids=created["invoices"])
            run("delete from notifications where module = 'proforma_invoice' and entity_id = any(:ids)", ids=created["invoices"])
            run("delete from sales_proforma_invoice where id = any(:ids)", ids=created["invoices"])
            run("delete from notifications where module = 'sales_order' and entity_id = any(:ids)", ids=created["orders"])
            run("delete from sales_approval where document_type = 'SALES_ORDER' and document_id = any(:ids)", ids=created["orders"])
            run("delete from sales_order_activity where sales_order_id = any(:ids)", ids=created["orders"])
            run("delete from sales_order where id = any(:ids)", ids=created["orders"])

        if created["quotations"]:
            run("delete from notifications where module = 'quotation' and entity_id = any(:ids)", ids=created["quotations"])
            run("delete from sales_quotation_activity where quotation_id = any(:ids)", ids=created["quotations"])
            run("delete from sales_quotation where id = any(:ids)", ids=created["quotations"])

        if created["opportunities"]:
            run("delete from notifications where module = 'opportunity' and entity_id = any(:ids)", ids=created["opportunities"])
            run("delete from sales_opportunity_activity where opportunity_id = any(:ids)", ids=created["opportunities"])
            run("delete from sales_opportunity where id = any(:ids)", ids=created["opportunities"])

        if created["leads"]:
            run("delete from notifications where module = 'lead' and entity_id = any(:ids)", ids=created["leads"])
            run("delete from sales_lead_activity where lead_id = any(:ids)", ids=created["leads"])
            run("delete from sales_lead where id = any(:ids)", ids=created["leads"])

        session.commit()

        ids = []

        for value in created["customers"]:
            try:
                ids.append(ObjectId(str(value)))
            except Exception:  # noqa: BLE001 - not an id we made
                continue

        if ids:
            sync_mongo_db["customer_activities"].delete_many({"customer_id": {"$in": [str(i) for i in ids] + ids}})
            sync_mongo_db["customers"].delete_many({"_id": {"$in": ids}})

        left = session.execute(text("select count(*) from sales_order where id = any(:ids)"), {"ids": created["orders"] or [-1]}).scalar()
        left += session.execute(text("select count(*) from sales_lead where id = any(:ids)"), {"ids": created["leads"] or [-1]}).scalar()
        session.close()

        print(f"   removed {len(created['orders'])} orders, {len(created['leads'])} leads, {len(created['quotations'])} proposals, "
              f"{len(created['invoices'])} invoices, {removed_units} stock units, {len(ids)} customers")
        print("   left behind:", left)
        check("nothing is left behind", left == 0, str(left))
    except Exception as exc:  # noqa: BLE001
        print("   cleanup problem:", exc)
        failed.append("cleanup")

print(f"\n{len(passed)} passed, {len(failed)} failed")

for name in failed:
    print("  failed:", name)

sys.exit(1 if failed else 0)
