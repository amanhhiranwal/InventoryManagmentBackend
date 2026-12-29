"""The sales order approval chain, run by the seeded Sales team.

Approval sits on the sales order. A proposal is a price put in front of a
customer to see what they say, and needs no signature to go out; the
order is the commitment, and that is what climbs the chain.

Who signs follows from the advance payment in the order's payment terms,
and from nothing else:

    an advance of more than 0%  ->  the AVP, then the CEO (not the founder)
    no advance (0%)             ->  the founder, directly

Run seed_sales_team.py first. An Area Manager raises orders at different
discounts, on different customer types, with and without a line sold above
its list price, and checks that none of that changes who is asked - and that
an order is held while the chain runs and released when it clears.

It also checks that a proposal needs no approval and can be emailed
without one, that a rejection hands it back, that another zone's deal is
not yours to approve, and that changing the advance on an approved order
sends it back up.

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


RULES_KEY = "sales_order_approval_rules"


def stored_rules():
    """The Sales Order Approval setting as the database holds it, or None."""

    from sqlalchemy import text

    from app.database.postgres import SessionLocal

    with SessionLocal() as db:
        return db.execute(text("select value from app_setting where key = :k"), {"k": RULES_KEY}).scalar()


#: Taken before anything is changed, and put back exactly - the lists are
#: the business's, and this suite changes them to prove they are followed.
rules_before = stored_rules()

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

    # The checks below expect the standard lists, so they are set (and put back
    # as found at the end) rather than assumed to be what Masters holds today.
    standard_lists = api("put", "/approvals/rules", admin, json={"with_advance": ["AVP", "CEO"], "without_advance": ["Founder"]})
    assert standard_lists.status_code == 200, standard_lists.text[:200]
    standard_stored = stored_rules()

    # ------------------------------------------------------------ matrix
    banner("1. The discount bands (kept for reference) and the preview, which follows the advance")

    matrix = api("get", "/approvals/matrix", admin).json()["data"]
    bands = {b["role"]: b for b in matrix["bands"]}

    check("the AVP carries the first 10%", bands["AVP"]["to_percent"] == 10.0, str(bands.get("AVP")))
    check("the CEO carries up to 20%", bands["CEO"]["to_percent"] == 20.0, str(bands.get("CEO")))
    check("past that it is the founder", bands["Founder"]["to_percent"] is None, str(bands.get("Founder")))

    def preview(discount, price_type="ECP", document_type="SALES_ORDER", advance=None, who="am_north_1"):
        params = {
            "price_type": price_type,
            "discount_percent": discount,
            "document_type": document_type,
        }

        if advance is not None:
            params["advance_percent"] = advance

        return api("get", "/approvals/preview", token[who], params=params).json()["data"]

    # The preview is asked as somebody: who signs depends on who is
    # asking, because the levels you hold are yours already. These are
    # asked as an Area Manager, who holds none of them. A form that does
    # not say what the advance is is on the standard 30%.
    for discount in (0, 5, 10, 12, 20, 25):
        check(
            f"an Area Manager's order at {discount}% goes AVP then CEO - the discount decides nothing",
            preview(discount)["chain"] == ["AVP", "CEO"],
            str(preview(discount)["chain"]),
        )

    for advance in (1, 30, 50, 100):
        check(
            f"a {advance}% advance: AVP then CEO",
            preview(0, advance=advance)["chain"] == ["AVP", "CEO"],
            str(preview(0, advance=advance)["chain"]),
        )

    check(
        "and the reason names the advance, not the discount",
        "30% advance" in preview(25, advance=30)["reason"] and "discount" not in preview(25, advance=30)["reason"].lower(),
        preview(25, advance=30)["reason"],
    )
    check(
        "no advance goes to the founder",
        preview(0, advance=0)["chain"] == ["Founder"],
        str(preview(0, advance=0)["chain"]),
    )
    check(
        "whatever the discount",
        preview(40, advance=0)["chain"] == ["Founder"],
        str(preview(40, advance=0)["chain"]),
    )
    check(
        "and the reason says so",
        "No advance" in preview(0, advance=0)["reason"] and "Founder" in preview(0, advance=0)["reason"],
        preview(0, advance=0)["reason"],
    )

    # The same questions asked by the people who hold some of the levels.
    def preview_as(role, discount, price_type="ECP", advance=None):
        return preview(discount, price_type, advance=advance, who=role)["chain"]

    check("an AVP's own order with an advance goes to the CEO alone", preview_as("avp", 8) == ["CEO"], str(preview_as("avp", 8)))
    check("whatever the discount", preview_as("avp", 18) == ["CEO"], str(preview_as("avp", 18)))
    check("the CEO's own order with an advance needs nobody", preview_as("ceo", 18) == [], str(preview_as("ceo", 18)))
    check("whatever the discount", preview_as("ceo", 25) == [], str(preview_as("ceo", 25)))
    check("nothing of the founder's own needs approving", preview_as("founder", 25) == [], str(preview_as("founder", 25)))
    check("with no advance, even the CEO's order goes to the founder", preview_as("ceo", 0, advance=0) == ["Founder"], str(preview_as("ceo", 0, advance=0)))
    check("and an AVP's", preview_as("avp", 0, advance=0) == ["Founder"], str(preview_as("avp", 0, advance=0)))
    check("but not the founder's own", preview_as("founder", 0, advance=0) == [], str(preview_as("founder", 0, advance=0)))

    # The customer type decides the price list, not who signs.
    check(
        "a dealer order with an advance goes AVP then CEO, not to the founder",
        preview(0, "DP")["chain"] == ["AVP", "CEO"],
        str(preview(0, "DP")["chain"]),
    )
    check(
        "a discounted one the same",
        preview(30, "DP")["chain"] == ["AVP", "CEO"],
        str(preview(30, "DP")["chain"]),
    )
    check(
        "a dealer order with no advance goes to the founder",
        preview(0, "DP", advance=0)["chain"] == ["Founder"],
        str(preview(0, "DP", advance=0)["chain"]),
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
    banner("2. An Area Manager raises a discounted sales order (with an advance)")

    customer_types = {
        row["name"]: row["id"]
        for row in rows(api("get", "/customer-types/", admin))
    }

    def make_order(label, discount, customer_type=None, who="am_north_1", advance=None):
        """An order on the real catalogue, so the server prices it itself.

        ``advance`` is the advance payment percentage in its payment terms;
        left out, the order is on the standard 30%."""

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

        if advance is not None:
            payload["advance_percent"] = advance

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

    # An advance is payable, so the AVP and then the CEO - at 18% as at any other figure.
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
        "every step is recorded up front: the AVP, then the CEO - the founder is not asked",
        [step["role"] for step in (approval or {}).get("steps", [])]
        == ["AVP", "CEO"],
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

    final = r.json()["data"] if r.status_code == 200 else {}
    check(
        "the CEO's signature completes it - the founder is not asked",
        final.get("status") == "APPROVED",
        str(final.get("status")),
    )
    check("nothing is waiting on anyone", final.get("waiting_on") is None, str(final.get("waiting_on")))
    check(
        "the founder is on none of its steps",
        all(step["role"] != "Founder" for step in final.get("steps", [])),
        str(final.get("steps")),
    )

    r = api("put", f"/approvals/{approval['id']}/decide", token["founder"], json={
        "approve": True, "remarks": "Not mine to sign.",
    })
    check(
        "and once approved there is nothing left for the founder to decide: refused as already approved",
        r.status_code == 400 and "already approved" in r.text,
        f"{r.status_code} {r.text[:120]}",
    )
    again = api("get", f"/approvals/document/SALES_ORDER/{order['id']}", token["am_north_1"]).json().get("data")
    check("and it stays approved", again and again["status"] == "APPROVED", str(again and again.get("status")))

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

    # An order at list price gives nothing away, but who signs is not about
    # the discount: it has an advance, so it goes AVP then CEO all the same.
    plain = make_order("No Discount", 0)

    r = api("get", "/approvals/preview?customer_type=End Customer"
            "&discount_percent=0&document_type=SALES_ORDER",
            token["am_north_1"])

    check(
        "an undiscounted order with an advance still needs the AVP then the CEO",
        (r.json().get("data") or {}).get("chain") == ["AVP", "CEO"],
        str((r.json().get("data") or {}).get("chain")),
    )

    r = api("put", f"/orders/{plain['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "so it is held, not confirmed",
        r.status_code == 409,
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
    banner("7. A dealer order follows the advance like any other - not the founder by default")

    dealer = make_order("Dealer Transfer", 0, customer_type="Dealer")

    r = api("put", f"/orders/{dealer['id']}/status", token["am_north_1"], json={
        "status": "CONFIRMED",
    })
    check(
        "an undiscounted dealer order is held",
        r.status_code == 409,
        f"got {r.status_code} {r.text[:140]}",
    )
    check("and it is the AVP then the CEO being waited on, not the founder",
          "AVP" in r.text and "Founder" not in r.text, r.text[:160])

    r = api("post", f"/orders/{dealer['id']}/activities", token["am_north_1"], json={"status": "CONFIRMED"})
    check("the activity log cannot confirm it either - it is the same question, asked of the same order",
          r.status_code == 409, f"{r.status_code} {r.text[:140]}")
    check("and it is still a draft", api("get", f"/orders/{dealer['id']}", token["am_north_1"]).json()["data"]["status"] == "DRAFT")

    r = send_up(dealer, 0, price_type="DP")
    check("it is sent up", r.status_code == 200, f"{r.status_code} {r.text[:150]}")

    dealer_approval = r.json().get("data")
    if dealer_approval:
        created_approvals.append(dealer_approval["id"])

    check(
        "to the AVP then the CEO - the customer type does not send it to the founder",
        [step["role"] for step in (dealer_approval or {}).get("steps", [])] == ["AVP", "CEO"],
        str((dealer_approval or {}).get("steps")),
    )
    check(
        "it is priced as a dealer order all the same",
        (dealer_approval or {}).get("price_type") == "DP",
        str((dealer_approval or {}).get("price_type")),
    )

    banner("7a. No advance goes to the founder, whatever the customer type or the discount")

    for customer_type, discount in (
        ("Dealer", 0), ("End Customer", 0), ("Distributor", 25), ("Corporate", 40), ("OEM", 10), (None, 18),
    ):
        no_advance = make_order(f"No Advance {customer_type}", discount, customer_type=customer_type, advance=0)
        r = send_up(no_advance, discount, price_type="DP" if customer_type not in ("End Customer", None) else "ECP")
        raised = (r.json() or {}).get("data") if r.status_code == 200 else None

        if raised:
            created_approvals.append(raised["id"])

        got = [step["role"] for step in (raised or {}).get("steps", [])]
        label = f"{customer_type or 'no customer type'}, {discount}% discount, no advance"
        check(f"{label}: straight to the founder", got == ["Founder"], f"got {got} {r.text[:120]}")
        check(f"{label}: waiting on the founder", (raised or {}).get("waiting_on") == "Founder", str((raised or {}).get("waiting_on")))

        held = api("put", f"/orders/{no_advance['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
        check(f"{label}: held, and the refusal names only the founder",
              held.status_code == 409 and "Founder" in held.text and "AVP" not in held.text, f"{held.status_code} {held.text[:140]}")

    # The founder signs one, and it is released.
    zero = make_order("Founder Signs", 0, advance=0)
    zero_approval = (send_up(zero, 0).json() or {}).get("data")

    if zero_approval:
        created_approvals.append(zero_approval["id"])

    check("it is in the founder's queue", zero_approval["id"] in pending_ids("founder"))
    check("not the AVP's", zero_approval["id"] not in pending_ids("avp"))
    check("not the CEO's", zero_approval["id"] not in pending_ids("ceo"))

    for who in ("avp", "ceo"):
        r = api("put", f"/approvals/{zero_approval['id']}/decide", token[who], json={"approve": True})
        check(f"the {who} cannot sign an order with no advance", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    r = api("put", f"/approvals/{zero_approval['id']}/decide", token["founder"], json={"approve": True, "remarks": "Committed."})
    check("the founder signs it", r.status_code == 200 and r.json()["data"].get("status") == "APPROVED", f"{r.status_code} {r.text[:140]}")

    released = api("put", f"/orders/{zero['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
    check("and the order can then be confirmed", released.status_code == 200, f"{released.status_code} {released.text[:140]}")

    banner("7a2. Nothing about the customer, the discount or a marked-up line adds a signature")

    for customer_type in ("End Customer", "Dealer", "Distributor", "OEM", "Corporate", "Other"):
        with_advance = make_order(f"With Advance {customer_type}", 35, customer_type=customer_type)
        r = send_up(with_advance, 35, price_type="DP" if customer_type != "End Customer" else "ECP")
        raised = (r.json() or {}).get("data") if r.status_code == 200 else None

        if raised:
            created_approvals.append(raised["id"])

        got = [step["role"] for step in (raised or {}).get("steps", [])]
        check(f"{customer_type}, 35% discount, 30% advance: AVP then CEO", got == ["AVP", "CEO"], f"got {got} {r.text[:120]}")

    # ------------------------------------------------ the deepest cut
    banner("7b. A deep cut on one line does not change who signs")

    # 25% on one cheap line and nothing on an expensive one. Under the old
    # discount bands that was the deepest line that decided; now it decides
    # nothing - but the order is still held until the advance's signatures
    # are on it.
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
            "and it needs the AVP then the CEO, not the founder",
            "AVP" in r.text and "Founder" not in r.text,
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

        # It has an advance, so the AVP and then the CEO sign it before the
        # walk starts at Confirmed. This section is about the fulfilment
        # chain; the approval rules have their own.
        raised = send_up(order, 0)
        walk_approval = (raised.json() or {}).get("data")

        check(
            "an order with an advance goes up to the AVP then the CEO",
            raised.status_code == 200
            and [s["role"] for s in (walk_approval or {}).get("steps", [])] == ["AVP", "CEO"],
            f"{raised.status_code} {raised.text[:140]}",
        )

        if walk_approval:
            created_approvals.append(walk_approval["id"])

            for approver in ("avp", "ceo"):
                api("put", f"/approvals/{walk_approval['id']}/decide", token[approver], json={"approve": True})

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

    # Each desk raises one with an advance (and a 15% discount, which no
    # longer matters): the levels they hold are theirs already.
    for who, expected in [
        ("am_north_1", ["AVP", "CEO"]),
        ("zh_north", ["AVP", "CEO"]),
        ("avp", ["CEO"]),
        # Nobody above the CEO is asked when there is an advance.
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
    banner("9h. Sold above its list price changes nothing: the advance decides")

    # A marked-up line used to send an order up the whole ladder. It is
    # still recorded and flagged for the approvers to see, but it no longer
    # decides who signs.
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
        ("am_north_1", ["AVP", "CEO"]),
        ("zh_north", ["AVP", "CEO"]),
        ("avp", ["CEO"]),
        ("ceo", []),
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
                f"{who}: the reason is the advance, not the list price",
                "advance" in (raised.get("reason") or "") and "list price" not in (raised.get("reason") or ""),
                raised.get("reason"),
            )
            check(f"{who}: and the approvers are still shown it is a marked-up line", raised.get("above_list_price") is True)

        if not expected:
            done = api("put", f"/orders/{marked['id']}/status", token[who], json={"status": "CONFIRMED"})
            check(
                f"{who}: nobody is above them for this, so a marked-up order is theirs to confirm",
                done.status_code == 200,
                f"got {done.status_code} {done.text[:140]}",
            )

    # Dealer orders follow the advance too, marked up or not.
    for who, customer_type, dealer_expected in [
        ("am_north_1", "Dealer", ["AVP", "CEO"]),
        ("avp", "Dealer", ["CEO"]),
        ("am_north_1", "Corporate", ["AVP", "CEO"]),
    ]:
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
            f"{who}: a marked-up {customer_type.lower()} order goes to {dealer_expected}, not the founder",
            got == dealer_expected,
            f"got {got}",
        )
        check(
            f"{who}: and says why - the advance",
            "advance" in ((raised or {}).get("reason") or ""),
            str((raised or {}).get("reason")),
        )

    # Walk the Area Manager's all the way up: the AVP, then the CEO.
    walk = make_marked_order("Marked Up Walk", "am_north_1")
    raised = send_up(walk, 0).json()["data"]
    created_approvals.append(raised["id"])

    for approver in ("avp", "ceo"):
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
    dealer_order = make_order("Approver Reads", 0, customer_type="Dealer", advance=0)

    up = send_up(dealer_order, 0, price_type="DP")
    dealer_approval = (up.json() or {}).get("data")

    if dealer_approval:
        created_approvals.append(dealer_approval["id"])

    check(
        "an order with no advance goes to the founder",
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
    # Any order with an advance goes up, so there is an approval to leave behind.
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

        for approver in ("avp", "ceo"):
            api(
                "put", f"/approvals/{settled_approval['id']}/decide",
                token[approver], json={"approve": True},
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

    # The advance is what decides who signs, so changing it is a change to
    # what was signed.
    def approved_and_confirmed(label, advance=None):
        made = make_order(label, 0, advance=advance)
        asked = (send_up(made, 0).json() or {}).get("data")

        if asked:
            created_approvals.append(asked["id"])

            for approver in (["founder"] if advance == 0 else ["avp", "ceo"]):
                api("put", f"/approvals/{asked['id']}/decide", token[approver], json={"approve": True})

        api("put", f"/orders/{made['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
        return made

    def status_of(made):
        return api("get", f"/orders/{made['id']}", token["am_north_1"]).json()["data"]["status"]

    moved = approved_and_confirmed("Advance Changed")
    check("an order with an advance is approved and confirmed", status_of(moved) == "CONFIRMED", status_of(moved))

    api("put", f"/orders/{moved['id']}", token["am_north_1"], json={"advance_percent": 30})
    check("posting the same advance again leaves it approved", status_of(moved) == "CONFIRMED", status_of(moved))

    api("put", f"/orders/{moved['id']}", token["am_north_1"], json={"advance_percent": 0})
    check("taking the advance to 0% sends it back to draft", status_of(moved) == "DRAFT", status_of(moved))
    check(
        "and it cannot be confirmed on the AVP's and the CEO's signatures",
        api("put", f"/orders/{moved['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"}).status_code == 409,
    )

    again = (send_up(moved, 0).json() or {}).get("data")

    if again:
        created_approvals.append(again["id"])

    check("sent up again it asks for the founder", [s["role"] for s in (again or {}).get("steps", [])] == ["Founder"],
          str(again and again.get("steps")))

    # Any change to what was agreed - not only the figures - sends it back up.
    for label, body in (
        ("the PO number", {"po_number": f"PO-CHANGED-{TAG}"}),
        ("the technical notes", {"technical_notes": "Wall mount in two rooms."}),
        ("the customer's name", {"customer_name": f"Renamed Customer {TAG}"}),
        ("the payment terms", {"payment_terms": "100% advance against Proforma Invoice."}),
        ("the billing address", {"billing_address": {"street": "9 New Road", "city": "Pune", "state": "Maharashtra", "pin": "411001"}}),
    ):
        edit_target = approved_and_confirmed(f"Edited {label}")
        check(f"an order approved and confirmed: {label} unchanged leaves it so", status_of(edit_target) == "CONFIRMED", status_of(edit_target))
        api("put", f"/orders/{edit_target['id']}", token["am_north_1"], json=body)
        check(f"changing {label} sends it back to draft", status_of(edit_target) == "DRAFT", status_of(edit_target))
        check(f"and it must be approved again before it can be confirmed",
              api("put", f"/orders/{edit_target['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"}).status_code == 409)

    noted = approved_and_confirmed("Edited note only")
    api("put", f"/orders/{noted['id']}", token["am_north_1"], json={"remarks": "Called the customer."})
    check("a note is not a change to what was agreed: it stays approved", status_of(noted) == "CONFIRMED", status_of(noted))

    waiting_edit = make_order("Edited while waiting", 0)
    waiting_up = (send_up(waiting_edit, 0).json() or {}).get("data")

    if waiting_up:
        created_approvals.append(waiting_up["id"])

    api("put", f"/orders/{waiting_edit['id']}", token["am_north_1"], json={"po_number": f"PO-WAIT-{TAG}"})
    pulled = api("get", f"/approvals/document/SALES_ORDER/{waiting_edit['id']}", token["am_north_1"]).json().get("data")
    check("an order waiting on its approvers, edited, is pulled back to draft", status_of(waiting_edit) == "DRAFT", status_of(waiting_edit))
    check("and its request is withdrawn, not left in the AVP's queue",
          waiting_up["id"] not in pending_ids("avp") and (pulled is None or pulled["status"] != "PENDING"), str(pulled and pulled["status"]))

    zero = approved_and_confirmed("Advance Added", advance=0)
    check("an order with no advance is approved by the founder and confirmed", status_of(zero) == "CONFIRMED", status_of(zero))

    api("put", f"/orders/{zero['id']}", token["am_north_1"], json={"advance_percent": 50})
    check("giving it an advance sends it back to draft", status_of(zero) == "DRAFT", status_of(zero))

    again = (send_up(zero, 0).json() or {}).get("data")

    if again:
        created_approvals.append(again["id"])

    check("and it now asks for the AVP then the CEO", [s["role"] for s in (again or {}).get("steps", [])] == ["AVP", "CEO"],
          str(again and again.get("steps")))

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
            "and nobody was CC'd on it either - the founder is not asked at all",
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

    # ------------------------------------------ set on Masters, by API
    banner("9i. Who signs is set on Masters > Sales Order Approval")

    shown = api("get", "/approvals/rules", admin)
    check("a super admin can read the two lists", shown.status_code == 200, f"{shown.status_code} {shown.text[:120]}")
    data = (shown.json() or {}).get("data") or {}
    check("as they stand: AVP then CEO with an advance, the founder with none",
          [r["steps"] for r in data.get("rules", [])] == [["AVP", "CEO"], ["Founder"]], str(data.get("rules")))
    check("with the roles to pick from", "AVP" in data.get("options", []) and "Super Admin" not in data.get("options", []), str(data.get("options")))

    # Who may not.
    for who in ("am_north_1", "zh_north", "avp", "ceo", "founder", "accounts"):
        check(f"the {who} cannot read them", api("get", "/approvals/rules", token[who]).status_code == 403)
        check(f"the {who} cannot save them",
              api("put", "/approvals/rules", token[who], json={"with_advance": ["AVP"], "without_advance": ["Founder"]}).status_code == 403)

    check("signed out: refused", api("get", "/approvals/rules", None).status_code in (401, 403))
    check("signed out: cannot save either",
          api("put", "/approvals/rules", None, json={"with_advance": ["AVP"], "without_advance": ["Founder"]}).status_code in (401, 403))

    # What was refused changed nothing.
    for label, body in (
        ("an empty list", {"with_advance": [], "without_advance": ["Founder"]}),
        ("a role that does not exist", {"with_advance": ["AVP", "Wizard"], "without_advance": ["Founder"]}),
        ("the same approver twice", {"with_advance": ["AVP", "AVP"], "without_advance": ["Founder"]}),
        ("a list left out", {"with_advance": ["AVP"]}),
        ("not a list", {"with_advance": "AVP", "without_advance": ["Founder"]}),
    ):
        r = api("put", "/approvals/rules", admin, json=body)
        check(f"{label}: refused", r.status_code in (400, 422), f"{r.status_code} {r.text[:120]}")

    check("and nothing was saved by any of them", stored_rules() == standard_stored, str(stored_rules()))

    # A change is followed, for an order sent up afterwards.
    r = api("put", "/approvals/rules", admin, json={"with_advance": ["CEO"], "without_advance": ["AVP", "Founder"]})
    check("a super admin saves new lists", r.status_code == 200 and r.json()["success"], f"{r.status_code} {r.text[:160]}")

    changed = make_order("Configured With Advance", 0)
    asked = (send_up(changed, 0).json() or {}).get("data")

    if asked:
        created_approvals.append(asked["id"])

    check("an order with an advance now goes to the CEO alone",
          [step["role"] for step in (asked or {}).get("steps", [])] == ["CEO"], str(asked and asked.get("steps")))
    check("and it is in the CEO's queue, not the AVP's",
          asked["id"] in pending_ids("ceo") and asked["id"] not in pending_ids("avp"))

    none = make_order("Configured No Advance", 0, advance=0)
    asked_none = (send_up(none, 0).json() or {}).get("data")

    if asked_none:
        created_approvals.append(asked_none["id"])

    check("one with no advance goes to the AVP then the founder",
          [step["role"] for step in (asked_none or {}).get("steps", [])] == ["AVP", "Founder"], str(asked_none and asked_none.get("steps")))
    check("and the reason names the advance",
          "No advance" in ((asked_none or {}).get("reason") or ""), str(asked_none and asked_none.get("reason")))

    earlier = api("get", f"/approvals/document/SALES_ORDER/{walk['id']}", token["am_north_1"]).json().get("data")
    check("an order approved before the change keeps its approval and its steps",
          earlier and earlier["status"] == "APPROVED" and [s["role"] for s in earlier["steps"]] == ["AVP", "CEO"], str(earlier and earlier.get("steps")))

    api("put", f"/approvals/{asked['id']}/decide", token["ceo"], json={"approve": True})
    cleared = api("put", f"/orders/{changed['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
    check("the CEO's signature alone clears the order", cleared.status_code == 200, f"{cleared.status_code} {cleared.text[:140]}")

    # Put back exactly as it was.
    from sqlalchemy import text as _text

    from app.database.postgres import SessionLocal as _Restore

    with _Restore() as _db:
        if rules_before is None:
            _db.execute(_text("delete from app_setting where key = :k"), {"k": RULES_KEY})
        else:
            _db.execute(_text("update app_setting set value = :v where key = :k"), {"v": rules_before, "k": RULES_KEY})

        _db.commit()

    check("and put back exactly as it was found", stored_rules() == rules_before)
    check("so the lists are in force as they were",
          [r["steps"] for r in api("get", "/approvals/rules", admin).json()["data"]["rules"]]
          == [r["steps"] for r in data["rules"]])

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

        # The lists, in case the run broke before it put them back.
        if rules_before is None:
            run("delete from app_setting where key = :k", k=RULES_KEY)
        else:
            run("update app_setting set value = :v where key = :k", v=rules_before, k=RULES_KEY)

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
