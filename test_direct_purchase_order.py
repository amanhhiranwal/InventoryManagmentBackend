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
vendors, pos = [], []

with SessionLocal() as session:
    for status in ("APPROVED", "DRAFT"):
        v = Vendor(vendor_code=f"VD{status[0]}{TAG}", name=f"Direct PO Vendor {status} {TAG}",
                   address="Okhla Phase 2", city="New Delhi", state="Delhi", pin_code="110020", status=status)
        session.add(v)
        session.flush()
        vendors.append(v.id)
    session.commit()
good_vendor, draft_vendor = vendors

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
    ]
    for name, token, payload, code, word in cases:
        r = api("post", "/purchase-orders/direct", token, json=payload)
        check(f"refused: {name}", r.status_code == code and (word is None or word.lower() in r.text.lower()),
              f"{r.status_code} {r.text[:160]}")
    check("and not one refusal left a requisition behind", prs_now() == before, f"{before} -> {prs_now()}")

    print("\nA direct PO")
    r = api("post", "/purchase-orders/direct", buyer, json=body())
    po = data(r)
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
    check("behind it, an approved requisition with its PO raised", pr_status.startswith("APPROVED/"), pr_status)
    check("and the vendor's quotation, selected",
          scalar("select status from vendor_quotation where id = :i", i=po["quotation_id"]) == "SELECTED")
    check("the company is the requisition's cost centre",
          scalar("select cast(company_id as text) from purchase_requisition where id = :i", i=po["requisition_id"]) == company["id"])

    print("\nThe normal chain from here")
    r = api("post", f"/purchase-orders/{po['id']}/action", buyer, json={"action": "SUBMIT"})
    check("submitted for approval by amount", r.status_code == 200 and data(r)["status"] == "PENDING_APPROVAL", r.text[:200])
    with SessionLocal() as session:
        session.execute(text("update purchase_order set status = 'APPROVED' where id = :i"), {"i": po["id"]})
        session.commit()
    r = api("get", "/grn/purchase-orders", admin, params={"warehouse_id": warehouse["id"], "search": po["po_number"]})
    check("once approved, the company's warehouse can receive against it",
          r.status_code == 200 and [p["id"] for p in data(r)] == [po["id"]], r.text[:200])
    if company["id"] in other_company_ids:
        others = [c for c in meta["companies"] if c["id"] != company["id"] and c["warehouses"]]
        if others:
            r = api("get", "/grn/purchase-orders", admin, params={"warehouse_id": others[0]["warehouses"][0]["id"],
                                                                 "search": po["po_number"]})
            check("and no other company's warehouse can", r.status_code == 200 and data(r) == [], r.text[:200])
finally:
    with SessionLocal() as session:
        prs = [r[0] for r in session.execute(text("select requisition_id from purchase_order where id = any(:p)"),
                                             {"p": [p for p in pos if p] or [-1]})]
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
