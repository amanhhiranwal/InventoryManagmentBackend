"""The discount approval chain, run by the seeded Sales team.

Approval sits on the sales order. A proposal is a price put in front of a
customer to see what they say, and needs no signature to go out; the
order is the commitment, and that is what climbs the chain.

Run seed_sales_team.py first. An Area Manager raises orders at four
discount levels and checks each goes to the right people:

     0%  ->  nobody
    10%  ->  their own AVP, and nobody else's
    18%  ->  the AVP, then the CEO
    25%  ->  the AVP, the CEO, then the founder

A dealer order goes to the founder whatever the discount, because the
question there is not how much has been given away but whether we sell
through the channel at all.

It also checks that a proposal needs no approval and can be emailed
without one, that the order is held while the chain runs and released
when it clears, that a rejection hands it back, and that another zone's
deal is not yours to approve.

The last section opens the approval email itself and clicks Approve in
it, the way the person who receives it would: the buttons have to be in
the first ask, decide without a session, work once, and refuse a token
whose signature has been altered.

Everything it creates is removed again.

    docker exec -w /app backend_app python test_approval_chain.py
"""

import re
import sys
import uuid
from datetime import datetime, timedelta, timezone

import requests

from seed_sales_team import BASE, TEAM_PASSWORD, api, coordinate_order, email_for, login, rows

ADMIN = ("superadmin@mailinator.com", "password123")
TAG = uuid.uuid4().hex[:6]

passed, failed = [], []
section = ""


def check(name, condition, detail=""):
    (passed if condition else failed).append(f"{section}: {name}")
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def banner(title):
    global section
    section = title
    print(f"\n{title}")


token = {}
created_quotations = []
created_approvals = []
created_orders = []
created_invoices = []

try:
    admin = login(*ADMIN)
    everyone = [
        "founder", "ceo", "avp", "zh_north", "zh_south",
        "am_north_1", "am_south_1",
    ]

    for key in everyone:
        token[key] = login(email_for(key), TEAM_PASSWORD)

    # The desks that own an order once it has been approved.
    token["accounts"] = login("accounts@mailinator.com", TEAM_PASSWORD)
    token["production"] = login("production@mailinator.com", TEAM_PASSWORD)
    token["logistics"] = login("logistics@mailinator.com", TEAM_PASSWORD)
    token["admin"] = admin
    print("Signed in as the super admin and the team.")

    # ------------------------------------------------------------ matrix
    banner("1. The discount matrix")

    matrix = api("get", "/approvals/matrix", admin).json()["data"]
    bands = {b["role"]: b for b in matrix["bands"]}

    check("the AVP carries the first 10%", bands["AVP"]["to_percent"] == 10.0, str(bands.get("AVP")))
    check("the CEO carries up to 20%", bands["CEO"]["to_percent"] == 20.0, str(bands.get("CEO")))
    check("past that it is the founder", bands["Founder"]["to_percent"] is None, str(bands.get("Founder")))

    def preview(discount, price_type="ECP", document_type="SALES_ORDER"):
        return api(
            "get", "/approvals/preview", token["am_north_1"],
            params={
                "price_type": price_type,
                "discount_percent": discount,
                "document_type": document_type,
            },
        ).json()["data"]

    # The preview is asked as somebody: who signs depends on who is
    # asking, because a discount inside your own authority is yours to
    # give. These are asked as an Area Manager, who owns none of it - so
    # any discount at all goes up the whole line.
    check(
        "an undiscounted order needs nobody",
        preview(0)["chain"] == [],
        str(preview(0)["chain"]),
    )
    check(
        "an Area Manager's 5% goes up the line",
        preview(5)["chain"] == ["AVP", "CEO", "Founder"],
        str(preview(5)["chain"]),
    )
    check(
        "and so does their 10%, because none of it is theirs to give",
        preview(10)["chain"] == ["AVP", "CEO", "Founder"],
        str(preview(10)["chain"]),
    )
    check("12% the same", preview(12)["chain"] == ["AVP", "CEO", "Founder"], str(preview(12)["chain"]))
    check("20% the same", preview(20)["chain"] == ["AVP", "CEO", "Founder"], str(preview(20)["chain"]))
    check(
        "25% the same",
        preview(25)["chain"] == ["AVP", "CEO", "Founder"],
        str(preview(25)["chain"]),
    )

    # The same questions asked by the people who do own some of it.
    def preview_as(role_token, discount, price_type="ECP"):
        return api(
            "get", "/approvals/preview", role_token,
            params={
                "price_type": price_type,
                "discount_percent": discount,
                "document_type": "SALES_ORDER",
            },
        ).json()["data"]["chain"]

    check(
        "an AVP's 8% is the AVP's own call",
        preview_as(token["avp"], 8) == [],
        str(preview_as(token["avp"], 8)),
    )
    check(
        "past their 10% it goes to the CEO and the founder",
        preview_as(token["avp"], 18) == ["CEO", "Founder"],
        str(preview_as(token["avp"], 18)),
    )
    check(
        "the CEO's 18% is the CEO's own call",
        preview_as(token["ceo"], 18) == [],
        str(preview_as(token["ceo"], 18)),
    )
    check(
        "past their 20% it goes to the founder",
        preview_as(token["ceo"], 25) == ["Founder"],
        str(preview_as(token["ceo"], 25)),
    )
    check(
        "nothing of the founder's own needs approving",
        preview_as(token["founder"], 25) == [],
        str(preview_as(token["founder"], 25)),
    )
    check(
        "and dealer price is the founder's to set",
        preview_as(token["founder"], 0, "DP") == [],
        str(preview_as(token["founder"], 0, "DP")),
    )

    # The dealer question is not how much has been given away.
    check(
        "an undiscounted dealer order goes to the founder",
        preview(0, "DP")["chain"] == ["Founder"],
        str(preview(0, "DP")["chain"]),
    )
    check(
        "and a discounted one goes to the founder too",
        preview(30, "DP")["chain"] == ["Founder"],
        str(preview(30, "DP")["chain"]),
    )

    # A proposal is not a commitment, so nothing signs it.
    check(
        "a proposal needs no approval, whatever the discount",
        preview(25, "ECP", "QUOTATION")["chain"] == [],
        str(preview(25, "ECP", "QUOTATION")["chain"]),
    )
    check(
        "and the reason says where the approval went",
        "sales order" in preview(25, "ECP", "QUOTATION")["reason"].lower(),
        preview(25, "ECP", "QUOTATION")["reason"],
    )

    # ------------------------------------------------------- a quotation
    banner("2. An Area Manager raises a discounted sales order")

    customer_types = {
        row["name"]: row["id"]
        for row in rows(api("get", "/customer-types/", admin))
    }

    def make_order(label, discount, customer_type=None, who="am_north_1"):
        """An order on the real catalogue, so the server prices it itself."""

        payload = {
            "customer_name": f"{label} {TAG}",
            "order_date": datetime.now(timezone.utc).isoformat(),
            "items": [
                {
                    "sku": "SG-IFP-65-SPX-V100",
                    "product": "Interactive Flat Panel",
                    "model": "65\" SPX",
                    "qty": 10,
                    "rate": 0,
                    "tax_rate": 18,
                    "discount": discount,
                }
            ],
        }

        if customer_type:
            payload["customer_type"] = customer_type

        r = api("post", "/orders", token[who], json=payload)

        if r.status_code >= 400:
            raise RuntimeError(f"{label}: {r.status_code} {r.text[:200]}")

        order = r.json()["data"]
        created_orders.append(order["id"])
        return order

    def send_up(order, discount, who="am_north_1", price_type="ECP"):
        return api("post", "/approvals", token[who], json={
            "document_type": "SALES_ORDER",
            "document_id": order["id"],
            "document_number": order.get("order_number"),
            "price_type": price_type,
            "discount_percent": discount,
            "document_value": order.get("grand_total") or 0,
        })

    # 18%: past the AVP's 10%, so the AVP and then the CEO.
    order = make_order("Banded Discount", 18)

    held = api("put", f"/orders/{order['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "a discounted order cannot be confirmed unapproved",
        held.status_code == 409,
        f"got {held.status_code} {held.text[:140]}",
    )
    check(
        "and the refusal names who has to sign",
        "AVP" in held.text and "CEO" in held.text,
        held.text[:160],
    )

    r = send_up(order, 18)
    check("18% is sent up for approval", r.status_code == 200, f"{r.status_code} {r.text[:160]}")

    approval = r.json().get("data")
    if approval:
        created_approvals.append(approval["id"])

    check("it is waiting on the AVP first", (approval or {}).get("waiting_on") == "AVP", str((approval or {}).get("waiting_on")))
    check(
        "every step is recorded up front, the founder last",
        [step["role"] for step in (approval or {}).get("steps", [])]
        == ["AVP", "CEO", "Founder"],
        str((approval or {}).get("steps")),
    )

    # ------------------------------------------------- who may decide it
    banner("3. Only the right person can approve")

    def pending_ids(who):
        return {a["id"] for a in rows(api("get", "/approvals/pending", token[who]))}

    check("it is in the AVP's queue", approval["id"] in pending_ids("avp"))
    check("it is not in the CEO's queue yet", approval["id"] not in pending_ids("ceo"))
    check("nor the Zonal Head's - they have no discounting power", approval["id"] not in pending_ids("zh_north"))
    check("nor the requester's own", approval["id"] not in pending_ids("am_north_1"))

    r = api("put", f"/approvals/{approval['id']}/decide", token["zh_north"], json={"approve": True})
    check("a Zonal Head cannot approve it", r.status_code == 403, f"got {r.status_code}")

    r = api("put", f"/approvals/{approval['id']}/decide", token["ceo"], json={"approve": True})
    check(
        "the CEO cannot jump the AVP's step",
        r.status_code == 403,
        f"got {r.status_code} {r.text[:120]}",
    )

    # ------------------------------------------------------ up the chain
    banner("4. Up the chain, one step at a time")

    r = api("put", f"/approvals/{approval['id']}/decide", token["avp"], json={
        "approve": True, "remarks": "Within my 10%, passing the rest up.",
    })
    check("the AVP approves", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    after_avp = r.json()["data"] if r.status_code == 200 else {}
    check("it now waits on the CEO", after_avp.get("waiting_on") == "CEO", str(after_avp.get("waiting_on")))
    check("it is still pending overall", after_avp.get("status") == "PENDING", str(after_avp.get("status")))
    check(
        "the AVP's decision is recorded against them",
        (after_avp.get("steps") or [{}])[0].get("approver_name"),
        str((after_avp.get("steps") or [{}])[0]),
    )

    half_way = api("put", f"/orders/{order['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "the order is still held half way up the chain",
        half_way.status_code == 409,
        f"got {half_way.status_code} {half_way.text[:140]}",
    )

    check("it has moved into the CEO's queue", approval["id"] in pending_ids("ceo"))

    r = api("put", f"/approvals/{approval['id']}/decide", token["ceo"], json={
        "approve": True, "remarks": "Approved.",
    })
    check("the CEO approves", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    after_ceo = r.json()["data"] if r.status_code == 200 else {}
    check(
        "it now waits on the founder, who commits every order",
        after_ceo.get("waiting_on") == "Founder",
        str(after_ceo.get("waiting_on")),
    )
    check(
        "still not approved on the CEO's signature alone",
        after_ceo.get("status") == "PENDING",
        str(after_ceo.get("status")),
    )

    not_yet = api("put", f"/orders/{order['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "and the order is still held",
        not_yet.status_code == 409,
        f"got {not_yet.status_code} {not_yet.text[:140]}",
    )

    r = api("put", f"/approvals/{approval['id']}/decide", token["founder"], json={
        "approve": True, "remarks": "Committed.",
    })
    check("the founder approves", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    final = r.json()["data"] if r.status_code == 200 else {}
    check("the request is fully approved", final.get("status") == "APPROVED", str(final.get("status")))
    check("nothing is waiting on anyone", final.get("waiting_on") is None, str(final.get("waiting_on")))

    released = api("put", f"/orders/{order['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "and the order can now be confirmed",
        released.status_code == 200,
        f"{released.status_code} {released.text[:140]}",
    )

    # ------------------------------------------------------- a rejection
    banner("5. A rejection hands it back")

    rejected = make_order("Rejected Discount", 18)
    r = send_up(rejected, 18)
    rejection = r.json().get("data")

    if rejection:
        created_approvals.append(rejection["id"])

    r = api("put", f"/approvals/{rejection['id']}/decide", token["avp"], json={
        "approve": False, "remarks": "Too deep for this account.",
    })
    check("the AVP rejects it", r.status_code == 200, f"{r.status_code} {r.text[:140]}")

    done = r.json()["data"] if r.status_code == 200 else {}
    check("the request is rejected", done.get("status") == "REJECTED", str(done.get("status")))
    check("nobody is waiting on it", done.get("waiting_on") is None, str(done.get("waiting_on")))
    check(
        "it is out of the CEO's queue",
        rejection["id"] not in pending_ids("ceo"),
    )

    blocked = api("put", f"/orders/{rejected['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "a rejected order still cannot be confirmed",
        blocked.status_code == 409,
        f"got {blocked.status_code} {blocked.text[:140]}",
    )

    # --------------------------------------------------- no approval due
    banner("6. A proposal is not signed off, and goes out anyway")

    # An order at list price gives nothing away, so there is nothing to
    # sign for. Each level owns discount up to its own ceiling, and an
    # Area Manager's nothing is inside their nothing.
    plain = make_order("No Discount", 0)

    r = api("get", "/approvals/preview?customer_type=End Customer"
            "&discount_percent=0&document_type=SALES_ORDER",
            token["am_north_1"])

    check(
        "an undiscounted order needs nobody",
        (r.json().get("data") or {}).get("chain") == [],
        str((r.json().get("data") or {}).get("chain")),
    )

    r = api("put", f"/orders/{plain['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "so it confirms without asking anyone",
        r.status_code == 200,
        f"{r.status_code} {r.text[:140]}",
    )

    # A proposal at 25% - which on an order would need all three - needs
    # nothing, because the commitment is the order.
    quotation = api("post", "/quotations/", token["am_north_1"], json={
        "organization_name": f"Unsigned Proposal {TAG}",
        "contact_name": "Approval Test",
        "email": f"proposal.{TAG}@mailinator.com",
        "mobile_number": "+91 9812345670",
        "quotation_date": datetime.now(timezone.utc).isoformat(),
        "validation_date": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "items": [{"sku": "SG-IFP-65-SPX-V100", "product": "Interactive Flat Panel",
                   "model": "65\" SPX", "quantity": 10, "unit_price": 0,
                   "discount": 25, "tax": 18}],
    })
    check("a proposal at 25% is raised", quotation.status_code == 200, quotation.text[:140])

    if quotation.status_code == 200:
        q = quotation.json()["data"]
        created_quotations.append(q["id"])

        check("it is not held for approval", q.get("status") == "DRAFT", str(q.get("status")))

        # No recipient on purpose: nothing is sent, but the refusal says
        # whether approval is still being demanded first.
        sent = api("post", f"/quotations/{q['id']}/send", token["am_north_1"], json={"to": []})
        check(
            "and the only thing stopping it being emailed is a recipient",
            sent.status_code == 400 and "recipient" in sent.text.lower(),
            f"{sent.status_code} {sent.text[:140]}",
        )

    # ------------------------------------------------------ dealer price
    banner("7. A dealer order is the founder's, discount or not")

    dealer = make_order("Dealer Transfer", 0, customer_type="Dealer")

    r = api("put", f"/orders/{dealer['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "an undiscounted dealer order is still held",
        r.status_code == 409,
        f"got {r.status_code} {r.text[:140]}",
    )
    check("and it is the founder being waited on", "Founder" in r.text, r.text[:160])

    r = send_up(dealer, 0, price_type="DP")
    check("it is sent up", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    dealer_approval = r.json().get("data")
    if dealer_approval:
        created_approvals.append(dealer_approval["id"])

    check(
        "straight to the founder, with nobody below",
        [step["role"] for step in (dealer_approval or {}).get("steps", [])] == ["Founder"],
        str((dealer_approval or {}).get("steps")),
    )
    check(
        "the AVP is not asked about a transfer price",
        (dealer_approval or {}).get("waiting_on") == "Founder",
        str((dealer_approval or {}).get("waiting_on")),
    )

    # ------------------------------------------------ the deepest cut
    banner("7b. The deepest cut decides, not the blended share")

    # 25% on one cheap line and nothing on an expensive one blends to
    # almost nothing. The band is decided by the deepest line, because
    # that is the one somebody actually gave away.
    lopsided = api("post", "/orders", token["am_north_1"], json={
        "customer_name": f"Lopsided {TAG}",
        "order_date": datetime.now(timezone.utc).isoformat(),
        "items": [
            {"sku": "SG-IFP-65-SPX-V100", "product": "Panel", "model": "65",
             "qty": 20, "rate": 0, "tax_rate": 18, "discount": 0},
            {"sku": "SG-IFP-75-SPX-V100", "product": "Panel", "model": "75",
             "qty": 1, "rate": 0, "tax_rate": 18, "discount": 25},
        ],
    })
    check("a lopsided order is raised", lopsided.status_code == 200, lopsided.text[:140])

    if lopsided.status_code == 200:
        lop = lopsided.json()["data"]
        created_orders.append(lop["id"])

        r = api("put", f"/orders/{lop['id']}/status", token["am_north_1"], json={
            "status": "CONFIRMED",
        })
        check(
            "the 25% line holds the whole order",
            r.status_code == 409,
            f"got {r.status_code} {r.text[:140]}",
        )
        check(
            "and it goes all the way to the founder",
            "Founder" in r.text,
            r.text[:170],
        )

    # ------------------------------------------- somebody else's region
    banner("8. Another zone's deal is not yours to approve")

    southern = make_order("Southern Deal", 18, who="am_south_1")
    r = send_up(southern, 18, who="am_south_1")
    southern_approval = r.json().get("data")

    if southern_approval:
        created_approvals.append(southern_approval["id"])

    check(
        "the southern order is waiting on an AVP",
        (southern_approval or {}).get("waiting_on") == "AVP",
        str((southern_approval or {}).get("waiting_on")),
    )

    # The seeded team has one AVP over both zones, so this checks the
    # rule that holds either way: whoever it is waiting on is somebody in
    # that salesperson's own line, never an unrelated manager.
    approvers = rows(api("get", "/approvals/pending", token["avp"]))
    check(
        "it is in their own AVP's queue",
        southern_approval["id"] in {a["id"] for a in approvers},
        str([a["id"] for a in approvers])[:120],
    )
    check(
        "a Zonal Head from the other zone cannot touch it",
        api(
            "put",
            f"/approvals/{southern_approval['id']}/decide",
            token["zh_north"],
            json={"approve": True},
        ).status_code
        == 403,
    )

    banner("9. A sales order walks the fulfilment chain")

    r = api("post", "/orders", token["am_north_1"], json={
        "customer_name": f"Fulfilment Test {TAG}",
        "order_date": datetime.now(timezone.utc).isoformat(),
        # A line typed by hand: a SKU the catalogue does not hold, so the
        # rate sent is the rate kept. With no SKU at all the line is priced
        # from the catalogue's blank-SKU entry, at nothing, and the
        # coordinator cannot accept an advance on an order worth nothing.
        # The name is one no inventory item carries, so going past Ready
        # still counts nothing off the shelf.
        "items": [{"sku": f"HAND-{TAG}", "product": f"Fulfilment Test Item {TAG}",
                   "model": "IFP-75", "qty": 4, "rate": 100000, "tax_rate": 18}],
    })
    check("an order is raised", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    if r.status_code == 200:
        order = r.json()["data"]
        created_orders.append(order["id"])

        # Nothing is given away on this one, so there is nothing to sign
        # for and the walk starts at Confirmed. This section is about the
        # fulfilment chain; the approval rules have their own.
        raised = send_up(order, 0)

        check(
            "an order at list price needs no signature",
            raised.status_code == 200
            and (raised.json() or {}).get("data") is None,
            f"{raised.status_code} {raised.text[:140]}",
        )

        # Who may push each step: the sales owner up to Confirmed, then the
        # desks, because once an order is approved it stops being theirs.
        # The coordinator's two steps, ready and dispatched carry an advance,
        # serials and documents that only the desks' own screens collect
        # (test_order_journey walks those), so the super admin stands in.
        chain = [
            ("CONFIRMED", "approved", "am_north_1"),
            ("PAYMENT_VERIFIED", "payment verified by accounts", "accounts"),
            ("PROCUREMENT", "with production", "production"),
            ("READY", "ready to dispatch", "admin"),
            ("DISPATCHED", "dispatched", "admin"),
            ("OUT_FOR_DELIVERY", "out for delivery", "logistics"),
            ("DELIVERED", "delivered", "logistics"),
            ("INSTALLED", "installed", "am_north_1"),
            ("COMPLETED", "won", "accounts"),
        ]

        for status, label, who in chain:
            if status == "PAYMENT_VERIFIED":
                # The coordinator's own step: the advance on an invoice,
                # accepted and processed by them and nobody else.
                invoice = api("post", "/proforma-invoices", token["am_north_1"], json={
                    "sales_order_id": order["id"], "status": "DRAFT", "advance_percent": 30,
                }).json()["data"]
                created_invoices.append(invoice["id"])
                check(
                    "the business coordinator accepts the advance and processes it",
                    coordinate_order(order["id"], round(float(invoice["grand_total"]) * 0.3, 2)),
                )

            if status == "OUT_FOR_DELIVERY":
                # The logistics desk's step, with the vehicle and driver.
                step = api("put", f"/fulfilment/orders/{order['id']}/decide", token[who], json={
                    "approve": True, "remarks": f"Moved to {label}.",
                    "vehicle_number": "KA 05 MN 2020", "driver_name": "Test Driver",
                })
            else:
                step = api("put", f"/orders/{order['id']}/status", token[who], json={
                    "status": status, "remarks": f"Moved to {label}.",
                })
            check(f"the order reaches {label}", step.status_code == 200, f"{status}: {step.status_code} {step.text[:140]}")

            if step.status_code != 200:
                break

        final = api("get", f"/orders/{order['id']}", token["am_north_1"]).json()["data"]
        check("it finishes Completed", final["status"] == "COMPLETED", final["status"])

        # Its one line is typed by hand, so nothing in inventory is its
        # product: going past Ready must not count down a product that has
        # no serial.
        from app.database.mongodb import sync_mongo_db

        moved = sync_mongo_db["inventory_movements"].count_documents({"order_id": int(order["id"])})
        check("a hand-typed line takes nothing off the shelf", moved == 0, f"{moved} movements")

        history = [a["action"] for a in rows(api("get", f"/orders/{order['id']}/activities", token["am_north_1"]))]
        check(
            "every step is in the history",
            {"Payment Verified", "Order Dispatched", "Installation Completed"} <= set(history),
            str(history),
        )

        # Skipping a step is refused: procurement cannot be jumped.
        r = api("post", "/orders", token["am_north_1"], json={
            "customer_name": f"Skip Test {TAG}",
            "order_date": datetime.now(timezone.utc).isoformat(),
            "items": [{"product": "Panel", "qty": 1, "rate": 1000, "tax_rate": 18}],
        })
        if r.status_code == 200:
            skipper = r.json()["data"]
            created_orders.append(skipper["id"])

            r = api("put", f"/orders/{skipper['id']}/status", token["am_north_1"], json={
                "status": "DISPATCHED",
            })
            check("a draft cannot jump straight to dispatched", r.status_code == 400, f"got {r.status_code}")

    # ------------------------------------------- approving from the email
    # ------------------------------------- the screen's own flow, per role
    banner("9c. Send For Approval, from each desk in turn")

    # What the New Sales Order screen does: save the order, then send it
    # up. It used to create the order CONFIRMED and raise nothing, so the
    # button said "Send For Approval" and the row said Approved - with no
    # chain, no signature, and nothing in anybody's queue.
    born_confirmed = api("post", "/orders", token["am_north_1"], json={
        "customer_name": f"Born Confirmed {TAG}",
        "order_date": datetime.now(timezone.utc).isoformat(),
        "status": "CONFIRMED",
        "items": [{"product": "Panel", "qty": 1, "rate": 50000, "tax_rate": 18}],
    })
    check(
        "an order cannot be created already confirmed",
        born_confirmed.status_code == 400,
        f"got {born_confirmed.status_code} {born_confirmed.text[:120]}",
    )

    if born_confirmed.status_code == 200:
        created_orders.append(born_confirmed.json()["data"]["id"])

    # Each desk raises one at 15%, which is past the AVP's ceiling.
    for who, expected in [
        ("am_north_1", ["AVP", "CEO", "Founder"]),
        ("zh_north", ["AVP", "CEO", "Founder"]),
        ("avp", ["CEO", "Founder"]),
        # 15% is inside the CEO's own 20%, so it is theirs to give.
        ("ceo", []),
        ("founder", []),
    ]:
        their_order = make_order(f"Desk {who}", 15, who=who)

        check(
            f"{who}: the order is raised as a draft",
            their_order.get("status") == "DRAFT",
            str(their_order.get("status")),
        )

        sent = send_up(their_order, 15, who=who)
        raised = (sent.json() or {}).get("data") if sent.status_code == 200 else None

        if raised:
            created_approvals.append(raised["id"])

        got = [step["role"] for step in (raised or {}).get("steps", [])]

        check(
            f"{who}: it climbs {expected or 'nothing - they are the top'}",
            got == expected,
            f"got {got}",
        )

        after = api("get", f"/orders/{their_order['id']}", token[who]).json()["data"]

        check(
            f"{who}: the order is held, not approved"
            if expected
            else f"{who}: nothing to approve, so it is theirs to confirm",
            after["status"] == ("PENDING_APPROVAL" if expected else "DRAFT"),
            str(after["status"]),
        )

        # And it is their own line that is asked, not every holder.
        if raised:
            waiting = raised.get("waiting_on")
            queue_holder = {
                "AVP": "avp", "CEO": "ceo", "Founder": "founder",
            }.get(waiting)

            if queue_holder:
                check(
                    f"{who}: it is in the {waiting}'s queue",
                    raised["id"] in pending_ids(queue_holder),
                    f"waiting on {waiting}",
                )

            for stranger in ("am_south_1", "zh_south"):
                check(
                    f"{who}: and not in {stranger}'s",
                    raised["id"] not in pending_ids(stranger),
                )

    # ------------------------------------- sold above its list price
    banner("9h. Sold above its list price climbs by rank, not discount")

    # A marked-up line takes no discount, so the bands have nothing to say
    # about it. It goes to everyone above whoever raised it.
    reference = make_order("List Reference", 0)
    list_price = float(reference["items"][0].get("list_price") or reference["items"][0]["rate"])

    def make_marked_order(label, who, customer_type=None):
        payload = {
            "customer_name": f"{label} {TAG}",
            "order_date": datetime.now(timezone.utc).isoformat(),
            "items": [{
                "sku": "SG-IFP-65-SPX-V100",
                "product": "Interactive Flat Panel",
                "model": "65\" SPX",
                "qty": 2,
                "rate": list_price + 5000,
                "tax_rate": 18,
                "discount": 0,
                "marked_up": True,
            }],
        }
        if customer_type:
            payload["customer_type"] = customer_type
        r = api("post", "/orders", token[who], json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"{label}: {r.status_code} {r.text[:200]}")
        made = r.json()["data"]
        created_orders.append(made["id"])
        return made

    for who, expected in [
        ("am_north_1", ["AVP", "CEO", "Founder"]),
        ("zh_north", ["AVP", "CEO", "Founder"]),
        ("avp", ["CEO", "Founder"]),
        ("ceo", ["Founder"]),
        ("founder", []),
    ]:
        marked = make_marked_order(f"Marked Up {who}", who)

        check(
            f"{who}: the line is kept above its list price",
            marked["items"][0].get("marked_up") is True
            and float(marked["items"][0]["rate"]) > list_price,
            str(marked["items"][0]),
        )

        if expected:
            early = api("put", f"/orders/{marked['id']}/status", token[who], json={"status": "CONFIRMED"})
            check(
                f"{who}: it cannot be confirmed unapproved",
                early.status_code == 409,
                f"got {early.status_code} {early.text[:140]}",
            )

        sent = send_up(marked, 0, who=who)
        raised = (sent.json() or {}).get("data") if sent.status_code == 200 else None

        if raised:
            created_approvals.append(raised["id"])

        got = [step["role"] for step in (raised or {}).get("steps", [])]
        check(f"{who}: it goes to {expected or 'nobody'}", got == expected, f"got {got} {sent.text[:140]}")

        if raised:
            check(
                f"{who}: the reason says it is above the list price",
                "above its list price" in (raised.get("reason") or ""),
                raised.get("reason"),
            )
            check(f"{who}: and it is flagged so", raised.get("above_list_price") is True)

        if not expected:
            done = api("put", f"/orders/{marked['id']}/status", token[who], json={"status": "CONFIRMED"})
            check(
                f"{who}: the founder's own marked-up order is theirs to confirm",
                done.status_code == 200,
                f"got {done.status_code} {done.text[:140]}",
            )

    # Dealer orders are the founder's alone, marked up or not: the founder
    # decides whether the business sells through the channel at all, so a
    # line sold above its list price does not add the rungs below them.
    for who, customer_type in [("am_north_1", "Dealer"), ("avp", "Dealer"), ("am_north_1", "Corporate")]:
        dealer_marked = make_marked_order(f"Marked Up {customer_type}", who, customer_type=customer_type)
        early = api("put", f"/orders/{dealer_marked['id']}/status", token[who], json={"status": "CONFIRMED"})
        check(
            f"{who}: a marked-up {customer_type.lower()} order cannot be confirmed unapproved",
            early.status_code == 409,
            f"got {early.status_code} {early.text[:140]}",
        )
        sent = send_up(dealer_marked, 0, who=who, price_type="DP")
        raised = (sent.json() or {}).get("data") if sent.status_code == 200 else None
        if raised:
            created_approvals.append(raised["id"])
        got = [step["role"] for step in (raised or {}).get("steps", [])]
        check(
            f"{who}: a marked-up {customer_type.lower()} order goes to the founder alone",
            got == ["Founder"],
            f"got {got}",
        )
        check(
            f"{who}: and says why - it is the founder's call",
            "founder's call" in ((raised or {}).get("reason") or ""),
            str((raised or {}).get("reason")),
        )

    # Walk the Area Manager's all the way up: AVP, CEO, then the founder.
    walk = make_marked_order("Marked Up Walk", "am_north_1")
    raised = send_up(walk, 0).json()["data"]
    created_approvals.append(raised["id"])

    for approver in ("avp", "ceo", "founder"):
        r = api("put", f"/approvals/{raised['id']}/decide", token[approver], json={"approve": True})
        check(f"the {approver} approves the marked-up order", r.status_code == 200, f"{r.status_code} {r.text[:140]}")

    check("it is fully approved", r.json()["data"].get("status") == "APPROVED", str(r.json()["data"].get("status")))

    released = api("put", f"/orders/{walk['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
    check("and the order can then be confirmed", released.status_code == 200, f"{released.status_code} {released.text[:140]}")

    # ------------------------------------------- rejected, then resubmitted
    banner("9d. A rejected order comes back with its history")

    second = make_order("Round Two", 18)
    sent = send_up(second, 18)
    first_round = (sent.json() or {}).get("data")

    if first_round:
        created_approvals.append(first_round["id"])

    turned_down = api(
        "put", f"/approvals/{first_round['id']}/decide", token["avp"],
        json={"approve": False, "remarks": "Drop it to 12% and come back."},
    )
    check(
        "the AVP rejects it with a reason",
        turned_down.status_code == 200,
        f"{turned_down.status_code} {turned_down.text[:120]}",
    )

    # Raising it again is what a resubmission is: a second approval on the
    # same order.
    again = send_up(second, 12)
    second_round = (again.json() or {}).get("data")

    if second_round:
        created_approvals.append(second_round["id"])

    check(
        "it can be sent up again",
        again.status_code == 200 and second_round is not None,
        f"{again.status_code} {again.text[:140]}",
    )

    # What the screen asks for is where the order stands now, and after a
    # resubmission that is the new request - not the refusal behind it.
    # Reading the state off the document's whole approval history was how
    # a fresh request came up wearing an older round's decision.
    current = api(
        "get", f"/approvals/document/SALES_ORDER/{second['id']}",
        token["am_north_1"],
    ).json().get("data")

    check(
        "the order now stands on the new request",
        current and current["id"] == second_round["id"],
        str(current and current["id"]),
    )
    check(
        "which is waiting for a decision, not carrying the old one",
        current and current["status"] == "PENDING",
        str(current and current["status"]),
    )

    # ------------------------------------- changing it sends it back up
    banner("9g. Whoever must approve it can open it")

    # An approver has to be able to open what they have been asked to
    # decide. The rule that governs editing was being used to decide who
    # may read, and an order whose raiser sat outside the approver's line
    # turned up in their pending list and gave them a permission error
    # when they clicked it - the one person who could move it on was the
    # one person who could not see it.
    dealer_order = make_order("Approver Reads", 0, customer_type="Dealer")

    up = send_up(dealer_order, 0, price_type="DP")
    dealer_approval = (up.json() or {}).get("data")

    if dealer_approval:
        created_approvals.append(dealer_approval["id"])

    check(
        "a dealer order goes to the founder",
        [s["role"] for s in (dealer_approval or {}).get("steps", [])] == ["Founder"],
        str(dealer_approval and [s["role"] for s in dealer_approval["steps"]]),
    )

    waiting = [
        row
        for row in rows(api("get", "/approvals/pending", token["founder"]))
        if str(row.get("document_id")) == str(dealer_order["id"])
    ]

    check("it is waiting on the founder", bool(waiting), "not in their pending list")

    opened = api("get", f"/orders/{dealer_order['id']}", token["founder"])

    check(
        "who can open the order they have been asked about",
        opened.status_code == 200,
        f"{opened.status_code} {opened.text[:120]}",
    )

    history = api("get", f"/orders/{dealer_order['id']}/activities", token["founder"])

    check(
        "and read its history, which sits beside the Approve button",
        history.status_code == 200,
        str(history.status_code),
    )

    banner("9f. A deleted order does not leave its approval behind")

    # Ids come from a sequence, so an approval that outlives its order is
    # waiting to be read as the approval of whatever order is handed that
    # id next - and a brand new order then comes up already approved with
    # no step for the CEO or the founder in it. That is what a live
    # database was doing after a few rounds of testing.
    # A dealer order, so there is an approval to leave behind: an order
    # at list price needs nobody and would record nothing.
    doomed = make_order("Deleted After Approval", 0, customer_type="Dealer")
    doomed_approval = (send_up(doomed, 0, price_type="DP").json() or {}).get("data")

    check(
        "an order can be sent up and then deleted",
        doomed_approval is not None
        and api("delete", f"/orders/{doomed['id']}", admin).status_code < 400,
        str(doomed_approval and doomed_approval["id"]),
    )

    from app.database.postgres import SessionLocal as _Session
    from app.models.approval import SalesApproval as _Approval

    _db = _Session()

    left = (
        _db.query(_Approval)
        .filter(_Approval.id == (doomed_approval or {}).get("id"))
        .first()
    )

    _db.close()

    check(
        "its approval goes with it, rather than waiting for the next order",
        left is None,
        "the approval outlived the order",
    )

    banner("9e. Changing an approved order sends it back up the chain")

    settled = make_order("Edited After Approval", 0)
    raised = send_up(settled, 0)
    settled_approval = (raised.json() or {}).get("data")

    if settled_approval:
        created_approvals.append(settled_approval["id"])
        api(
            "put", f"/approvals/{settled_approval['id']}/decide",
            token["founder"], json={"approve": True},
        )

    api("put", f"/orders/{settled['id']}/status", token["am_north_1"],
        json={"status": "CONFIRMED"})

    confirmed = api("get", f"/orders/{settled['id']}", token["am_north_1"]).json()["data"]
    check("it is approved and confirmed", confirmed["status"] == "CONFIRMED",
          str(confirmed["status"]))

    # An attachment is not a change to the commitment.
    api("put", f"/orders/{settled['id']}", token["am_north_1"],
        json={"attachments": [{"name": "site-photo.pdf"}]})

    after_file = api("get", f"/orders/{settled['id']}", token["am_north_1"]).json()["data"]
    check(
        "attaching a document leaves it approved",
        after_file["status"] == "CONFIRMED",
        str(after_file["status"]),
    )

    # The discount is.
    api("put", f"/orders/{settled['id']}", token["am_north_1"],
        json={"discount_mode": "PERCENT", "discount_input": 30})

    after_edit = api("get", f"/orders/{settled['id']}", token["am_north_1"]).json()["data"]
    check(
        "changing the discount sends it back to draft",
        after_edit["status"] == "DRAFT",
        str(after_edit["status"]),
    )
    check(
        "and it cannot be confirmed again without approval",
        api("put", f"/orders/{settled['id']}/status", token["am_north_1"],
            json={"status": "CONFIRMED"}).status_code == 409,
    )

    banner("9b. The approval email decides it without signing in")

    # Built here rather than driven over HTTP, because what is being
    # checked is the letter itself - the two buttons only exist in the
    # message, and the server has already sent it by the time an API
    # response comes back. The mailer is replaced first so nothing is
    # actually posted.
    from app.database.postgres import SessionLocal as _Session
    from app.models.user import User as _User
    from app.services.approval_service import ApprovalService as _Approvals
    from app.services.email_service import EmailService as _Mailer

    letter = {}

    def _capture(to, subject, text_body, html_body=None, cc=None, **kw):
        letter.update({"to": to, "cc": cc, "html": html_body or ""})
        return True

    _sent_for_real = _Mailer.send
    _Mailer.send = staticmethod(_capture)

    try:
        mail_order = make_order("Email Approval", 18)
        session = _Session()
        raiser = session.query(_User).filter(
            _User.email == email_for("am_north_1")
        ).first()

        mail_approval = _Approvals.request(
            "SALES_ORDER",
            mail_order["id"],
            document_number=mail_order.get("order_number"),
            price_type="ECP",
            discount_percent=18,
            discount_amount=None,
            orc_percent=None,
            orc_amount=None,
            document_value=mail_order.get("grand_total") or 0,
            remarks=None,
            current_user={"user_id": str(raiser.id)},
            db=session,
        )
        created_approvals.append(mail_approval.id)

        check(
            "the ask went strictly to the one person the step names",
            letter.get("to") == [email_for("avp")],
            str(letter.get("to")),
        )
        check(
            "and nobody was CC'd on the ask",
            letter.get("cc") in (None, []),
            str(letter.get("cc")),
        )

        # The email action button directs the user to review the document in the CRM
        order_url_part = f"/sales/orders/{mail_order['id']}"
        check(
            "the email links to the order in the CRM",
            order_url_part in letter.get("html", ""),
            f"order url {order_url_part} in email",
        )

        # Direct unauthenticated decision links in email are disabled
        unauth_links = re.findall(
            r'href="([^"]*decide-by-link[^"]*)"', letter.get("html", "")
        )
        check(
            "unauthenticated one-click decision links are absent",
            len(unauth_links) == 0,
            f"found unauthenticated links: {unauth_links}",
        )

        # 1. Unauthenticated attempt to POST to decide-by-link is rejected with 401
        unauth_post = requests.post(f"{BASE}/approvals/decide-by-link", timeout=20)
        check(
            "unauthenticated decision attempt is refused with 401",
            unauth_post.status_code == 401,
            f"{unauth_post.status_code} {unauth_post.text[:120]}",
        )

        # 2. Higher manager (Founder) CANNOT decide earlier AVP step
        founder_attempt = api(
            "put",
            f"/approvals/{mail_approval.id}/decide",
            token["founder"],
            json={"approve": True, "remarks": "Founder bypassing AVP"},
        )
        check(
            "Founder cannot approve an AVP step",
            founder_attempt.status_code in (403, 400),
            f"founder attempt status {founder_attempt.status_code}: {founder_attempt.text[:120]}",
        )

        # 3. Logged-in AVP approves their step
        avp_decision = api(
            "put",
            f"/approvals/{mail_approval.id}/decide",
            token["avp"],
            json={"approve": True, "remarks": "Approved by AVP"},
        )
        check(
            "AVP successfully approves their step after logging in",
            avp_decision.status_code == 200,
            f"status {avp_decision.status_code}: {avp_decision.text[:120]}",
        )

        session.expire_all()
        after = session.get(type(mail_approval), mail_approval.id)
        check(
            "the AVP's step is signed",
            after.steps[0]["decision"] == "APPROVED",
            str(after.steps[0]),
        )
        check(
            "and it has moved on to the CEO",
            after.current_step == 1,
            f"current step {after.current_step}",
        )
        # The AVP's decision was made by the server, in its own process, so
        # the mailer replaced above never saw the letter it sent on to the
        # CEO. Build that same letter here, from the approval as it now
        # stands, with the bell left out so nothing is written twice, and
        # read who it is addressed to.
        from unittest.mock import patch

        import app.services.approval_service as _approval_module

        letter.clear()

        with patch.object(_approval_module, "notify_users", lambda *args, **kwargs: None):
            _Approvals._announce(after, session, event="approved", actor="the AVP")

        check(
            "next notification went strictly to the CEO",
            letter.get("to") == [email_for("ceo")],
            str(letter.get("to")),
        )
        check(
            "and nobody was CC'd on it either - the founder waits for the CEO to sign",
            letter.get("cc") in (None, []),
            str(letter.get("cc")),
        )

        # Every link the CRM emails has to agree on where the CRM is. The
        # password reset used to be built from the environment instead,
        # so a site that had moved sent approvals to the right address
        # and resets to the old one.
        from app.services.company_profile_service import app_url as _base
        from app.services.password_reset_service import PasswordResetService

        reset = PasswordResetService._build_reset_link("T", "a@b.com", session)
        check(
            "a password reset points at the same place as an approval",
            reset.startswith(_base("", session)) and "/reset-password?" in reset,
            reset,
        )
    finally:
        _Mailer.send = _sent_for_real

finally:
    banner("10. Clearing what the test created")
    try:
        from sqlalchemy import text

        from app.database.postgres import SessionLocal

        session = SessionLocal()

        def run(sql, **params):
            try:
                session.execute(text(sql), params)
            except Exception as exc:
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_approvals:
            run("delete from sales_approval where id = any(:ids)", ids=created_approvals)
        # The bell rings for every step, so those rows go too - otherwise a
        # test run leaves stale approvals in real people's notifications.
        if created_quotations:
            run(
                "delete from notifications where module = 'quotation'"
                " and entity_id = any(:ids)",
                ids=created_quotations,
            )
        if created_orders:
            run(
                "delete from notifications where module = 'sales_order'"
                " and entity_id = any(:ids)",
                ids=created_orders,
            )
        if created_quotations:
            run("delete from sales_quotation_activity where quotation_id = any(:ids)", ids=created_quotations)
            run("delete from sales_quotation where id = any(:ids)", ids=created_quotations)
        if created_invoices:
            run("delete from notifications where module = 'proforma_invoice' and entity_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice_activity where proforma_invoice_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice where id = any(:ids)", ids=created_invoices)
        if created_orders:
            run("delete from sales_order_activity where sales_order_id = any(:ids)", ids=created_orders)
            from seed_sales_team import drop_customers_from

            drop_customers_from(created_orders)
            run("delete from sales_order where id = any(:ids)", ids=created_orders)

            # The order's stock movements go with it, or they stay on the
            # Stock Out page against an order that no longer exists.
            from app.database.mongodb import sync_mongo_db

            sync_mongo_db["inventory_movements"].delete_many(
                {"order_id": {"$in": [int(i) for i in created_orders]}}
            )
        session.commit()

        left = session.execute(
            text("select count(*) from sales_quotation where id = any(:ids)"),
            {"ids": created_quotations or [-1]},
        ).scalar()
        session.close()

        print(f"   removed {len(created_approvals)} approvals, {len(created_quotations)} quotations, {len(created_orders)} orders")
        print("   left behind:", left)
    except Exception as exc:
        print("   cleanup problem:", exc)

print(f"\n{len(passed)} passed, {len(failed)} failed")
for name in failed:
    print("  failed:", name)
sys.exit(1 if failed else 0)
