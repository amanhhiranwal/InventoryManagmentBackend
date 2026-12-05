"""Stock adjustments and vendor returns, end to end through the API.

  * an adjustment needs a reason code; out-adjustments cannot take more
    than is on hand; the requester cannot approve their own; above the
    finance limit an approver without Finance's tick is refused;
  * posting writes STOCK_ADJUSTMENT_IN / _OUT once, and moves the balance;
  * a vendor return is against a posted GRN of the same warehouse, takes
    rejected / damaged / accepted goods only up to what that GRN received
    in that state, cannot be claimed twice by two returns, and posts
    VENDOR_RETURN out of the right status once;
  * another company's warehouse is not found.

    docker exec -w /app backend_app python test_adjustments_returns.py
"""

import sys
import threading
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import text

from app.core.stock import OPENING_BALANCE, UNRESTRICTED
from app.database.postgres import SessionLocal
from app.services.inventory_service import InventoryService
from app.services.stock import posting
from seed_sales_team import ADMIN_EMAIL, ADMIN_PASSWORD, TEAM_PASSWORD, api, login

TAG = uuid.uuid4().hex[:6].upper()
passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def data(response):
    body = response.json()
    return body.get("data", body) if isinstance(body, dict) else body


def ok(response):
    return response.status_code == 200


def sql(statement, **params):
    session = SessionLocal()
    try:
        result = session.execute(text(statement), params)
        session.commit()
        return result
    finally:
        session.close()


def scalar(statement, **params):
    session = SessionLocal()
    try:
        return session.execute(text(statement), params).scalar()
    finally:
        session.close()


admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
company_ids, location_ids, user_ids = [], [], []
SKU = f"ADJ-PANEL-{TAG}"


def company(letter):
    r = api("post", "/companies/", admin, json={
        "company_name": f"Adj Test {letter} {TAG}", "company_code": f"AJ{letter}{TAG}",
        "email": f"adj.{letter.lower()}.{TAG.lower()}@mailinator.com", "phone_number": "9800000071",
        "address_line_1": "Sector 62", "city": "Noida", "state": "Uttar Pradesh", "country": "India", "postal_code": "201301",
    })
    company_ids.append(data(r)["id"])
    return data(r)["id"]


def warehouse(company_id, code):
    r = api("post", "/locations/", admin, json={"company_id": company_id, "location_name": f"WH {code}", "location_code": f"{code}{TAG}",
                                                "email": f"adj.wh.{code.lower()}.{TAG.lower()}@mailinator.com", "location_type": "WAREHOUSE"})
    location_ids.append(data(r)["id"])
    return data(r)


def person(label, permissions, company_list, warehouses):
    email = f"adj.{label}.{TAG.lower()}@mailinator.com"
    r = api("post", "/users/", admin, json={
        "first_name": "Adj", "last_name": f"{label} {TAG}", "email": email, "password": TEAM_PASSWORD,
        "employee_id": f"SYN-ADJ-{label}-{TAG}", "phone_number": "9800000072", "role_ids": [], "company_ids": company_list,
    })
    uid = data(r)["id"]
    user_ids.append(uid)
    rid = str(uuid.uuid4())
    sql("insert into roles (id, role_name, description, created_at, updated_at) values (:i, :n, 'adj test', now(), now())",
        i=rid, n=f"Adj Test {label} {TAG}")
    for name in permissions:
        sql("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) "
            "select :i, :r, id, now(), now() from permissions where permission_name = :p", i=str(uuid.uuid4()), r=rid, p=name)
    api("put", f"/users/{uid}/role", admin, json={"role_ids": [rid], "company_ids": company_list, "warehouse_ids": warehouses})
    sql("update users set must_change_password = false where id = :id", id=uid)
    return login(email, TEAM_PASSWORD)


def on_hand(company_id, sku, status="UNRESTRICTED"):
    return float(scalar("select coalesce(sum(qty_on_hand),0) from stock_balance where company_id=:c and sku=:s and stock_status=:t",
                        c=company_id, s=sku, t=status))


def rows(doc_id, movement):
    return scalar("select count(*) from inventory_ledger where source_doc_type='STOCK_DOCUMENT' and source_doc_id=:d and movement_type=:m",
                  d=str(doc_id), m=movement)


try:
    a, b = company("A"), company("B")
    wa, wb = warehouse(a, "AJA"), warehouse(b, "AJB")
    InventoryService.items_col.insert_one({"name": f"Adj Panel {TAG}", "serial_number": "", "product_type_code": "TEST", "category": "Test",
                                           "company_id": a, "attributes": {"model_number": SKU, "specification": "t", "instock": 0},
                                           "adj_test_tag": TAG})
    store = next(x for x in data(api("get", f"/locations/{wa['id']}/bins", admin)) if x["code"] == "STORE")
    session = SessionLocal()
    posting.post(session, posting.Posting(
        source_doc_type="TEST", source_doc_id=f"ADJ-{TAG}", source_doc_number=None, movement_date=date.today(),
        movements=[posting.Movement(company_id=uuid.UUID(a), warehouse_id=uuid.UUID(wa["id"]), bin_id=uuid.UUID(store["id"]), sku=SKU,
                                    stock_status=UNRESTRICTED, quantity=Decimal(10), movement_type=OPENING_BALANCE, source_line_id="1",
                                    unit_cost=Decimal(60000))]))
    session.commit()
    session.close()

    keeper = person("keeper", ["stock.read", "stock.adjust.create", "vendor_return.create"], [a], [wa["id"]])
    manager = person("manager", ["stock.read", "stock.adjust.approve", "vendor_return.approve"], [a], [wa["id"]])
    finance = person("finance", ["stock.read", "stock.adjust.approve", "stock.adjust.finance"], [a], [wa["id"]])

    print("\nAdjustments")
    base = {"warehouse_id": wa["id"], "lines": [{"sku": SKU, "quantity": 1, "unit_cost": 60000}]}
    r = api("post", "/stock/adjustments", keeper, json={**base, "direction": "OUT"})
    check("an adjustment without a reason code is refused", r.status_code == 400 and "why" in r.text, r.text[:120])
    r = api("post", "/stock/adjustments", keeper, json={**base, "direction": "OUT", "reason_code": "DAMAGE", "reason": "Dropped in transit"})
    out = data(r)
    check("a damage write-off is drafted as an out-adjustment", r.status_code == 200 and out["doc_type"] == "ADJUSTMENT_OUT"
          and "-ADJ-" in out["doc_number"], r.text[:140])
    check("a draft moves no stock", on_hand(a, SKU) == 10.0 and rows(out["id"], "STOCK_ADJUSTMENT_OUT") == 0)
    api("post", f"/stock/adjustments/{out['id']}/submit", keeper)
    r = api("post", f"/stock/adjustments/{out['id']}/approve", keeper)
    check("the requester cannot approve (no permission, and not their own)", r.status_code == 403, str(r.status_code))
    results = []

    def approve():
        results.append(api("post", f"/stock/adjustments/{out['id']}/approve", manager).status_code)

    threads = [threading.Thread(target=approve) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("three approvals at once: exactly one posts", sorted(results) == [200, 409, 409], str(results))
    check("one unit written off, once", on_hand(a, SKU) == 9.0 and rows(out["id"], "STOCK_ADJUSTMENT_OUT") == 1)

    r = api("post", "/stock/adjustments", keeper, json={"warehouse_id": wa["id"], "direction": "OUT", "reason_code": "LOSS",
                                                        "lines": [{"sku": SKU, "quantity": 20}]})
    big = data(r)
    api("post", f"/stock/adjustments/{big['id']}/submit", keeper)
    r = api("post", f"/stock/adjustments/{big['id']}/approve", manager)
    check("an out-adjustment cannot take more than is on hand", r.status_code == 409 and "Not enough stock" in r.text, r.text[:140])
    check("and nothing moved", on_hand(a, SKU) == 9.0)

    r = api("post", "/stock/adjustments", keeper, json={"warehouse_id": wa["id"], "direction": "IN", "reason_code": "FOUND",
                                                        "lines": [{"sku": SKU, "quantity": 2, "unit_cost": 60000}]})
    found = data(r)
    api("post", f"/stock/adjustments/{found['id']}/submit", keeper)
    r = api("post", f"/stock/adjustments/{found['id']}/approve", manager)
    check("Rs 1,20,000 found needs Finance: the manager alone is refused", r.status_code == 403 and "finance" in r.text.lower(), r.text[:140])
    r = api("post", f"/stock/adjustments/{found['id']}/approve", finance)
    check("Finance approves it and it posts in", r.status_code == 200 and on_hand(a, SKU) == 11.0
          and rows(found["id"], "STOCK_ADJUSTMENT_IN") == 1, r.text[:140])
    listed = data(api("get", "/stock/adjustments", manager))
    check("the adjustments list shows in and out together", {d["doc_type"] for d in listed} == {"ADJUSTMENT_IN", "ADJUSTMENT_OUT"})

    print("\nVendor returns")
    grn = data(api("post", "/grn/", admin, json={"warehouse_id": wa["id"], "receipt_type": "OTHER", "supplier_name": "Vendor X",
                                                "lines": [{"sku": SKU, "qty_received": 5}]}))
    r = api("post", "/stock/vendor-returns", keeper, json={"warehouse_id": wa["id"], "grn_id": grn["id"],
                                                           "lines": [{"grn_line_id": grn["lines"][0]["id"], "quantity": 1}]})
    check("a GRN that has not been through QC cannot be returned against", r.status_code == 400 and "quality check" in r.text, r.text[:140])
    api("post", f"/grn/{grn['id']}/submit", admin)
    api("post", f"/grn/{grn['id']}/receive", admin)
    api("post", f"/grn/{grn['id']}/inspect", admin, json={"lines": [{"line_id": grn["lines"][0]["id"], "qty_accepted": 2,
                                                                     "qty_rejected": 2, "qty_damaged": 1, "remarks": "Faulty"}]})
    line_id = grn["lines"][0]["id"]
    r = api("post", "/stock/vendor-returns", keeper, json={"warehouse_id": wa["id"], "grn_id": grn["id"],
                                                           "lines": [{"grn_line_id": line_id, "quantity": 3, "stock_status": "REJECTED"}]})
    check("more than the GRN rejected cannot go back", r.status_code == 400 and "only 2" in r.text, r.text[:140])
    r = api("post", "/stock/vendor-returns", keeper, json={"warehouse_id": wa["id"], "grn_id": grn["id"],
                                                           "lines": [{"grn_line_id": line_id, "quantity": 2, "stock_status": "REJECTED"},
                                                                     {"grn_line_id": line_id, "quantity": 1, "stock_status": "BLOCKED"}]})
    ret = data(r)
    check("the rejected and damaged goods are drafted to go back", r.status_code == 200 and ret["doc_type"] == "VENDOR_RETURN", r.text[:140])
    r = api("post", "/stock/vendor-returns", keeper, json={"warehouse_id": wa["id"], "grn_id": grn["id"],
                                                           "lines": [{"grn_line_id": line_id, "quantity": 1, "stock_status": "REJECTED"}]})
    check("a second return cannot claim the same goods", r.status_code == 400 and "only 0" in r.text, r.text[:140])
    api("post", f"/stock/vendor-returns/{ret['id']}/submit", keeper)
    r = api("post", f"/stock/vendor-returns/{ret['id']}/approve", manager)
    check("approved, the goods leave stock as a vendor return", r.status_code == 200 and rows(ret["id"], "VENDOR_RETURN") == 2, r.text[:140])
    check("rejected and blocked are both empty now", on_hand(a, SKU, "REJECTED") == 0 and on_hand(a, SKU, "BLOCKED") == 0)
    check("available stock is untouched by the return", on_hand(a, SKU) == 13.0, str(on_hand(a, SKU)))
    r = api("post", f"/stock/vendor-returns/{ret['id']}/approve", manager)
    check("it cannot be posted twice", r.status_code == 409, str(r.status_code))

    print("\nIssue to a department, from an approved requisition")
    from app.models.procurement import PurchaseOrder as _PO
    from app.models.procurement import PurchaseRequisition as _PR
    from app.models.procurement import PurchaseRequisitionItem as _PRI

    buyer = person("buyer", ["stock.read", "procurement.read", "department_issue.create"], [a], [wa["id"]])
    storeman = person("store", ["stock.read", "department_issue.approve"], [a], [wa["id"]])
    s_pr = SessionLocal()
    pr = _PR(pr_number=f"PR-ADJ-{TAG}", requested_by=uuid.UUID(user_ids[0]), requester_name="Adj Requester",
             department_name="Design", purchase_type="OFFICE", status="APPROVED", company_id=uuid.UUID(a), purpose="Issue test")
    pr.items.append(_PRI(line_no=1, product_name=f"Adj Panel {TAG}", sku=SKU, uom="Nos", quantity=4))
    s_pr.add(pr)
    s_pr.commit()
    pr_id, pr_item = pr.id, pr.items[0].id
    s_pr.close()
    # The Inventory list holds what the ledger holds, as it does while the ledger is off.
    InventoryService.items_col.update_one({"adj_test_tag": TAG, "attributes.model_number": SKU},
                                          {"$set": {"attributes.instock": on_hand(a, SKU)}})
    shelf_before = on_hand(a, SKU)
    list_before = float(InventoryService.items_col.find_one({"adj_test_tag": TAG})["attributes"]["instock"])

    r = api("get", f"/procurement/requisitions/{pr_id}/stock", buyer)
    line = (data(r) or [{}])[0] if r.status_code == 200 else {}
    check("procurement sees the line is in stock, store by store",
          r.status_code == 200 and line.get("sku") == SKU and line.get("available") == shelf_before and line.get("open") == 4
          and [s["warehouse_id"] for s in line.get("stores", [])] == [wa["id"]], r.text[:200])

    issue = {"warehouse_id": wa["id"], "requisition_id": pr_id,
             "lines": [{"sku": SKU, "quantity": 3, "requisition_item_id": pr_item}]}
    r = api("post", "/stock/department-issues", buyer, json={**issue, "lines": [{**issue["lines"][0], "quantity": 5}]})
    check("refused: more than the requisition line needs", r.status_code == 409 and "needs only 4" in r.text, r.text[:150])
    r = api("post", "/stock/department-issues", buyer, json={**issue, "lines": [{"sku": SKU, "quantity": 1}]})
    check("refused: a line not tied to the requisition", r.status_code == 400, r.text[:150])
    r = api("post", "/stock/department-issues", keeper, json=issue)
    check("refused: someone without department_issue.create", r.status_code == 403, str(r.status_code))
    r = api("post", "/stock/department-issues", buyer, json=issue)
    dis = data(r) if ok(r) else {}
    check("procurement drafts the issue of 3 against the requisition", ok(r) and dis.get("doc_type") == "DEPARTMENT_ISSUE"
          and dis.get("requisition_id") == pr_id, r.text[:200])
    r = api("get", f"/procurement/requisitions/{pr_id}/stock", buyer)
    check("the draft holds its 3: only 1 is still open", data(r)[0]["open"] == 1 and data(r)[0]["issued"] == 3, r.text[:200])
    r = api("post", "/stock/department-issues", buyer, json={**issue, "lines": [{**issue["lines"][0], "quantity": 2}]})
    check("refused: a second issue past what is still open", r.status_code == 409 and "needs only 1" in r.text, r.text[:150])
    api("post", f"/stock/department-issues/{dis['id']}/submit", buyer)
    check("refused: the person who asked approves it",
          api("post", f"/stock/department-issues/{dis['id']}/approve", buyer).status_code == 403)
    r = api("post", f"/stock/department-issues/{dis['id']}/approve", storeman)
    check("the store approves: the goods leave the ledger", ok(r) and on_hand(a, SKU) == shelf_before - 3
          and rows(dis["id"], "DEPARTMENT_ISSUE") == 1, r.text[:200])
    list_after = float(InventoryService.items_col.find_one({"adj_test_tag": TAG})["attributes"]["instock"])
    check("and the Inventory list gives them up too", list_after == list_before - 3, f"{list_before} -> {list_after}")
    check("the requisition is not done: 1 is still to be bought or issued",
          scalar("select procurement_status from purchase_requisition where id = :p", p=pr_id) != "COMPLETED")
    r = api("post", "/stock/department-issues", buyer, json={**issue, "lines": [{**issue["lines"][0], "quantity": 1}]})
    last = data(r) if ok(r) else {}
    api("post", f"/stock/department-issues/{last.get('id')}/submit", buyer)
    r = api("post", f"/stock/department-issues/{last.get('id')}/approve", storeman)
    check("the last one issued completes the requisition from stock",
          ok(r) and scalar("select procurement_status from purchase_requisition where id = :p", p=pr_id) == "COMPLETED", r.text[:200])
    r = api("get", "/stock/out/to_departments", admin, params={"search": dis["doc_number"]})
    out_rows = r.json().get("data", [])
    check("Stock Out lists it under Issued to Departments, with the requisition and department",
          r.status_code == 200 and len(out_rows) == 1 and out_rows[0]["pr_number"] == f"PR-ADJ-{TAG}"
          and out_rows[0]["department_name"] == "Design" and out_rows[0]["quantity"] == 3, r.text[:200])

    print("\nStock Out: Returned to Vendors and Written Off")
    r = api("get", "/stock/out/returned", admin, params={"search": ret["doc_number"]})
    returned = r.json().get("data", [])
    check("the return is listed under Returned to Vendors, a row per line",
          r.status_code == 200 and len(returned) == 2 and {x["stock_status"] for x in returned} == {"REJECTED", "BLOCKED"}
          and all(x["status"] == "POSTED" and x["supplier_name"] == "Vendor X" for x in returned), r.text[:200])
    r = api("get", "/stock/out/written_off", admin, params={"search": out["doc_number"]})
    written = r.json().get("data", [])
    check("the damage write-off is listed under Written Off, with its reason",
          r.status_code == 200 and len(written) == 1 and written[0]["reason_code"] == "DAMAGE" and written[0]["quantity"] == 1,
          r.text[:200])
    check("the found stock (an adjustment in) is not under Written Off",
          api("get", "/stock/out/written_off", admin, params={"search": found["doc_number"]}).json().get("total") == 0)
    summary = r.json().get("summary") or {}
    check("the figures count posted write-offs", summary.get("units", 0) >= 1 and summary.get("documents", 0) >= 1
          and summary.get("lines", 0) >= summary.get("documents", 0) and summary.get("top_reason"), str(summary))
    ret_summary = api("get", "/stock/out/returned", admin).json().get("summary") or {}
    check("the return's two lines are counted as lines, in one document",
          ret_summary.get("lines", 0) - ret_summary.get("documents", 0) >= 1, str(ret_summary))
    check("refused: someone without stock_out.read",
          api("get", "/stock/out/returned", keeper).status_code == 403)
    check("refused: an unknown view", api("get", "/stock/out/everything", admin).status_code == 400)
    check("refused: an unknown stage", api("get", "/stock/out/returned", admin, params={"stage": "all"}).status_code == 400)

    print("\nScope")
    r = api("post", "/stock/adjustments", keeper, json={"warehouse_id": wb["id"], "direction": "IN", "reason_code": "FOUND",
                                                        "lines": [{"sku": SKU, "quantity": 1}]})
    check("another company's warehouse is not found", r.status_code == 404, str(r.status_code))
    mismatches = [m for m in data(api("get", "/stock/reconcile", admin)) if m["company_id"] in company_ids]
    check("balances agree with the ledger", mismatches == [], str(mismatches))
finally:
    InventoryService.items_col.delete_many({"adj_test_tag": TAG})
    session = SessionLocal()
    for cid in company_ids:
        for table in ("stock_serial", "inventory_ledger", "stock_balance", "stock_document", "goods_receipt"):
            session.execute(text(f"delete from {table} where company_id = :c"), {"c": cid})
        session.execute(text("delete from document_counter where name like :n"), {"n": f"grn:{cid}:%"})
    # The test requisition, once the issues against it are gone.
    session.execute(text("delete from purchase_requisition_item where requisition_id in "
                         "(select id from purchase_requisition where pr_number = :n)"), {"n": f"PR-ADJ-{TAG}"})
    session.execute(text("delete from purchase_requisition where pr_number = :n"), {"n": f"PR-ADJ-{TAG}"})
    for uid in user_ids:
        held = [r[0] for r in session.execute(text("select role_id from user_roles where user_id = :u"), {"u": uid})]
        for table in ("user_warehouses", "user_roles", "user_companies"):
            session.execute(text(f"delete from {table} where user_id = :u"), {"u": uid})
        session.execute(text("delete from users where id = :u"), {"u": uid})
        for rid in held:
            session.execute(text("delete from role_permissions where role_id = :r"), {"r": rid})
            session.execute(text("delete from roles where id = :r"), {"r": rid})
    for lid in location_ids:
        session.execute(text("delete from locations where id = :l"), {"l": lid})
    for cid in company_ids:
        session.execute(text("delete from user_companies where company_id = :c"), {"c": cid})
        session.execute(text("delete from companies where id = :c"), {"c": cid})
    # Number series (PREFIX-TRF_2026 ...) are named after the company code.
    session.execute(text("delete from document_counter where name like :n"), {"n": f"aj%{TAG.lower()}-%"})
    session.commit()
    session.close()
    print("\nCleaned up.")

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
