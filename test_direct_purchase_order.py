"""New Purchase Order, raised directly from its form, through the API.

  * the PO is a draft with the lines, prices, GST and totals worked out on
    the server, the payment schedule from the terms and the expected
    delivery date, and the Bill To / Ship To / terms that were sent;
  * behind it, a requisition raised by procurement (approved, no manager
    step) and the vendor's quotation, marked selected;
  * it then runs the normal chain: submitted for approval, and once
    approved it is one the company's warehouse can receive against;
  * refused: no permission, a company that is not the caller's, a SKU not
    in the catalogue, a GST rate off the slabs, a past delivery date, no
    payment terms, no Ship To, an unapproved vendor;
  * a refusal late in the chain (bad payment terms) saves nothing at all.

    docker exec -w /app backend_app python test_direct_purchase_order.py
"""

import sys
import uuid
from datetime import date, timedelta

from sqlalchemy import text

from app.database.postgres import SessionLocal
from app.models.procurement import Vendor
from app.services.inventory_service import InventoryService
from seed_sales_team import ADMIN_EMAIL, ADMIN_PASSWORD, TEAM_PASSWORD, api, email_for, login

TAG = uuid.uuid4().hex[:6].upper()
SKU = f"DPO-{TAG}"
passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def data(response):
    body = response.json()
    return body.get("data", body) if isinstance(body, dict) else body


def scalar(statement, **params):
    with SessionLocal() as session:
        return session.execute(text(statement), params).scalar()


admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
salesperson = login(email_for("am_north_1"), TEAM_PASSWORD)
in_week = (date.today() + timedelta(days=7)).isoformat()
vendors, pos, extra_prs = [], [], []

with SessionLocal() as session:
    for status in ("APPROVED", "DRAFT", "APPROVED", "APPROVED", "APPROVED"):
        v = Vendor(vendor_code=f"VD{status[0]}{len(vendors)}{TAG}", name=f"Direct PO Vendor {status} {len(vendors)} {TAG}",
                   address="Okhla Phase 2", city="New Delhi", state="Delhi", pin_code="110020", status=status)
        session.add(v)
        session.flush()
        vendors.append(v.id)
    session.commit()
good_vendor, draft_vendor, quoting_vendor, late_vendor, other_vendor = vendors


def attachment(token):
    import requests

    from seed_sales_team import BASE

    r = requests.post(f"{BASE}/attachments", headers={"Authorization": f"Bearer {token}"},
                      files={"file": ("quote.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")}, timeout=30)
    assert r.status_code < 400, r.text
    key = data(r)["key"]
    return {"key": key, "name": "quote.pdf", "size": 16, "type": "application/pdf"}

meta = data(api("get", "/purchase-orders/form-meta", admin))
company = next(c for c in meta["companies"] if c["warehouses"])
warehouse = company["warehouses"][0]
other_company_ids = {c["id"] for c in meta["companies"]}
InventoryService.items_col.insert_one({
    "name": f"Direct PO Test {TAG}", "serial_number": "", "product_type_code": "TEST", "category": "Test",
    "company_id": company["id"], "attributes": {"model_number": SKU, "unit": "Nos", "instock": 0}, "dpo_test_tag": TAG,
})
department = scalar("select id from department where is_active order by id limit 1")

# A buyer with a manager, as in real use: the PO's first approval step is
# the raiser's reporting manager, and nobody approves what they raised.
admin_id = scalar("select cast(id as text) from users where email = :e", e=ADMIN_EMAIL)
procurement_role = scalar("select cast(id as text) from roles where role_name = 'Procurement'")
buyer_email = f"dpo.buyer.{TAG.lower()}@mailinator.com"
r = api("post", "/users/", admin, json={
    "first_name": "Dpo", "last_name": f"Buyer {TAG}", "email": buyer_email, "password": TEAM_PASSWORD,
    "phone_number": "9800000051", "employee_id": f"DPO-{TAG}", "role_ids": [procurement_role],
    "company_ids": [company["id"]], "reports_to_id": admin_id, "department_id": department,
})
assert r.status_code < 400, r.text
buyer_id = data(r)["id"]
with SessionLocal() as session:
    session.execute(text("update users set must_change_password = false where id = :i"), {"i": buyer_id})
    session.commit()
buyer = login(buyer_email, TEAM_PASSWORD)


def body(**changes):
    payload = {
        "company_id": company["id"], "vendor_id": good_vendor, "purchase_type": "STOCK",
        "department_id": department, "expected_delivery": in_week,
        "bill_to": company["bill_to"], "ship_to": warehouse["address"],
        "payment_term_type": "ADVANCE_CREDIT", "advance_percent": 40, "credit_days": 30, "payment_mode": "BANK_TRANSFER",
        "delivery_terms": "Door delivery", "warranty_terms": "1 year",
        "terms": ["Deliver between 10 am and 5 pm.", "Quote this PO number on the invoice."],
        "remarks": f"Direct PO test {TAG}",
        "contact_name": "Arjun Mehta", "contact_designation": "Sales Manager",
        "contact_dial_code": "+91", "contact_mobile": "98765 43210", "contact_email": f"arjun.{TAG.lower()}@mailinator.com",
        "items": [
            {"sku": SKU, "quantity": 4, "uom": "Nos", "unit_rate": 2500, "gst_rate": 18},
            {"product_name": "Installation service", "quantity": 1, "uom": "Job", "unit_rate": 1000, "gst_rate": 18,
             "discount_percent": 10},
        ],
    }
    payload.update(changes)
    return payload


def prs_now():
    return scalar("select count(*) from purchase_requisition")


try:
    print("\nForm details")
    check("the meta lists the caller's companies with Bill To and warehouses",
          company["bill_to"] and warehouse["address"] and meta["terms"], str(company)[:200])
    r = api("get", "/purchase-orders/catalogue", admin, params={"company_id": company["id"], "search": SKU})
    check("the catalogue finds the company's product, with its unit", r.status_code == 200
          and [p["sku"] for p in data(r)] == [SKU] and data(r)[0]["unit"] == "Nos", r.text[:200])
    r = api("get", "/purchase-orders/catalogue", admin, params={"company_id": str(uuid.uuid4())})
    check("another company's catalogue is not found", r.status_code == 404, str(r.status_code))
    r = api("get", "/purchase-orders/form-meta", salesperson)
    check("no purchase_order.manage, no form", r.status_code == 403, str(r.status_code))

    check("the form shows the number the order will take", str(meta.get("next_number", "")).startswith("PO-"), str(meta.get("next_number")))

    print("\nBank details corrected from the order form")
    bank = {"account_holder": "Acme Pvt Ltd", "bank_name": "HDFC Bank", "branch": "MG Road", "account_number": "50200084729104",
            "ifsc": "hdfc0000128", "bank_pin": "201302"}
    before_name = scalar("select name from vendor where id = :i", i=good_vendor)
    r = api("patch", f"/vendors/{good_vendor}/bank", salesperson, json=bank)
    check("refused: without vendor.manage", r.status_code == 403, str(r.status_code))
    r = api("patch", f"/vendors/{good_vendor}/bank", admin, json={**bank, "ifsc": "nonsense"})
    check("refused: an IFSC that is not one", r.status_code == 400 and "IFSC" in r.text, r.text[:160])
    r = api("patch", f"/vendors/{good_vendor}/bank", admin, json=bank)
    saved = data(r) if r.status_code == 200 else {}
    check("saved, the IFSC in capitals, and nothing else about the vendor changed",
          saved.get("ifsc") == "HDFC0000128" and saved.get("account_number") == "50200084729104"
          and saved.get("bank_pin") == "201302" and saved.get("name") == before_name, r.text[:200])

    print("\nRefusals")
    before = prs_now()
    cases = [
        ("a salesperson cannot raise a PO", salesperson, body(), 403, None),
        ("a company that is not the caller's", admin, body(company_id=str(uuid.uuid4())), 400, "your companies"),
        ("a SKU not in the catalogue", admin, body(items=[{"sku": "NO-SUCH-SKU", "quantity": 1, "unit_rate": 5}]), 400, "catalogue"),
        ("a GST rate off the slabs", admin, body(items=[{"product_name": "X", "quantity": 1, "unit_rate": 5, "gst_rate": 7}]), 400, "GST"),
        ("a line with no rate", admin, body(items=[{"product_name": "X", "quantity": 1}]), 400, "rate"),
        ("a line with no quantity", admin, body(items=[{"product_name": "X", "quantity": 0, "unit_rate": 5}]), 400, "quantity"),
        ("no products", admin, body(items=[]), 400, "product"),
        ("a past delivery date", admin, body(expected_delivery="2020-01-01"), 400, "past"),
        ("no payment terms", admin, body(payment_term_type=None), 400, "payment terms"),
        ("no Ship To", admin, body(ship_to=""), 400, "Ship To"),
        ("an unapproved vendor", admin, body(vendor_id=draft_vendor), 409, None),
        ("bad payment terms, found after the requisition is built", admin, body(payment_term_type="NONSENSE"), 400, None),
        ("no contact name", admin, body(contact_name=" "), 400, "full name"),
        ("no contact designation", admin, body(contact_designation=""), 400, "designation"),
        ("an Indian mobile number that is not ten digits", admin, body(contact_mobile="98765"), 400, "digits"),
        ("a contact email that is not one", admin, body(contact_email="arjun at example"), 400, "email"),
        ("a requisition type the forms no longer offer", admin, body(purchase_type="OFFICE"), 400, "Stock, Project"),
        ("a typed delivery address that is half done", admin, body(ship_to="", ship_parts={"line1": "Plot 4", "city": "Noida"}), 400, "Complete the delivery address"),
    ]
    for name, token, payload, code, word in cases:
        r = api("post", "/purchase-orders/direct", token, json=payload)
        check(f"refused: {name}", r.status_code == code and (word is None or word.lower() in r.text.lower()),
              f"{r.status_code} {r.text[:160]}")
    check("and not one refusal left a requisition behind", prs_now() == before, f"{before} -> {prs_now()}")

    print("\nA direct PO")
    paper = {"key": f"test-{TAG}.pdf", "name": "Quotation.pdf", "size": 10, "type": "application/pdf"}
    r = api("post", "/purchase-orders/direct", buyer, json=body(attachments=[paper]))
    po = data(r)
    check("documents sent with the order come back on it", po.get("attachments") == [paper], str(po.get("attachments")))
    check("a buyer creates it as a draft", r.status_code == 200 and po["status"] == "DRAFT", r.text[:200])
    pos.append(po.get("id"))
    lines = {i["product_name"]: i for i in po["items"]}
    check("the catalogue line takes the product's name and SKU",
          lines.get(f"Direct PO Test {TAG}", {}).get("sku") == SKU, str(list(lines)))
    # 4 x 2500 = 10000 + 18% = 11800; 1000 - 10% = 900 + 18% = 1062.
    check("totals worked out on the server", po["taxable_total"] == 10900 and po["grand_total"] == 12862,
          f"{po['taxable_total']} {po['grand_total']}")
    pay = po["payments"]
    check("the schedule follows the terms: 40% advance, 60% after 30 days",
          [p["percent"] for p in pay] == [40, 60] and round(sum(p["amount"] for p in pay), 2) == 12862, str(pay))
    check("expected delivery, Bill To, Ship To, terms and warranty are as sent",
          po["expected_delivery"] == in_week and po["bill_to"] == company["bill_to"] and po["ship_to"] == warehouse["address"]
          and po["terms"] == body()["terms"] and po["warranty_terms"] == "1 year" and po["delivery_terms"] == "Door delivery",
          str({k: po.get(k) for k in ("expected_delivery", "ship_to", "terms", "warranty_terms")})[:300])
    pr_status = scalar("select status || '/' || procurement_status from purchase_requisition where id = :i", i=po["requisition_id"])
    check("the primary contact is kept with the order",
          (po["contact_name"], po["contact_designation"], po["contact_mobile"], po["contact_email"])
          == ("Arjun Mehta", "Sales Manager", "+91 9876543210", f"arjun.{TAG.lower()}@mailinator.com"),
          str({k: po.get(k) for k in ("contact_name", "contact_mobile", "contact_email")}))
    check("behind it, an approved requisition with its PO raised", pr_status.startswith("APPROVED/"), pr_status)
    typed = api("post", "/purchase-orders/direct", buyer, json=body(
        ship_to="", contact_dial_code="+1", contact_mobile="(512) 555-0100",
        ship_parts={"line1": "1 Market Street", "city": "Austin", "state": "Texas", "pincode": "73301", "country": "United States"}))
    check("a typed delivery address is laid out on the order, and another country's number is taken",
          typed.status_code == 200 and data(typed)["ship_to"] == "1 Market Street\nAustin, Texas - 73301, United States"
          and data(typed)["contact_mobile"] == "+1 5125550100", typed.text[:200])
    pos.append((data(typed) or {}).get("id") if typed.status_code == 200 else None)
    check("and the vendor's quotation, selected",
          scalar("select status from vendor_quotation where id = :i", i=po["quotation_id"]) == "SELECTED")
    check("the requisition is for that company",
          scalar("select cast(company_id as text) from purchase_requisition where id = :i", i=po["requisition_id"]) == company["id"])

    print("\nThe normal chain from here")
    pdf_url = f"/purchase-orders/{po['id']}/pdf"
    for token, who in ((buyer, "the buyer"), (admin, "an admin")):
        r = api("get", pdf_url, token)
        check(f"refused: no PDF of a draft PO, even for {who}", r.status_code == 409 and "approved" in r.text, r.text[:160])
    r = api("post", f"/purchase-orders/{po['id']}/action", buyer, json={"action": "SUBMIT"})
    check("submitted for approval by amount", r.status_code == 200 and data(r)["status"] == "PENDING_APPROVAL", r.text[:200])
    r = api("get", pdf_url, admin)
    check("refused: no PDF while it awaits approval", r.status_code == 409, r.text[:160])
    with SessionLocal() as session:
        session.execute(text("update purchase_order set status = 'APPROVED' where id = :i"), {"i": po["id"]})
        session.commit()
    for token, who in ((buyer, "the buyer"), (admin, "an admin")):
        r = api("get", pdf_url, token)
        check(f"once approved, the PDF downloads for {who}", r.status_code == 200 and r.content[:4] == b"%PDF",
              str(r.status_code))
    r = api("get", "/grn/purchase-orders", admin, params={"warehouse_id": warehouse["id"], "search": po["po_number"]})
    check("once approved, the company's warehouse can receive against it",
          r.status_code == 200 and [p["id"] for p in data(r)] == [po["id"]], r.text[:200])
    if company["id"] in other_company_ids:
        others = [c for c in meta["companies"] if c["id"] != company["id"] and c["warehouses"]]
        if others:
            r = api("get", "/grn/purchase-orders", admin, params={"warehouse_id": others[0]["warehouses"][0]["id"],
                                                                 "search": po["po_number"]})
            check("and no other company's warehouse can", r.status_code == 200 and data(r) == [], r.text[:200])

    print("\nAccounts pay an instalment, with its proof")
    advance = data(api("get", f"/purchase-orders/{po['id']}", buyer))["payments"][0]
    url = f"/purchase-orders/{po['id']}/payments/{advance['id']}"
    r = api("put", url, buyer, json={"bank_name": "HDFC Bank", "reference": "Advance"})
    check("procurement fill in the advance", r.status_code == 200, r.text[:160])
    r = api("post", f"{url}/action", buyer, json={"action": "SUBMIT"})
    check("and send it to accounts", r.status_code == 200, r.text[:160])
    r = api("post", f"{url}/action", admin, json={"action": "APPROVE"})
    check("accounts approve it", r.status_code == 200, r.text[:160])
    r = api("post", f"{url}/action", buyer, json={"action": "MARK_PAID"})
    check("refused: procurement cannot mark it paid", r.status_code == 403, str(r.status_code))
    r = api("post", f"{url}/action", admin, json={"action": "MARK_PAID", "paid_on": (date.today() + timedelta(days=1)).isoformat()})
    check("refused: a paid-on date in the future", r.status_code == 400 and "future" in r.text, r.text[:160])
    r = api("post", f"{url}/action", admin, json={"action": "MARK_PAID", "paid_on": "not a date"})
    check("refused: a paid-on date that is not a date", r.status_code == 400, r.text[:160])
    proof = attachment(admin)
    r = api("post", f"{url}/action", admin, json={
        "action": "MARK_PAID", "remarks": "Paid in full.", "paid_reference": "UTR123456",
        "paid_on": date.today().isoformat(), "proof": [proof],
    })
    check("accounts mark it paid, with the UTR, the day and the proof", r.status_code == 200, r.text[:160])
    r = api("get", url, admin)
    detail = data(r)
    check("the payment's page has it all", r.status_code == 200 and detail["status"] == "PAID"
          and detail["paid_reference"] == "UTR123456" and detail["paid_on"] == date.today().isoformat()
          and [f["key"] for f in detail["proof"]] == [proof["key"]] and detail["remarks"] == "Paid in full.",
          str({k: detail.get(k) for k in ("status", "paid_reference", "paid_on", "proof", "remarks")})[:300])
    check("with its PO, the whole schedule and its own history",
          detail["purchase_order"]["po_number"] == po["po_number"] and len(detail["schedule"]) == 2
          and [h["action"] for h in detail["history"]][0] == "Payment Marked Paid"
          and all(h["new_value"].get("instalment") == advance["label"] for h in detail["history"]),
          str([h["action"] for h in detail["history"]]))
    r = api("get", url, salesperson)
    check("no PO or payment permission, no payment page", r.status_code == 403, str(r.status_code))
    r = api("get", f"/purchase-orders/{po['id']}/payments/999999999", admin)
    check("an instalment of another PO is not found", r.status_code == 404, str(r.status_code))

    print("\nAgainst a desk requisition")
    r = api("post", "/procurement/requisitions", buyer, json={
        "purchase_type": "STOCK", "priority": "NORMAL", "required_by": in_week, "company_id": company["id"],
        "department_id": department, "delivery_location": "Noida Store", "delivery_address": "Noida 201301", "purpose": f"Desk PR {TAG}",
        "items": [{"product_name": f"Direct PO Test {TAG}", "sku": SKU, "uom": "Nos", "quantity": 6},
                  {"product_name": "Cable tray", "uom": "Nos", "quantity": 3},
                  {"product_name": "Wall bracket", "uom": "Nos", "quantity": 2}],
    })
    desk_pr = data(r)
    check("the buyer raises a desk requisition", r.status_code == 200, r.text[:200])
    extra_prs.append(desk_pr.get("id"))
    line_a, line_b, line_c = (i["id"] for i in desk_pr["items"])
    options = data(api("get", "/purchase-orders/requisitions", buyer))
    mine = [o for o in options if o["id"] == desk_pr["id"]]
    check("it is offered on the form, with 3 open lines", mine and mine[0]["open_lines"] == 3, str(mine))
    r = api("get", "/purchase-orders/requisitions", salesperson)
    check("no PO permission, no requisitions offered", r.status_code == 403, str(r.status_code))
    fill = data(api("get", f"/purchase-orders/requisitions/{desk_pr['id']}", buyer))
    check("the prefill carries its company, date, place and lines",
          fill["company_id"] == company["id"] and fill["required_by"] == in_week and fill["delivery_location"] == "Noida Store"
          and [i["id"] for i in fill["items"]] == [line_a, line_b, line_c], str(fill)[:300])

    # Quotes: one vendor current, one expired.
    for vendor_id, line, rate in ((quoting_vendor, line_b, 700), (late_vendor, line_c, 900)):
        r = api("post", "/vendor-quotations", buyer, json={
            "requisition_id": desk_pr["id"], "vendor_id": vendor_id, "quotation_date": date.today().isoformat(),
            "valid_until": in_week, "attachments": [attachment(buyer)],
            "items": [{"requisition_item_id": line, "quantity": 3 if line == line_b else 2, "unit_rate": rate, "gst_rate": 18}],
        })
        check(f"vendor {vendor_id} quotes", r.status_code == 200, r.text[:200])
    with SessionLocal() as session:
        session.execute(text("update vendor_quotation set valid_until = current_date - 1 where requisition_id = :r and vendor_id = :v"),
                        {"r": desk_pr["id"], "v": late_vendor})
        session.commit()
    fill = data(api("get", f"/purchase-orders/requisitions/{desk_pr['id']}", buyer))
    late = [q for q in fill["quotations"] if q["vendor_id"] == late_vendor]
    check("the prefill shows each vendor's quotation, the expired one marked", len(fill["quotations"]) == 2
          and late and late[0]["expired"], str(fill["quotations"])[:300])

    def against(**changes):
        return body(requisition_id=desk_pr["id"], **changes)

    before = prs_now()
    for name, payload, code in [
        ("a line of another requisition", against(items=[{"requisition_item_id": 999999999, "quantity": 1, "unit_rate": 5}]), 400),
        ("more than the requisition asks for", against(items=[{"requisition_item_id": line_a, "quantity": 7, "unit_rate": 5}]), 400),
        ("a different company from the requisition's",
         against(company_id=next((c["id"] for c in meta["companies"] if c["id"] != company["id"]), str(uuid.uuid4())),
                 items=[{"requisition_item_id": line_a, "quantity": 1, "unit_rate": 5}]), 400),
        ("only added products, no line of the requisition",
         against(items=[{"product_name": "Patch panel", "quantity": 1, "unit_rate": 5}]), 400),
        *((f"an added product {why}",
           against(items=[{"requisition_item_id": line_a, "quantity": 1, "unit_rate": 5},
                          {"product_name": "Patch panel", "quantity": 1, "unit_rate": 5, **wrong}]), 400)
          for why, wrong in [("without a name", {"product_name": ""}), ("with no rate", {"unit_rate": ""}),
                             ("with no quantity", {"quantity": 0}), ("with a GST that is no slab", {"gst_rate": 7}),
                             ("not in the catalogue", {"sku": "NO-SUCH-SKU"})]),
    ]:
        r = api("post", "/purchase-orders/direct", buyer, json=payload)
        check(f"refused: {name}", r.status_code == code, f"{r.status_code} {r.text[:160]}")
    r = api("post", "/purchase-orders/direct", salesperson, json=against(items=[{"requisition_item_id": line_a, "quantity": 1, "unit_rate": 5}]))
    check("refused: a salesperson", r.status_code == 403, str(r.status_code))

    r = api("post", "/purchase-orders/direct", buyer, json=against(items=[
        {"requisition_item_id": line_a, "quantity": 6, "unit_rate": 2000, "gst_rate": 18}]))
    po_a = data(r)
    pos.append(po_a.get("id") if r.status_code == 200 else None)
    check("a PO for one line, on the same requisition, with the form's prices",
          r.status_code == 200 and po_a["requisition_id"] == desk_pr["id"] and po_a["grand_total"] == 14160
          and [i["sku"] for i in po_a["items"]] == [SKU], r.text[:200])
    check("no new requisition was raised for it", prs_now() == before, f"{before} -> {prs_now()}")
    r = api("post", "/purchase-orders/direct", buyer, json=against(items=[{"requisition_item_id": line_a, "quantity": 1, "unit_rate": 5}]))
    check("refused: a line already on a PO", r.status_code == 409, f"{r.status_code} {r.text[:160]}")
    mine = [o for o in data(api("get", "/purchase-orders/requisitions", buyer)) if o["id"] == desk_pr["id"]]
    check("the requisition now shows 2 open lines", mine and mine[0]["open_lines"] == 2, str(mine))

    r = api("post", "/purchase-orders/direct", buyer, json=against(vendor_id=quoting_vendor, items=[
        {"requisition_item_id": line_b, "quantity": 3, "unit_rate": 1, "gst_rate": 0},
        {"product_name": "Patch panel", "quantity": 2, "uom": "Nos", "unit_rate": 100, "gst_rate": 18,
         "description": "24 port"}]))
    po_b = data(r)
    pos.append(po_b.get("id") if r.status_code == 200 else None)
    check("a vendor who quoted is held to the quotation, not the form's prices",
          r.status_code == 200 and po_b["items"][0]["unit_rate"] == 700, r.text[:200])
    lines = po_b.get("items") or []
    check("a product added beyond the requisition is on the order, linked to no requisition line",
          [(i["product_name"], i["requisition_item_id"], i["total"]) for i in lines[1:]] == [("Patch panel", None, 236)],
          str(lines)[:300])
    check("and is in the totals and the payment schedule",
          (po_b.get("subtotal"), po_b.get("gst_total"), po_b.get("grand_total")) == (2300, 414, 2714)
          and round(sum(p["amount"] for p in po_b.get("payments") or []), 2) == 2714,
          str({k: po_b.get(k) for k in ("subtotal", "gst_total", "grand_total", "payments")})[:300])
    check("the requisition keeps its own three lines",
          scalar("select count(*) from purchase_requisition_item where requisition_id = :r", r=desk_pr["id"]) == 3)

    r = api("post", "/purchase-orders/direct", buyer, json=against(vendor_id=late_vendor, items=[
        {"requisition_item_id": line_c, "quantity": 2, "unit_rate": 950, "gst_rate": 18}]))
    po_c = data(r)
    pos.append(po_c.get("id") if r.status_code == 200 else None)
    check("an expired quotation: the form's prices become its revision",
          r.status_code == 200 and po_c["items"][0]["unit_rate"] == 950 and po_c["grand_total"] == 2242, r.text[:200])
    statuses = [row[0] for row in SessionLocal().execute(text(
        "select status from vendor_quotation where requisition_id = :r and vendor_id = :v order by version"),
        {"r": desk_pr["id"], "v": late_vendor})]
    check("and the expired one is kept as revised", statuses == ["REVISED", "SELECTED"], str(statuses))
    mine = [o for o in data(api("get", "/purchase-orders/requisitions", buyer)) if o["id"] == desk_pr["id"]]
    check("with every line on a PO, it is no longer offered", mine == [], str(mine))

    print("\nEditing a draft on the order form")
    a_id, b_id = po_a["id"], po_b["id"]

    def total(po_id):
        return float(scalar("select grand_total from purchase_order where id = :i", i=po_id))

    def lines_of(po_id):
        return scalar("select count(*) from purchase_order_item where purchase_order_id = :i", i=po_id)

    def edit(po_id, token=None, **changes):
        return api("put", f"/purchase-orders/{po_id}/direct", token or buyer, json=against(**changes))

    r = api("get", f"/purchase-orders/{a_id}/form", buyer)
    form = data(r)
    check("a draft opens on the form", r.status_code == 200 and form["order"]["po_number"] == po_a["po_number"], r.text[:200])
    offered = {i["id"]: i["quantity"] for i in form.get("prefill", {}).get("items", [])}
    check("its own lines count as still to order", offered.get(line_a) == 6 and line_b not in offered, str(offered))
    check("and it is not held to the prices the form recorded",
          all(q["vendor_id"] != good_vendor for q in form["prefill"]["quotations"]), str(form["prefill"]["quotations"])[:200])
    check("no procurement permission, no form", api("get", f"/purchase-orders/{a_id}/form", salesperson).status_code == 403)
    one = [{"requisition_item_id": line_a, "quantity": 5, "unit_rate": 1800, "gst_rate": 18}]
    check("nor may they save it", edit(a_id, salesperson, items=one).status_code == 403)

    quote_before = scalar("select quotation_id from purchase_order where id = :i", i=a_id)
    r = edit(a_id, items=one, contact_name="Meera Nair")
    saved = data(r)
    check("saving changes the quantity and the price", r.status_code == 200 and saved["grand_total"] == 10620
          and saved["items"][0]["quantity"] == 5 and saved["contact_name"] == "Meera Nair", r.text[:200])
    check("it stays the same order, with the same number", saved.get("id") == a_id and saved.get("po_number") == po_a["po_number"])
    check("the schedule adds up to the new total", round(sum(p["amount"] for p in saved.get("payments") or []), 2) == 10620,
          str(saved.get("payments"))[:200])
    check("the form's own quotation is corrected, not doubled",
          scalar("select quotation_id from purchase_order where id = :i", i=a_id) == quote_before
          and scalar("select count(*) from vendor_quotation where requisition_id = :r and vendor_id = :v",
                     r=desk_pr["id"], v=good_vendor) == 1)
    check("the history says it was updated",
          any(row.get("action") == "Purchase Order Updated" for row in saved.get("activity") or []), str(saved.get("activity"))[:200])

    for name, changes, code in [
        ("more than the requisition asks for", {"items": [{**one[0], "quantity": 7}]}, 400),
        ("no line of the requisition", {"items": [{"product_name": "Patch panel", "quantity": 1, "unit_rate": 5}]}, 400),
        ("a vendor who is not approved", {"items": one, "vendor_id": draft_vendor}, 409),
        ("a delivery date gone by", {"items": one, "expected_delivery": "2020-01-01"}, 400),
    ]:
        r = edit(a_id, **changes)
        check(f"refused: {name}", r.status_code in (400, 409) if code == 409 else r.status_code == code, f"{r.status_code} {r.text[:160]}")
    check("a refused save leaves the order as it was", total(a_id) == 10620 and lines_of(a_id) == 1,
          f"{total(a_id)} / {lines_of(a_id)}")

    r = edit(a_id, items=one, vendor_id=other_vendor)
    check("the vendor can be changed", r.status_code == 200 and data(r)["vendor_id"] == other_vendor, r.text[:200])
    check("and the first vendor's quotation is free again",
          scalar("select status from vendor_quotation where id = :i", i=quote_before) == "RECEIVED")
    r = edit(a_id, items=[{**one[0], "unit_rate": 1900}])
    check("changing back takes the new price", r.status_code == 200 and data(r)["items"][0]["unit_rate"] == 1900, r.text[:200])

    r = edit(b_id, vendor_id=quoting_vendor, items=[
        {"requisition_item_id": line_b, "quantity": 1, "unit_rate": 1, "gst_rate": 0},
        {"product_name": "Patch panel", "quantity": 3, "uom": "Nos", "unit_rate": 100, "gst_rate": 18}])
    saved = data(r)
    check("a quoted line keeps the quotation's price and quantity",
          r.status_code == 200 and (saved["items"][0]["unit_rate"], saved["items"][0]["quantity"]) == (700, 3), r.text[:200])
    check("an added product can be changed with it", saved.get("grand_total") == 2832, str(saved.get("grand_total")))

    r = edit(a_id, items=one, ship_to="", ship_parts={"line1": "Plot 7", "city": "Noida", "state": "Uttar Pradesh",
                                                     "pincode": "201301", "country": "India"})
    check("the order can go to another address", r.status_code == 200 and data(r)["ship_to"].startswith("Plot 7"), r.text[:200])

    api("post", f"/purchase-orders/{a_id}/action", buyer, json={"action": "SUBMIT"})
    r = edit(a_id, items=one)
    check("once sent for approval it cannot be edited", r.status_code == 409 and "draft" in r.text, f"{r.status_code} {r.text[:160]}")
    check("nor opened on the form", api("get", f"/purchase-orders/{a_id}/form", buyer).status_code == 409)

    print("\nEditing part of a quotation, with transport paid separately")
    r = api("post", "/procurement/requisitions", buyer, json={
        "purchase_type": "STOCK", "priority": "NORMAL", "required_by": in_week, "company_id": company["id"],
        "department_id": department, "delivery_location": "Noida Store", "delivery_address": "Noida 201301",
        "purpose": f"Split PR {TAG}",
        "items": [{"product_name": "Wall mount", "uom": "Nos", "quantity": 10}]})
    split_pr = data(r)
    extra_prs.append(split_pr.get("id"))
    mount = split_pr["items"][0]["id"]
    quote = data(api("post", "/vendor-quotations", buyer, json={
        "requisition_id": split_pr["id"], "vendor_id": quoting_vendor, "quotation_date": date.today().isoformat(),
        "valid_until": in_week, "attachments": [attachment(buyer)],
        "items": [{"requisition_item_id": mount, "quantity": 10, "unit_rate": 100, "gst_rate": 18}]}))
    r = api("post", "/purchase-orders", buyer, json={
        "quotation_id": quote["id"], "quantities": {str(mount): 4}, "transport_included": False, "transport_charge": 500,
        "payment_term_type": "ADVANCE_100", "payment_mode": "BANK_TRANSFER"})
    split = data(r)
    pos.append(split.get("id") if r.status_code == 200 else None)
    check("an order for 4 of the 10 quoted, transport extra", r.status_code == 200 and split["grand_total"] == 972, r.text[:200])
    held = data(api("get", f"/purchase-orders/{split['id']}/form", buyer))["prefill"]["quotations"]
    check("the form shows this order's share", held and held[0]["lines"][str(mount)]["quantity"] == 4, str(held)[:200])
    extra_file = attachment(buyer)
    r = edit(split["id"], vendor_id=quoting_vendor, attachments=[extra_file],
             items=[{"requisition_item_id": mount, "quantity": 10, "unit_rate": 100, "gst_rate": 18}])
    saved = data(r)
    check("a file added to it is kept beside the vendor's quotation",
          [f["key"] for f in saved.get("attachments") or []] == [quote["attachments"][0]["key"], extra_file["key"]],
          str(saved.get("attachments"))[:200])
    check("saving it keeps the share and the transport charge", r.status_code == 200
          and (saved["items"][0]["quantity"], saved["grand_total"], saved["transport_charge"]) == (4, 972, 500), r.text[:200])

    api("post", "/vendor-quotations", buyer, json={
        "requisition_id": split_pr["id"], "vendor_id": other_vendor, "quotation_date": date.today().isoformat(),
        "valid_until": in_week, "attachments": [attachment(buyer)],
        "items": [{"requisition_item_id": mount, "quantity": 8, "unit_rate": 90, "gst_rate": 18}]})
    r = edit(split["id"], vendor_id=other_vendor,
             items=[{"requisition_item_id": mount, "quantity": 8, "unit_rate": 90, "gst_rate": 18}])
    saved = data(r)
    check("another vendor's quotation brings its own quantity, not the old one", r.status_code == 200
          and (saved["items"][0]["quantity"], saved["items"][0]["unit_rate"]) == (8, 90), r.text[:200])
finally:
    with SessionLocal() as session:
        prs = [r[0] for r in session.execute(text("select requisition_id from purchase_order where id = any(:p)"),
                                             {"p": [p for p in pos if p] or [-1]})]
        prs = list({*prs, *[p for p in extra_prs if p]})
        q = lambda sql, **p: session.execute(text(sql), p)  # noqa: E731
        q("delete from procurement_activity where requisition_id = any(:r) or (entity_type = 'purchase_order' and entity_id = any(:p))",
          r=prs or [-1], p=[p for p in pos if p] or [-1])
        q("delete from notifications where module ilike 'purchase%' and entity_id = any(:p)", p=[p for p in pos if p] or [-1])
        q("delete from purchase_order where id = any(:p)", p=[p for p in pos if p] or [-1])
        q("delete from vendor_quotation where requisition_id = any(:r)", r=prs or [-1])
        q("delete from purchase_requisition where id = any(:r)", r=prs or [-1])
        q("delete from vendor where id = any(:v)", v=vendors)
        for table in ("notifications", "user_roles", "user_companies"):
            q(f"delete from {table} where user_id = cast(:u as uuid)", u=buyer_id)
        q("delete from users where id = cast(:u as uuid)", u=buyer_id)
        session.commit()
    InventoryService.items_col.delete_many({"dpo_test_tag": TAG})

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
