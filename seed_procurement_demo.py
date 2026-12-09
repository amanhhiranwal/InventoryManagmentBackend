"""A procurement demo to show the team, kept until it is removed.

Creates a small, clearly labelled cast and walks real requisitions and
purchase orders to different stages, through the API - so everything is
made exactly as the screens would make it:

  People (all "(Demo)", in their own "Demo Department", on mailinator):
    Ravi Employee      Employee         raises requisitions
    Meera Manager      Employee         Ravi's reporting manager
    Sunil Head         Employee         heads the Demo Department
    Priya Finance      Finance          the Finance approval step
    Arvind Director    Director         the Director approval step
    Kiran Buyer        Procurement      works the procurement desk
    Neha Procurement   Procurement Head approves vendors, keeps the matrix
    Anita Accounts     Accounts         approves and pays instalments
    Vikram Founder     Founder          the Founder step, above the top band

  Three approved demo vendors, and five requisitions, one at each stage:
    1. a draft Ravi has not sent yet
    2. sent, waiting on Meera (Waiting on me)
    3. approved, on the desk with quotations from two vendors to compare
    4. a purchase order in its approval chain - Meera signed, Sunil next
    5. an approved purchase order whose advance is with Accounts

The sign-in password for every demo person is TEAM_PASSWORD in
seed_sales_team.py.

Run once; a second run sees the demo already there and stops. To start
again, remove it and run it afresh:

    docker exec -w /app backend_app python seed_procurement_demo.py
    docker exec -w /app backend_app python seed_procurement_demo.py --remove

Then, for one order through every step to stock (requisition, PO, approvals,
advance paid, sent, acknowledged, Stock In with QC, Stock Out by vendor
return and a damage write-off), with Suresh Store (Demo) as storekeeper:

    docker exec -w /app backend_app python seed_procurement_demo.py --full-flow

Note: the Finance and Director steps go to everyone holding those roles,
so while the demo people exist they receive the Finance and Director
approvals of real purchase orders too. Remove the demo before going live.
"""

import argparse
import sys
from datetime import date, timedelta
from io import BytesIO

import requests

from seed_sales_team import BASE, TEAM_PASSWORD, api, login, rows

ADMIN = ("superadmin@mailinator.com", "password123")
DEPARTMENT = "Demo Department"
TAG = "[Demo]"
IN_TEN_DAYS = (date.today() + timedelta(days=10)).isoformat()

#: key: (first name, last name, role, reports to key, employee id)
CAST = {
    # Listed top down: each person's manager is created before them.
    # Reporting line: Ravi -> Meera -> Sunil -> Priya (Finance) -> Vikram
    # (Founder), so a PO's Finance and Founder steps each go to one person.
    "founder": ("Vikram", "Founder (Demo)", "Founder", None, "DEMO-010"),
    "finance": ("Priya", "Finance (Demo)", "Finance", "founder", "DEMO-004"),
    "head": ("Sunil", "Head (Demo)", "Employee", "finance", "DEMO-001"),
    "manager": ("Meera", "Manager (Demo)", "Employee", "head", "DEMO-002"),
    "employee": ("Ravi", "Employee (Demo)", "Employee", "manager", "DEMO-003"),
    "director": ("Arvind", "Director (Demo)", "Director", None, "DEMO-005"),
    "buyer": ("Kiran", "Buyer (Demo)", "Procurement", None, "DEMO-006"),
    "proc_head": ("Neha", "Procurement (Demo)", "Procurement Head", None, "DEMO-007"),
    "accounts": ("Anita", "Accounts (Demo)", "Accounts", None, "DEMO-008"),
}


def email(key: str) -> str:
    return f"demo.{key.replace('_', '.')}@mailinator.com"


def must(response, what: str) -> dict:
    """The response's data, or stop and say what failed - never carry on
    building a demo on a step that did not happen."""
    if response.status_code >= 400:
        raise SystemExit(f"Stopped at '{what}': {response.status_code} {response.text[:300]}")
    body = response.json()
    return body.get("data", body) if isinstance(body, dict) else body


def upload(token, name):
    content = b"%PDF-1.4\n% demo document\n%%EOF\n"
    r = requests.post(f"{BASE}/attachments", headers={"Authorization": f"Bearer {token}"},
                      files={"file": (name, BytesIO(content), "application/pdf")}, timeout=30)
    body = must(r, f"upload {name}")
    return {"key": body["key"], "name": name, "size": len(content), "type": "application/pdf"}


def settle(user_id):
    """Past the first-login password change, so the demo can sign straight in."""
    from app.database.postgres import SessionLocal
    from app.models.user import User

    with SessionLocal() as db:
        user = db.query(User).filter(User.id == user_id).first()
        user.must_change_password = False
        db.commit()


def give_accounts_payments(db) -> bool:
    """Accounts approve and pay purchase-order instalments; the role was
    never given the permission that does it (purchase_order.pay)."""
    from app.models.permission import Permission
    from app.models.role import Role
    from app.models.role_permission import RolePermission

    role = db.query(Role).filter(Role.role_name == "Accounts").first()
    perm = db.query(Permission).filter(Permission.permission_name == "purchase_order.pay").first()
    if role is None:
        raise SystemExit("There is no Accounts role.")
    if perm is None:
        perm = Permission(permission_name="purchase_order.pay", module="purchase_order")
        db.add(perm)
        db.flush()
    if db.query(RolePermission).filter_by(role_id=role.id, permission_id=perm.id).first():
        return False
    db.add(RolePermission(role_id=role.id, permission_id=perm.id))
    db.commit()
    return True


def build():
    from app.database.postgres import SessionLocal

    admin = login(*ADMIN)

    if any(u.get("email") == email("employee") for u in rows(api("get", "/users/", admin))):
        print("The demo is already there. Remove it first (--remove) to build it afresh.")
        return 0

    with SessionLocal() as db:
        if give_accounts_payments(db):
            print("Accounts role given purchase_order.pay (approve and pay instalments)")

    roles = {r["role_name"]: r["id"] for r in rows(api("get", "/rbac/roles", admin))}
    missing = {c[2] for c in CAST.values()} - roles.keys()
    if missing:
        raise SystemExit(f"Run seed_departments_and_roles.py first - missing roles: {', '.join(sorted(missing))}")

    companies = rows(api("get", "/companies/", admin, params={"size": 200}))
    company = next((c for c in companies if "synergy global" in c["company_name"].lower()), companies[0])

    dept = must(api("post", "/departments", admin, json={"name": DEPARTMENT, "code": "DEMO"}), "demo department")
    print(f"Department: {DEPARTMENT}")

    ids, tokens = {}, {}
    for key, (first, last, role, boss, code) in CAST.items():
        user = must(api("post", "/users/", admin, json={
            "first_name": first, "last_name": last, "email": email(key), "password": TEAM_PASSWORD,
            "phone_number": "9000000099", "employee_id": code, "role_ids": [roles[role]],
            "company_ids": [company["id"]], "reports_to_id": ids.get(boss) if boss else None,
            "department_id": dept["id"],
        }), f"user {first}")
        ids[key] = user["id"]
        settle(user["id"])
        tokens[key] = login(email(key), TEAM_PASSWORD)
        print(f"  {first} {last:22s} {role:18s} {email(key)}")

    must(api("put", f"/departments/{dept['id']}", admin,
             json={"name": DEPARTMENT, "code": "DEMO", "head_user_id": ids["head"]}), "department head")

    ravi, meera, sunil = tokens["employee"], tokens["manager"], tokens["head"]
    kiran, neha, anita = tokens["buyer"], tokens["proc_head"], tokens["accounts"]

    print("Vendors:")
    vendors = []
    for n, (name, city) in enumerate([("Office Hub Supplies", "Noida"), ("TechWorld Distributors", "Delhi"),
                                      ("PrintPro Solutions", "Gurugram")]):
        docs = {kind: upload(kiran, f"{kind}.pdf") for kind in ("gst", "pan", "bank")}
        v = must(api("post", "/vendors", kiran, json={
            "name": f"{name} (Demo)", "vendor_type": "Distributor", "contact_person": "Sales Desk",
            "mobile": f"98765432{10 + n}", "email": f"demo.vendor{n + 1}@mailinator.com", "city": city,
            "state": "Delhi" if city == "Delhi" else "Uttar Pradesh" if city == "Noida" else "Haryana",
            "pin_code": "110001", "payment_terms": "30 days", "documents": docs,
        }), f"vendor {name}")
        must(api("post", f"/vendors/{v['id']}/action", neha, json={"action": "VERIFY"}), "verify vendor")
        must(api("post", f"/vendors/{v['id']}/action", neha, json={"action": "APPROVE"}), "approve vendor")
        vendors.append(v["id"])
        print(f"  {name} (Demo) - approved by Neha")

    def raise_pr(what, lines, submit):
        return must(api("post", "/purchase-requisitions", ravi, json={
            "purchase_type": "STOCK", "priority": "NORMAL", "required_by": IN_TEN_DAYS,
            "delivery_location": "Noida office", "delivery_address": "B-66 Sector 65, Noida 201301",
            "purpose": f"{TAG} {what}",
            "items": lines, "submit": submit,
        }), f"requisition {what}")

    def approve_pr(pr):
        return must(api("post", f"/purchase-requisitions/{pr['id']}/decision", meera,
                        json={"decision": "APPROVE", "remarks": "Needed - go ahead.", "budget_code": "OPEX-DEMO",
                              "budget_available": 500000, "budgeted": True}), "manager approves")

    def quote(pr, vendor, rates):
        items = [{"requisition_item_id": i["id"], "quantity": i["quantity"], "unit_rate": rates[n], "gst_rate": 18,
                  "delivery_days": 5} for n, i in enumerate(pr["items"])]
        return must(api("post", "/vendor-quotations", kiran, json={
            "requisition_id": pr["id"], "vendor_id": vendor, "vendor_reference": f"DEMO-Q-{pr['id']}-{vendor}",
            "quotation_date": date.today().isoformat(), "valid_until": IN_TEN_DAYS, "delivery_days": 5,
            "payment_terms": "30 days", "attachments": [upload(kiran, "quotation.pdf")], "items": items,
        }), "quotation")

    def to_desk(pr, rates_by_vendor):
        pr = approve_pr(pr)
        must(api("post", f"/procurement/requisitions/{pr['id']}/assign", kiran, json={"user_id": ids["buyer"]}),
             "assign to Kiran")
        ws = must(api("post", f"/procurement/requisitions/{pr['id']}/collection", kiran, json={
            "item_vendors": {str(i["id"]): vendors[: len(rates_by_vendor)] for i in pr["items"]},
            "notes": "Asked our usual vendors.",
        }), "request quotations")
        return ws, [quote(ws, vendors[n], rates) for n, rates in enumerate(rates_by_vendor)]

    print("Requisitions:")
    raise_pr("Whiteboard markers for the training room",
             [{"product_name": "Whiteboard marker set", "category": "Stationery", "uom": "Box", "quantity": 10}],
             submit=False)
    print("  1. Whiteboard markers - a draft Ravi has not sent")

    raise_pr("Ergonomic chairs for new joiners",
             [{"product_name": "Ergonomic office chair", "category": "Furniture", "uom": "Nos", "quantity": 6}],
             submit=True)
    print("  2. Office chairs - sent, waiting on Meera")

    pr = raise_pr("Laptops for the new developers",
                  [{"product_name": "Laptop 16GB / 512GB", "category": "IT", "brand": "Dell", "uom": "Nos", "quantity": 4}],
                  submit=True)
    to_desk(pr, [[62000], [59500]])
    print("  3. Laptops - on the procurement desk with two quotations to compare")

    pr = raise_pr("Projectors for the meeting rooms",
                  [{"product_name": "Full HD projector", "category": "IT", "brand": "Epson", "uom": "Nos", "quantity": 2}],
                  submit=True)
    ws, quotes = to_desk(pr, [[55000], [57000]])
    po = must(api("post", "/purchase-orders", kiran, json={
        "quotation_id": quotes[0]["id"], "requisition_item_ids": [i["id"] for i in ws["items"]],
        "payment_term_type": "CREDIT_100", "credit_days": 30, "payment_mode": "BANK_TRANSFER",
    }), "projector PO")
    must(api("post", f"/purchase-orders/{po['id']}/action", kiran, json={"action": "SUBMIT"}), "submit projector PO")
    must(api("post", f"/purchase-orders/{po['id']}/decision", meera,
             json={"decision": "APPROVE", "remarks": "Agreed."}), "Meera approves the PO")
    print(f"  4. Projectors - {po['po_number']} in approval: Meera signed, waiting on Sunil (then Finance)")

    pr = raise_pr("Toner cartridges for the office printers",
                  [{"product_name": "Laser toner cartridge", "category": "Stationery", "brand": "HP", "uom": "Nos",
                    "quantity": 4}], submit=True)
    ws, quotes = to_desk(pr, [[3500]])
    po = must(api("post", "/purchase-orders", kiran, json={
        "quotation_id": quotes[0]["id"], "requisition_item_ids": [i["id"] for i in ws["items"]],
        "payment_term_type": "ADVANCE_CREDIT", "advance_percent": 50, "credit_days": 30, "payment_mode": "BANK_TRANSFER",
    }), "toner PO")
    must(api("post", f"/purchase-orders/{po['id']}/action", kiran, json={"action": "SUBMIT"}), "submit toner PO")
    po = must(api("post", f"/purchase-orders/{po['id']}/decision", meera,
                  json={"decision": "APPROVE", "remarks": "OK."}), "Meera approves the toner PO")
    advance = po["payments"][0]
    url = f"/purchase-orders/{po['id']}/payments/{advance['id']}"
    must(api("put", url, kiran, json={"bank_name": "HDFC Bank", "reference": "Advance for toner"}), "advance details")
    must(api("post", f"{url}/action", kiran, json={"action": "SUBMIT"}), "advance to accounts")
    print(f"  5. Toner - {po['po_number']} approved; the advance is with Anita in Accounts")

    print(f"\nDone. Sign in as any demo person with their address above; the password is TEAM_PASSWORD"
          f" in seed_sales_team.py. Remove it all with --remove.")
    _ = anita, sunil
    return 0


#: The full-flow order: a demo product, so its stock never mixes with real stock.
FLOW_SKU = "DEMO-KBM-01"
FLOW_PRODUCT = "Keyboard and mouse set (Demo)"
FLOW_PURPOSE = f"{TAG} Keyboard and mouse sets for the Noida store"


def full_flow():
    """One order through every step, after the demo people exist:

    requisition -> approved -> quotation -> PO -> approved -> advance paid by
    Accounts -> sent -> acknowledged -> Stock In (GRN: 10 received, QC passes
    9 and rejects 1) -> Stock Out (the rejected set goes back to the vendor,
    and one set damaged in the store is written off).
    """

    from sqlalchemy import text

    from app.database.postgres import SessionLocal
    from app.services.inventory_service import InventoryService

    admin = login(*ADMIN)
    with SessionLocal() as db:
        found = dict(db.execute(text("select email, cast(id as text) from users where email like 'demo.%@mailinator.com'")).all())
        if email("employee") not in found:
            raise SystemExit("Build the demo first (run this script with no options), then add the full flow.")
        if db.execute(text("select 1 from purchase_requisition where purpose = :p"), {"p": FLOW_PURPOSE}).first():
            print("The full-flow order is already there. Remove the demo (--remove) to build it afresh.")
            return 0

    tokens = {key: login(email(key), TEAM_PASSWORD) for key in CAST}
    ravi, kiran, anita = tokens["employee"], tokens["buyer"], tokens["accounts"]

    companies = rows(api("get", "/companies/", admin, params={"size": 200}))
    company = next((c for c in companies if "synergy global" in c["company_name"].lower()), companies[0])
    warehouses = [w for w in rows(api("get", "/locations/", admin, params={"company_id": company["id"], "size": 200}))
                  if w.get("location_type") == "WAREHOUSE" and str(w.get("company_id")) == str(company["id"])]
    if not warehouses:
        raise SystemExit(f"{company['company_name']} has no warehouse to receive the goods into.")
    store = warehouses[0]

    if not InventoryService.items_col.find_one({"attributes.model_number": FLOW_SKU}):
        InventoryService.items_col.insert_one({
            "name": FLOW_PRODUCT, "serial_number": "", "product_type_code": "DEMO", "category": "Hardware Solutions",
            "company_id": str(company["id"]), "procurement_demo": True,
            "attributes": {"model_number": FLOW_SKU, "specification": "Wireless keyboard and mouse", "unit": "Nos", "instock": 0},
        })
    print(f"Product: {FLOW_PRODUCT} ({FLOW_SKU}), received at {store['location_name']}")

    pr = must(api("post", "/purchase-requisitions", ravi, json={
        "purchase_type": "STOCK", "priority": "NORMAL", "required_by": IN_TEN_DAYS,
        "delivery_location": store["location_name"], "delivery_address": store["location_name"],
        "purpose": FLOW_PURPOSE, "submit": True,
        "items": [{"product_name": FLOW_PRODUCT, "sku": FLOW_SKU, "category": "IT", "uom": "Nos", "quantity": 10}],
    }), "requisition")
    pr = must(api("post", f"/purchase-requisitions/{pr['id']}/decision", tokens["manager"], json={
        "decision": "APPROVE", "remarks": "Needed for stock.", "budget_code": "OPEX-DEMO",
        "budget_available": 500000, "budgeted": True,
    }), "manager approves the requisition")
    print(f"  1. {pr['pr_number']} raised by Ravi, approved by Meera")

    vendor = next(v for v in rows(api("get", "/vendors", kiran, params={"size": 50})) if v["name"] == "Office Hub Supplies (Demo)")
    kiran_id = found[email("buyer")]
    must(api("post", f"/procurement/requisitions/{pr['id']}/assign", kiran, json={"user_id": kiran_id}), "assign to Kiran")
    ws = must(api("post", f"/procurement/requisitions/{pr['id']}/collection", kiran, json={
        "item_vendors": {str(i["id"]): [vendor["id"]] for i in pr["items"]}, "notes": "Asked Office Hub.",
    }), "request quotation")
    quote = must(api("post", "/vendor-quotations", kiran, json={
        "requisition_id": pr["id"], "vendor_id": vendor["id"], "vendor_reference": f"DEMO-Q-{pr['id']}",
        "quotation_date": date.today().isoformat(), "valid_until": IN_TEN_DAYS, "delivery_days": 5,
        "payment_terms": "50% advance", "attachments": [upload(kiran, "quotation.pdf")],
        "items": [{"requisition_item_id": i["id"], "quantity": i["quantity"], "unit_rate": 1400, "gst_rate": 18,
                   "delivery_days": 5} for i in ws["items"]],
    }), "quotation")
    print("  2. Kiran collected Office Hub's quotation: 10 sets at Rs 1,400")

    po = must(api("post", "/purchase-orders", kiran, json={
        "quotation_id": quote["id"], "requisition_item_ids": [i["id"] for i in ws["items"]],
        "payment_term_type": "ADVANCE_CREDIT", "advance_percent": 50, "credit_days": 30, "payment_mode": "BANK_TRANSFER",
    }), "PO")
    po = must(api("post", f"/purchase-orders/{po['id']}/action", kiran, json={"action": "SUBMIT"}), "submit PO")
    # Whoever's turn it is approves, however many steps the amount needs.
    approvers = [tokens[k] for k in ("manager", "head", "finance", "director")]
    while po["status"] == "PENDING_APPROVAL":
        turn = next((t for t in approvers if api("get", f"/purchase-orders/{po['id']}", t).json()["data"].get("can_decide")), None)
        if turn is None:
            raise SystemExit(f"{po['po_number']} is waiting on someone outside the demo: {po.get('waiting_on')}")
        po = must(api("post", f"/purchase-orders/{po['id']}/decision", turn, json={"decision": "APPROVE", "remarks": "Approved."}),
                  "approve PO")
    print(f"  3. {po['po_number']} raised, sent for approval and approved")

    advance = po["payments"][0]
    url = f"/purchase-orders/{po['id']}/payments/{advance['id']}"
    must(api("put", url, kiran, json={"bank_name": "HDFC Bank", "reference": "Advance for keyboard sets"}), "advance details")
    must(api("post", f"{url}/action", kiran, json={"action": "SUBMIT"}), "advance to accounts")
    must(api("post", f"{url}/action", anita, json={"action": "APPROVE"}), "accounts approve the advance")
    must(api("post", f"{url}/action", anita, json={"action": "MARK_PAID", "remarks": "UTR DEMO0001"}), "accounts pay the advance")
    print("  4. Advance submitted by Kiran, approved and paid by Anita in Accounts")

    must(api("post", f"/purchase-orders/{po['id']}/action", kiran, json={"action": "SEND"}), "send PO")
    po = must(api("post", f"/purchase-orders/{po['id']}/action", kiran, json={"action": "ACKNOWLEDGE"}), "vendor acknowledges")
    print("  5. PO sent to Office Hub, who acknowledged it")

    stock_in_and_out(admin, company, store, po)

    print("\nDone. The balance instalment stays scheduled on the Payment Calendar.")
    return 0


#: The demo's storekeeper, in a role only the demo uses: stock documents are
#: prepared by one person and approved by another (here the super admin).
STORE_ROLE = "Store (Demo)"
STORE_PERMISSIONS = ("grn.read", "grn.create", "stock.read", "vendor_return.create", "stock.adjust.create")


def storekeeper(admin, company, store) -> str:
    import uuid

    from sqlalchemy import text

    from app.database.postgres import SessionLocal

    address = email("store")
    with SessionLocal() as db:
        uid = db.execute(text("select cast(id as text) from users where email = :e"), {"e": address}).scalar()
    if uid is None:
        uid = must(api("post", "/users/", admin, json={
            "first_name": "Suresh", "last_name": "Store (Demo)", "email": address, "password": TEAM_PASSWORD,
            "phone_number": "9000000099", "employee_id": "DEMO-009", "role_ids": [], "company_ids": [company["id"]],
        }), "storekeeper")["id"]
    with SessionLocal() as db:
        rid = db.execute(text("select cast(id as text) from roles where role_name = :n"), {"n": STORE_ROLE}).scalar()
        if rid is None:
            rid = str(uuid.uuid4())
            db.execute(text("insert into roles (id, role_name, description, created_at, updated_at)"
                            " values (:i, :n, 'procurement demo storekeeper', now(), now())"), {"i": rid, "n": STORE_ROLE})
            for name in STORE_PERMISSIONS:
                db.execute(text("insert into role_permissions (id, role_id, permission_id, created_at, updated_at)"
                                " select :i, :r, id, now(), now() from permissions where permission_name = :p"),
                           {"i": str(uuid.uuid4()), "r": rid, "p": name})
        db.commit()
    must(api("put", f"/users/{uid}/role", admin, json={"role_ids": [rid], "company_ids": [company["id"]],
                                                       "warehouse_ids": [store["id"]]}), "storekeeper's role")
    settle(uid)
    return login(address, TEAM_PASSWORD)


def stock_in_and_out(admin, company, store, po):
    """Suresh records the goods and the stock going out; the super admin
    posts and approves. Picks up where an earlier run stopped."""

    suresh = storekeeper(admin, company, store)
    item = po["items"][0]
    grns = rows(api("get", "/grn/", admin, params={"search": po["po_number"], "size": 10}))
    grn = must(api("get", f"/grn/{grns[0]['id']}", admin), "GRN") if grns else None
    if grn is None:
        grn = must(api("post", "/grn/", suresh, json={
            "warehouse_id": store["id"], "receipt_type": "PURCHASE", "purchase_order_id": po["id"],
            "delivery_note_no": "DN-DEMO-101", "delivery_note_date": date.today().isoformat(),
            "transport_remarks": "Delivered by the vendor's van",
            "lines": [{"po_item_id": item["id"], "sku": FLOW_SKU, "qty_received": 10}],
        }), "GRN draft")
        must(api("post", f"/grn/{grn['id']}/submit", suresh), "submit GRN")
        must(api("post", f"/grn/{grn['id']}/receive", admin), "post GRN into quarantine")
        grn = must(api("post", f"/grn/{grn['id']}/inspect", admin, json={"lines": [{
            "line_id": grn["lines"][0]["id"], "qty_accepted": 9, "qty_rejected": 1, "remarks": "One set with stuck keys.",
        }]}), "quality check")
    print(f"  6. Stock In: GRN {grn['grn_number']} - 10 received by Suresh, QC passed 9 into stock and rejected 1")

    def document(path, body, what):
        mine = [d for d in rows(api("get", f"/stock/{path}", admin, params={"warehouse_id": store["id"], "size": 50}))
                if any(line.get("sku") == FLOW_SKU for line in d.get("lines") or [])]
        doc = mine[0] if mine else must(api("post", f"/stock/{path}", suresh, json=body), what)
        if doc["status"] == "DRAFT":
            doc = must(api("post", f"/stock/{path}/{doc['id']}/submit", suresh), f"submit {what}")
        if doc["status"] != "POSTED":
            doc = must(api("post", f"/stock/{path}/{doc['id']}/approve", admin), f"approve {what}")
        return doc

    ret = document("vendor-returns", {
        "warehouse_id": store["id"], "grn_id": grn["id"], "reason": "Stuck keys - returned for replacement",
        "lines": [{"grn_line_id": grn["lines"][0]["id"], "quantity": 1, "stock_status": "REJECTED"}],
    }, "vendor return")
    adj = document("adjustments", {
        "warehouse_id": store["id"], "direction": "OUT", "reason_code": "DAMAGE", "reason": "Dropped while shelving",
        "lines": [{"sku": FLOW_SKU, "quantity": 1}],
    }, "damage write-off")
    print(f"  7. Stock Out: {ret.get('doc_number')} returned the rejected set to Office Hub;"
          f" {adj.get('doc_number')} wrote off one damaged set. 8 sets are in stock.")


def remove():
    """Everything the demo made, in the order the links between them need."""
    from sqlalchemy import text

    from app.database.mongodb import sync_mongo_db  # noqa: F401 - nothing in Mongo, kept for symmetry
    from app.database.postgres import SessionLocal

    with SessionLocal() as db:
        q = lambda sql, **p: db.execute(text(sql), p)  # noqa: E731
        prs = [r[0] for r in q("select id from purchase_requisition where purpose like :t", t=f"{TAG}%")]
        pos = [r[0] for r in q("select id from purchase_order where requisition_id = any(:p)", p=prs or [-1])]

        # The full flow's stock: only the demo SKU, so no real stock is touched.
        grns = [r[0] for r in q("select id from goods_receipt where purchase_order_id = any(:o)", o=pos or [-1])]
        docs = [r[0] for r in q("select distinct document_id from stock_document_line where sku = :s", s=FLOW_SKU)]
        docs += [r[0] for r in q("select id from stock_document where grn_id = any(:g)", g=grns or [-1])]
        print(f"Removing {len(grns)} GRNs and {len(set(docs))} stock documents of {FLOW_SKU}")
        for table in ("inventory_ledger", "stock_balance", "stock_serial"):
            q(f"delete from {table} where sku = :s", s=FLOW_SKU)
        q("delete from stock_document_line where document_id = any(:d)", d=list(set(docs)) or [-1])
        q("delete from stock_document where id = any(:d)", d=list(set(docs)) or [-1])
        q("delete from goods_receipt_line where grn_id = any(:g)", g=grns or [-1])
        q("delete from goods_receipt where id = any(:g)", g=grns or [-1])
        vendors = [r[0] for r in q("select id from vendor where name like '%(Demo)'")]
        users = [str(r[0]) for r in q("select id from users where email like 'demo.%@mailinator.com'")]
        print(f"Removing {len(prs)} requisitions, {len(pos)} purchase orders, {len(vendors)} vendors, {len(users)} people")

        p, o, v = prs or [-1], pos or [-1], vendors or [-1]
        q("delete from procurement_activity where requisition_id = any(:p)"
          " or (entity_type = 'purchase_order' and entity_id = any(:o))"
          " or (entity_type = 'vendor' and entity_id = any(:v))", p=p, o=o, v=v)
        q("delete from notifications where module ilike 'procurement%' and entity_id = any(:p)", p=p)
        q("delete from notifications where module ilike 'purchase%' and entity_id = any(:o)", o=o)
        # A PO points at its selection and quotation, which point at the PR.
        q("delete from purchase_order where id = any(:o)", o=o)
        q("delete from vendor_selection where requisition_id = any(:p)", p=p)
        q("delete from quotation_comparison where requisition_id = any(:p)", p=p)
        q("delete from vendor_quotation where requisition_id = any(:p)", p=p)
        q("delete from purchase_requisition where id = any(:p)", p=p)
        q("delete from vendor where id = any(:v)", v=v)
        u = users or ["00000000-0000-0000-0000-000000000000"]
        q("delete from notifications where user_id = any(cast(:u as uuid[]))", u=u)
        q("update department set head_user_id = null where head_user_id = any(cast(:u as uuid[]))", u=u)
        q("update users set reports_to_id = null where reports_to_id = any(cast(:u as uuid[]))", u=u)
        q("delete from user_roles where user_id = any(cast(:u as uuid[]))", u=u)
        q("delete from user_companies where user_id = any(cast(:u as uuid[]))", u=u)
        q("delete from users where id = any(cast(:u as uuid[]))", u=u)
        q("delete from department where name = :d", d=DEPARTMENT)
        q("delete from role_permissions where role_id in (select id from roles where role_name = :n)", n=STORE_ROLE)
        q("delete from roles where role_name = :n", n=STORE_ROLE)
        db.commit()

    from app.services.inventory_service import InventoryService

    InventoryService.items_col.delete_many({"attributes.model_number": FLOW_SKU, "procurement_demo": True})
    print("Demo removed. (Accounts keeps purchase_order.pay - it is theirs, not the demo's.)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true", help="delete everything the demo made")
    parser.add_argument("--full-flow", action="store_true",
                        help="add one order through PO, payment, Stock In and Stock Out")
    args = parser.parse_args()
    sys.exit(remove() if args.remove else full_flow() if args.full_flow else build())
