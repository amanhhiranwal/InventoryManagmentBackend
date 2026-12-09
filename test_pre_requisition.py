"""Pre-requisition to approved purchase requisition, on the server.

An employee raises a request, the reporting manager approves it, procurement
allocates stock (held in the store) and raises the PR for the rest, which is
approved by amount. Also projects, and who may do each step.

Uses a product in stock in this database. Everything happens in one
transaction that is rolled back; nothing is saved and no mail is sent.

    docker exec -w /app -e SMTP_HOST= backend_app python test_pre_requisition.py
"""

import sys
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.database.postgres import engine
from app.models.menu import MenuItem
from app.models.permission import Permission
from app.models.procurement import Department, PurchaseRequisition
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.stock import StockBalance, StockDocument
from app.models.user import User
from app.models.user_company import UserCompany
from app.models.user_role import UserRole
from app.routes import procurement as procurement_routes
from app.services.menu_service import MenuService
from app.services.procurement import desk, masters, purchase_orders, purchase_pdf, purchase_request, requisitions
from app.services.procurement.common import today
from app.services.stock import catalogue_sync
from app.services.stock.documents import StockDocumentService

passed, failed = [], []
tag = uuid.uuid4().hex[:8]
connection = engine.connect()
outer = connection.begin()
db = Session(bind=connection, join_transaction_mode="create_savepoint")
# Issuing stock also updates the Inventory list in MongoDB while the stock
# ledger is off; a test that rolls back must not write there.
catalogue_sync.ledger_off = lambda _db: False


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def refused(call):
    try:
        return None, call()
    except HTTPException as error:
        db.rollback()
        return error.status_code, str(error.detail)


def add(row):
    db.add(row)
    db.commit()
    return row


def person(name, company_id, department=None, manager=None, permissions=()):
    user = add(User(first_name=name, last_name=tag, email=f"{tag}.{name}@mailinator.com".lower(), password="x",
                    employee_id=f"{tag}{name}", phone_number="9800000000", location="Noida",
                    department_id=department.id if department else None,
                    reports_to_id=manager.id if manager else None))
    add(UserCompany(user_id=user.id, company_id=company_id))
    if permissions:
        role = add(Role(role_name=f"{tag} {name}"))
        for key in permissions:
            permission = db.query(Permission).filter(Permission.permission_name == key).first() \
                or add(Permission(permission_name=key, module=key.split(".")[0]))
            add(RolePermission(role_id=role.id, permission_id=permission.id))
        add(UserRole(user_id=user.id, role_id=role.id))
    db.refresh(user)
    return user


def who(user, admin=False):
    return {"user_id": str(user.id), "is_super_admin": admin}


def held(company_id, warehouse_id, sku):
    db.expire_all()
    return float(db.query(func.coalesce(func.sum(StockBalance.qty_reserved), 0)).filter(
        StockBalance.company_id == company_id, StockBalance.warehouse_id == warehouse_id,
        StockBalance.sku == sku).scalar())


try:
    stock = db.execute(text(
        "select b.company_id, b.warehouse_id, b.sku, b.bin_id from stock_balance b "
        "join warehouse_bins w on w.id = b.bin_id and w.code = 'STORE' "
        "where b.stock_status = 'UNRESTRICTED' and b.qty_on_hand - b.qty_reserved >= 5 "
        "order by b.qty_on_hand - b.qty_reserved desc limit 1")).first()
    serials = [r[0] for r in db.execute(text(
        "select serial_no from stock_serial where company_id = :c and warehouse_id = :w and sku = :s "
        "and bin_id = :b and status = 'IN_STOCK' limit 3"),
        {"c": stock.company_id, "w": stock.warehouse_id, "s": stock.sku, "b": stock.bin_id})]
    company_id, warehouse_id, sku = stock.company_id, stock.warehouse_id, stock.sku

    department = add(Department(name=f"{tag} Design", code=f"D{tag}"))
    manager = person("Manager", company_id, department)
    requester = person("Requester", company_id, department, manager)
    boss = person("Boss", company_id, department)
    buyer = person("Buyer", company_id, department, boss,
                   ("procurement.read", "procurement.manage", "department_issue.create"))
    storekeeper = person("Store", company_id, department, permissions=("department_issue.approve",))

    def payload(**extra):
        return {"purchase_type": "STOCK", "priority": "HIGH", "company_id": str(company_id),
                "required_by": (today() + timedelta(days=10)).isoformat(),
                "items": [{"product_name": "Panel", "sku": sku, "category": "Interactive Flat Panel",
                           "specification": "75 inch", "quantity": 5}], **extra}

    print("\nThe pre-requisition")
    status, detail = refused(lambda: requisitions.create(payload(purchase_type="OFFICE"), who(requester), db))
    check("only Stock, Project or Production", status == 400 and "Stock, Project or Production" in detail, detail)
    status, detail = refused(lambda: requisitions.create(payload(purchase_type="PROJECT", submit=True), who(requester), db))
    check("a Project request needs its project", status == 400 and "Select the project" in detail, detail)
    draft = requisitions.create(payload(purchase_type=""), who(requester), db)
    check("a draft may wait for its type", draft.status == "DRAFT" and draft.purchase_type == "", draft.purchase_type)
    status, detail = refused(lambda: requisitions.submit(draft.id, who(requester), db))
    check("but cannot be sent without it", status == 400 and "Stock, Project or Production" in detail, detail)
    pr = requisitions.create(payload(submit=True), who(requester), db)
    data = requisitions.serialize(pr, db, who(manager))
    check("it is numbered RE and goes to the reporting manager",
          pr.pr_number.startswith("RE-") and data["can_decide"] and data["stage"] == "PENDING", str(data["pr_number"]))
    check("no purpose or delivery address is asked", pr.status == "PENDING_APPROVAL", pr.status)
    requisitions.decide(pr.id, "APPROVE", None, who(manager), db)
    check("approved, it is New for procurement", requisitions.stage_of(pr) == "NEW", requisitions.stage_of(pr))
    listed = requisitions.list_mine(who(buyer), db, search=pr.pr_number)
    check("and procurement sees it on the list", listed["scope"] == "procurement" and listed["total"] == 1, str(listed["total"]))

    print("\nAllocating stock")
    before = held(company_id, warehouse_id, sku)

    def allocate(user, quantity, units):
        return purchase_request.allocate(pr.id, {"warehouse_id": str(warehouse_id), "lines": [
            {"requisition_item_id": pr.items[0].id, "quantity": quantity, "serials": units}]}, who(user), db)

    status, detail = refused(lambda: allocate(requester, 1, serials[:1]))
    check("the requester cannot allocate", status == 403, f"{status} {detail}")
    status, detail = refused(lambda: allocate(buyer, 6, []))
    check("not more than is asked", status == 409 or status == 400, f"{status} {detail}")
    check("a refusal holds nothing", held(company_id, warehouse_id, sku) == before)
    allocate(buyer, 2, serials[:2])
    data = requisitions.serialize(pr, db, who(buyer))
    check("two are held in the store", held(company_id, warehouse_id, sku) - before == 2,
          held(company_id, warehouse_id, sku) - before)
    check("and three are left to buy",
          (data["items"][0]["from_stock"], data["items"][0]["to_procure"]) == (2.0, 3.0), str(data["items"][0])[:200])
    allocate(buyer, 1, serials[2:3])
    check("changing the allocation frees the old hold", held(company_id, warehouse_id, sku) - before == 1,
          held(company_id, warehouse_id, sku) - before)

    print("\nThe purchase requisition")
    purchase_request.raise_purchase(pr.id, who(buyer), db)
    number = pr.purchase_number
    purchase_request.raise_purchase(pr.id, who(buyer), db)
    check("raised once, numbered PR", number.startswith("PR-") and pr.purchase_number == number, number)
    status, detail = refused(lambda: purchase_request.submit_purchase(pr.id, who(buyer), db))
    check("it needs prices and addresses", status == 400 and "estimated price" in detail and "delivery address" in detail, detail)
    store = next(w for w in masters.delivery_warehouses(who(buyer), db) if w["id"] == str(warehouse_id))
    purchase_request.save_purchase(pr.id, {"items": [
        {"id": pr.items[0].id, "est_unit_price": 1000, "tax_percent": 18, "delivery_location_id": store["id"]}]},
        who(buyer), db)
    check("the estimate is for what is bought, with tax", pr.estimated_total == 4 * 1180, pr.estimated_total)
    check("the warehouse gives the address",
          pr.items[0].delivery_location == store["name"] and bool(pr.items[0].delivery_address))
    purchase_request.submit_purchase(pr.id, who(buyer), db)
    data = requisitions.serialize(pr, db, who(boss))
    check("it goes to the approver for the amount",
          data["purchase_status"] == "PENDING_APPROVAL" and data["can_decide_purchase"], str(data["waiting_on"])[:200])
    check("the pre-requisition's approver is not asked again",
          not requisitions.serialize(pr, db, who(manager))["can_decide_purchase"])
    status, detail = refused(lambda: requisitions.assert_purchase_approved(pr))
    check("no purchase order until it is approved", status == 409 and number in detail, detail)
    check("it waits on that approver's list",
          pr.id in [r["id"] for r in requisitions.list_for_approval(who(boss), db)["purchases"]])
    status, detail = refused(lambda: purchase_request.decide_purchase(pr.id, "APPROVE", None, who(buyer), db))
    check("whoever raised it cannot approve it", status == 403, f"{status} {detail}")
    purchase_request.decide_purchase(pr.id, "REJECT", "Too dear", who(boss), db)
    check("rejected, procurement can change it", pr.purchase_status == "RETURNED"
          and requisitions.serialize(pr, db, who(buyer))["can_edit_purchase"], pr.purchase_status)
    purchase_request.submit_purchase(pr.id, who(buyer), db, remarks="Price re-negotiated")
    check("a remark sent with it is in the history",
          any(a["remarks"] == "Price re-negotiated" for a in requisitions.serialize(pr, db, who(buyer))["activity"]))
    purchase_request.decide_purchase(pr.id, "APPROVE", None, who(boss), db)
    check("approved on the second round", pr.purchase_status == "APPROVED", pr.purchase_status)
    requisitions.assert_purchase_approved(pr)
    check("the request's own approval is unchanged", pr.status == "APPROVED")

    print("\nWhat is left to order")
    orderer = person("Orderer", company_id, department, boss,
                     ("procurement.read", "procurement.manage", "purchase_order.manage"))
    fill = purchase_orders.requisition_prefill(pr.id, who(orderer), db)
    check("a purchase order is filled with what stock does not cover",
          [line["quantity"] for line in fill["items"]] == [4], str(fill["items"]))
    check("and the delivery address of the purchase requisition",
          fill["delivery_address"] == pr.items[0].delivery_address, str(fill["delivery_address"]))
    check("who may raise purchase orders is offered Create PO",
          requisitions.serialize(pr, db, who(orderer))["can_create_po"]
          and not requisitions.serialize(pr, db, who(buyer))["can_create_po"])

    print("\nThe Purchase Requisition list")
    mine = purchase_request.list_purchases(who(buyer), db, search=pr.purchase_number, stage="APPROVED")
    check("an approved one is under Approved", [r["id"] for r in mine["data"]] == [pr.id]
          and mine["data"][0]["purchase_stage"] == "APPROVED", str(mine["total"]))
    check("and not under Draft",
          purchase_request.list_purchases(who(buyer), db, search=pr.purchase_number, stage="DRAFT")["total"] == 0)
    check("the priority filter applies",
          purchase_request.list_purchases(who(buyer), db, search=pr.purchase_number, priority="LOW")["total"] == 0
          and purchase_request.list_purchases(who(buyer), db, search=pr.purchase_number, priority="HIGH")["total"] == 1)
    check("it downloads as a PDF", purchase_pdf.render(pr, db).startswith(b"%PDF"))

    print("\nA purchase requisition without a pre-requisition")
    store_id = store["id"]

    def direct(**extra):
        line = {"product_name": "Stand", "category": "Accessories", "quantity": 2, "est_unit_price": 500,
                "tax_percent": 18, "delivery_location_id": store_id}
        return {**payload(), "items": [line], **extra}

    def raised():
        return db.query(func.count(PurchaseRequisition.id)).filter(
            PurchaseRequisition.requested_by == buyer.id).scalar()

    status, detail = refused(lambda: purchase_request.save_direct(direct(), who(requester), db))
    check("only procurement adds one", status == 403, f"{status} {detail}")
    status, detail = refused(lambda: purchase_request.save_direct(
        direct(items=[{"product_name": "Stand", "quantity": 2}], submit=True), who(buyer), db))
    check("it cannot be sent without price and address",
          status == 400 and "estimated price" in detail and "delivery address" in detail, detail)
    check("and a refused send saves nothing", raised() == 0, raised())
    own = purchase_request.save_direct(direct(), who(buyer), db)
    data = requisitions.serialize(own, db, who(buyer))
    check("saved as a draft under its PR number",
          data["direct"] and own.pr_number == own.purchase_number and data["purchase_stage"] == "DRAFT", own.pr_number)
    check("with tax in the estimate", own.estimated_total == 1180, own.estimated_total)
    check("it has no stock step", not data["can_allocate"] and not data["can_raise_purchase"])
    check("it is not on the Pre-Requisition list",
          requisitions.list_mine(who(buyer), db, search=own.pr_number)["total"] == 0)
    check("but is on the Purchase Requisition list",
          purchase_request.list_purchases(who(buyer), db, search=own.pr_number, stage="DRAFT")["total"] == 1)
    status, detail = refused(lambda: purchase_request.save_direct(direct(), who(buyer), db, pr_id=pr.id))
    check("one raised from a pre-requisition is not changed this way", status == 409, f"{status} {detail}")
    purchase_request.save_direct(direct(submit=True, remarks="Needed for the lab"), who(buyer), db, pr_id=own.id)
    check("sent, it waits on the approver", own.purchase_status == "PENDING_APPROVAL"
          and requisitions.serialize(own, db, who(boss))["can_decide_purchase"], own.purchase_status)

    print("\nCancelling while it waits")
    desk.set_status(own.id, "CANCELLED", "Not needed", who(buyer), db)
    status, detail = refused(lambda: purchase_request.decide_purchase(own.id, "APPROVE", None, who(boss), db))
    check("a cancelled one cannot be approved", status == 409, f"{status} {detail}")
    check("and leaves the approver's list",
          own.id not in [r["id"] for r in requisitions.list_for_approval(who(boss), db)["purchases"]])
    check("the list shows it as cancelled", purchase_request.stage_of(own) == "CANCELLED", purchase_request.stage_of(own))

    print("\nThe sidebar")
    MenuService.seed_default_menus(db)
    rows = {row.path: row for row in db.query(MenuItem).all() if (row.path or "").startswith("/procurement/")}
    paths = {path: row.title for path, row in rows.items()}
    check("Purchase Requisition has taken the desk's place",
          "/procurement/desk" not in paths and paths.get("/procurement/purchase-requisitions") == "Purchase Requisition",
          str(paths))
    check("and the two pages carry the design's icons: an open book and a closed one",
          (rows["/procurement/requisitions"].icon, rows["/procurement/purchase-requisitions"].icon) == ("LuBookOpen", "LuBook"),
          str((rows["/procurement/requisitions"].icon, rows["/procurement/purchase-requisitions"].icon)))

    print("\nThe store hands the goods over")
    issue = db.query(StockDocument).filter(StockDocument.requisition_id == pr.id,
                                           StockDocument.status == "SUBMITTED").one()
    StockDocumentService.approve("DEPARTMENT_ISSUE", issue.id, who(storekeeper), db)
    check("issuing uses up the hold", held(company_id, warehouse_id, sku) == before, held(company_id, warehouse_id, sku))
    data = requisitions.serialize(pr, db, who(requester))
    check("and the requester sees it issued", data["allocations"] and data["allocations"][0]["issued"],
          str(data["allocations"]))

    print("\nProjects")
    admin = who(boss, admin=True)
    project = masters.save_project({"name": f"{tag} Hail Mary", "company_id": str(company_id), "budget": 10000}, admin, db)
    check("a project is numbered PRO", project["project_code"].startswith("PRO-"), project["project_code"])
    other = requisitions.create(payload(purchase_type="PROJECT", project_id=project["id"], submit=True), who(requester), db)
    data = requisitions.serialize(other, db, who(requester))
    check("the request carries the project and its budget",
          data["project"]["name"] == project["name"] and data["budget"]["allotted"] == 10000, str(data["budget"]))
    status, detail = refused(lambda: masters.delete_project(project["id"], admin, db))
    check("a project in use is not deleted", status == 409, f"{status} {detail}")

    def used():
        return purchase_request.committed([project["id"]], db).get(project["id"], 0.0)

    charged = purchase_request.save_direct(
        direct(purchase_type="PROJECT", project_id=project["id"], submit=True), who(buyer), db)
    check("a sent purchase requisition counts against the project's budget", used() == 1180, used())

    def meta_used(user):
        listed = procurement_routes.requisition_meta(db=db, current_user=who(user))["data"]["projects"]
        return next(p["used"] for p in listed if p["id"] == project["id"])

    check("the committed amount is sent to procurement, not to requesters",
          (meta_used(buyer), meta_used(requester)) == (1180, 0.0), str((meta_used(buyer), meta_used(requester))))
    check("which the others on the project see",
          requisitions.serialize(other, db, who(requester))["budget"]["used_by_others"] == 1180)
    desk.set_status(charged.id, "CANCELLED", "Not needed", who(buyer), db)
    check("and stops counting once cancelled", used() == 0, used())

    print("\nCancelling releases stock")
    requisitions.decide(other.id, "APPROVE", None, who(manager), db)
    next_units = [r[0] for r in db.execute(text(
        "select serial_no from stock_serial where company_id = :c and warehouse_id = :w and sku = :s "
        "and bin_id = :b and status = 'IN_STOCK' limit 1"),
        {"c": company_id, "w": warehouse_id, "s": sku, "b": stock.bin_id})]
    level = held(company_id, warehouse_id, sku)
    purchase_request.allocate(other.id, {"warehouse_id": str(warehouse_id), "lines": [
        {"requisition_item_id": other.items[0].id, "quantity": 1, "serials": next_units}]}, who(buyer), db)
    desk.set_status(other.id, "CANCELLED", "Not needed", who(buyer), db)
    check("the hold is given back", held(company_id, warehouse_id, sku) == level, held(company_id, warehouse_id, sku) - level)

    print("\nGoods received")
    whole = requisitions.create(payload(items=[{"product_name": "Panel", "sku": sku, "category": "Interactive Flat Panel",
                                                 "specification": "75 inch", "quantity": 2}], submit=True), who(requester), db)
    requisitions.decide(whole.id, "APPROVE", None, who(manager), db)
    status, detail = refused(lambda: requisitions.receive_goods(whole.id, None, who(requester), db))
    check("nothing to confirm before stock is allocated", status == 409 and "not allocated" in detail, f"{status} {detail}")
    pair = [r[0] for r in db.execute(text(
        "select serial_no from stock_serial where company_id = :c and warehouse_id = :w and sku = :s "
        "and bin_id = :b and status = 'IN_STOCK' limit 2"),
        {"c": company_id, "w": warehouse_id, "s": sku, "b": stock.bin_id})]
    purchase_request.allocate(whole.id, {"warehouse_id": str(warehouse_id), "lines": [
        {"requisition_item_id": whole.items[0].id, "quantity": 2, "serials": pair}]}, who(buyer), db)
    check("allocated, but the store has not handed it over: not yet",
          not requisitions.serialize(whole, db, who(requester))["can_receive"])
    status, detail = refused(lambda: requisitions.receive_goods(whole.id, None, who(requester), db))
    check("so confirming is refused", status == 409 and "issued" in detail, f"{status} {detail}")
    handover = db.query(StockDocument).filter(StockDocument.requisition_id == whole.id, StockDocument.status == "SUBMITTED").one()
    StockDocumentService.approve("DEPARTMENT_ISSUE", handover.id, who(storekeeper), db)
    check("once the store has issued all of it, it waits for the requester",
          requisitions.stage_of(whole) == "APPROVED" and requisitions.serialize(whole, db, who(requester))["can_receive"],
          requisitions.stage_of(whole))
    check("and only the requester may confirm",
          not requisitions.serialize(whole, db, who(buyer))["can_receive"]
          and not requisitions.serialize(whole, db, who(manager))["can_receive"])
    status, detail = refused(lambda: requisitions.receive_goods(whole.id, None, who(manager), db))
    check("someone else confirming is refused", status == 403, f"{status} {detail}")
    requisitions.receive_goods(whole.id, "All two panels are here.", who(requester), db)
    check("confirmed, the request is Completed", requisitions.stage_of(whole) == "COMPLETED"
          and whole.goods_received_at is not None and whole.goods_received_name, requisitions.stage_of(whole))
    check("with the remark in its history", any(a["action"] == "Goods Received" and a["remarks"] == "All two panels are here."
                                                 for a in requisitions.serialize(whole, db, who(requester))["activity"]))
    check("and on the Completed tab",
          requisitions.list_mine(who(requester), db, stage="COMPLETED", search=whole.pr_number)["total"] == 1)
    status, detail = refused(lambda: requisitions.receive_goods(whole.id, None, who(requester), db))
    check("it cannot be confirmed twice", status == 409 and "already closed" in detail, f"{status} {detail}")

    older = requisitions.create(payload(submit=True), who(requester), db)
    requisitions.decide(older.id, "APPROVE", None, who(manager), db)
    older.procurement_status = "COMPLETED"
    db.commit()
    check("a request from before stock allocation still closes with procurement",
          requisitions.stage_of(older) == "COMPLETED", requisitions.stage_of(older))
finally:
    db.close()
    outer.rollback()
    connection.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
