"""A lead's product category: a Product Type (Masters > Product Type) of
the person's own companies' products; leads raised before it existed stay
null.

    docker exec -w /app backend_app python test_lead_product_category.py
"""

import sys
import uuid

from sqlalchemy import text

from app.database.postgres import SessionLocal
from app.services.company_scope_service import CompanyScopeService
from app.services.inventory_service import InventoryService
from seed_sales_team import ADMIN_EMAIL, ADMIN_PASSWORD, TEAM_PASSWORD, api, email_for, login

TAG = uuid.uuid4().hex[:6].upper()
passed, failed, created_leads = [], [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


try:
    admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    owner = login(email_for("am_north_1"), TEAM_PASSWORD)
    session = SessionLocal()
    owner_id = session.execute(text("select cast(id as text) from users where email = :e"), {"e": email_for("am_north_1")}).scalar()
    mine = [str(c) for c in CompanyScopeService.assigned_company_ids(owner_id, session)]

    # Two product types: one this company's products are, one only another company's.
    other = session.execute(text("select cast(id as text) from companies where not (cast(id as text) = any(:m)) limit 1"),
                            {"m": mine or ["-"]}).scalar()
    for code, name in ((f"OWN{TAG}", f"Own Cat {TAG}"), (f"OTH{TAG}", f"Other Cat {TAG}")):
        session.execute(text("insert into product_types (id, name, code, category, created_at, updated_at) "
                             "values (:i, :n, :c, 'General', now(), now())"), {"i": str(uuid.uuid4()), "n": name, "c": code})
    session.commit()
    InventoryService.items_col.insert_many([
        {"name": f"Own Panel {TAG}", "product_type_code": f"OWN{TAG}", "company_id": mine[0] if mine else None,
         "serial_number": "", "attributes": {"model_number": f"OWN-{TAG}"}, "lead_cat_test": TAG},
        {"name": f"Other Panel {TAG}", "product_type_code": f"OTH{TAG}", "company_id": other,
         "serial_number": "", "attributes": {"model_number": f"OTH-{TAG}"}, "lead_cat_test": TAG},
    ])

    print("\nThe choices")
    r = api("get", "/leads/product-categories", owner)
    options = r.json().get("data") or []
    check("the sales person sees their own company's product types", f"Own Cat {TAG}" in options, str(options))
    check("and not another company's", f"Other Cat {TAG}" not in options, str(options))
    admin_options = api("get", "/leads/product-categories", admin).json()["data"]
    check("a super admin sees every company's", {f"Own Cat {TAG}", f"Other Cat {TAG}"} <= set(admin_options))
    check("refused without signing in", api("get", "/leads/product-categories", "").status_code in (401, 403))

    print("\nOn a lead")
    base = {"company_name": f"Category School {TAG}", "contact_person": "Admin", "email": f"cat.{TAG}@mailinator.com",
            "phone_number": "9810000000", "state": "Uttar Pradesh", "city": "Noida", "status": "NEW"}
    r = api("post", "/leads", owner, json={**base, "product_category": f"Other Cat {TAG}"})
    check("another company's category is refused", r.status_code == 400 and "not a product category" in r.text, r.text[:140])
    r = api("post", "/leads", owner, json={**base, "product_category": f"Own Cat {TAG}"})
    lead = r.json().get("data") or {}
    if lead.get("id"):
        created_leads.append(lead["id"])
    check("a lead is saved with its product category", r.status_code == 200 and lead.get("product_category") == f"Own Cat {TAG}",
          r.text[:160])
    got = api("get", f"/leads/{lead.get('id')}", owner).json().get("data") or {}
    check("and reads back with it", got.get("product_category") == f"Own Cat {TAG}", str(got.get("product_category")))
    r = api("put", f"/leads/{lead.get('id')}", owner, json={"product_category": f"Other Cat {TAG}"})
    check("an edit to another company's category is refused", r.status_code == 400, r.text[:120])
    r = api("put", f"/leads/{lead.get('id')}", owner, json={"title": "Renamed"})
    check("an edit that leaves it out keeps it", r.json().get("data", {}).get("product_category") == f"Own Cat {TAG}", r.text[:120])
    r = api("put", f"/leads/{lead.get('id')}", admin, json={"product_category": f"Other Cat {TAG}"})
    check("a super admin may set any category", r.status_code == 200, r.text[:120])
    r = api("put", f"/leads/{lead.get('id')}", owner, json={"product_category": f"Other Cat {TAG}", "remarks": "Edited"})
    check("an edit that keeps a category set by someone else is not refused", r.status_code == 200, r.text[:120])
    r = api("put", f"/leads/{lead.get('id')}", owner, json={"product_category": ""})
    check("sent empty, it is cleared", r.json().get("data", {}).get("product_category") is None, r.text[:120])
    r = api("post", "/leads", owner, json={**base, "email": f"cat2.{TAG}@mailinator.com"})
    if r.json().get("data", {}).get("id"):
        created_leads.append(r.json()["data"]["id"])
    check("a lead without one is saved with none", r.status_code == 200 and r.json()["data"].get("product_category") is None,
          r.text[:120])
finally:
    InventoryService.items_col.delete_many({"lead_cat_test": TAG})
    with SessionLocal() as cleanup:
        cleanup.execute(text("delete from product_types where code in (:a, :b)"), {"a": f"OWN{TAG}", "b": f"OTH{TAG}"})
        cleanup.commit()
        if created_leads:
            cleanup.execute(text("delete from sales_lead_activity where lead_id = any(:ids)"), {"ids": created_leads})
            cleanup.execute(text("delete from sales_lead where id = any(:ids)"), {"ids": created_leads})
            cleanup.commit()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
