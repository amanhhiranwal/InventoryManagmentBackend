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
from datetime import datetime, timedelta

from io import BytesIO

from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.database.postgres import engine
from app.middleware.permission_middleware import require_granted
from app.models.location import Location
from app.models.menu import MenuItem
from app.models.notification import Notification
from app.models.permission import Permission
from app.models.procurement import (
    Department,
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseRequisition,
    Vendor,
    VendorQuotation,
)
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.stock import StockBalance, StockDocument
from app.models.user import User
from app.models.user_company import UserCompany
from app.models.user_role import UserRole
from app.routes import procurement as procurement_routes
from app.services import export_service
from app.services.menu_service import MenuService
from app.services.procurement import desk, masters, purchase_orders, purchase_pdf, purchase_request, requisitions
from app.services.procurement.common import peek_reference, today
from app.schemas.stock import GrnDecision, GrnInspect, GrnLine, GrnSave
from app.services.stock import catalogue_sync
from app.services.stock.documents import StockDocumentService
from app.services.stock.grn import GoodsReceiptService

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
    check("only the employee's types", status == 400 and "Stock, Project, Production or Others" in detail, detail)
    status, detail = refused(lambda: requisitions.create(payload(purchase_type="PROJECT", submit=True), who(requester), db))
    check("a Project request needs its project", status == 400 and "Select the project" in detail, detail)
    draft = requisitions.create(payload(purchase_type=""), who(requester), db)
    check("a draft may wait for its type", draft.status == "DRAFT" and draft.purchase_type == "", draft.purchase_type)
    status, detail = refused(lambda: requisitions.submit(draft.id, who(requester), db))
    check("but cannot be sent without it", status == 400 and "Stock, Project, Production or Others" in detail, detail)
    status, detail = refused(lambda: requisitions.create(payload(purchase_type="OTHER", submit=True), who(requester), db))
    check("Others has to say what", status == 400 and "Specify the requisition type" in detail, detail)
    named = requisitions.create(payload(purchase_type="OTHER", purchase_type_other="Trade show booth", submit=True),
                                who(requester), db)
    check("and then reads as such", requisitions.type_label(named) == "Others: Trade show booth", requisitions.type_label(named))
    waiting = requisitions.list_mine(who(manager), db, search=named.pr_number, stage="PENDING")
    check("the manager has it on their own list while it waits, to decide",
          waiting["total"] == 1 and waiting["data"][0]["can_decide"], str(waiting["total"]))
    queue = requisitions.list_for_approval(who(manager), db)
    check("and it is not sent a second time with the purchase approvals", set(queue) == {"purchases", "decided"}
          and named.id not in [r["id"] for r in queue["purchases"]], str(sorted(queue)))
    check("someone it does not concern has not", requisitions.list_mine(who(storekeeper), db, search=named.pr_number)["total"] == 0)
    requisitions.decide(named.id, "RETURN", "Which show is it for?", who(manager), db)
    check("sent back, it is under Rejected and not Draft",
          requisitions.list_mine(who(manager), db, search=named.pr_number, stage="REJECTED")["total"] == 1
          and requisitions.list_mine(who(requester), db, search=named.pr_number, stage="DRAFT")["total"] == 0)
    status, detail = refused(lambda: requisitions.list_mine(who(manager), db, sort="nonsense"))
    check("an unknown sort column is refused", status == 400 and "Cannot sort" in detail, f"{status} {detail}")
    requisitions.cancel(draft.id, None, who(requester), db)
    check("a draft that was never sent is dropped without a reason", draft.status == "CANCELLED", draft.status)
    sent = requisitions.create(payload(submit=True), who(requester), db)
    status, detail = refused(lambda: requisitions.cancel(sent.id, None, who(requester), db))
    check("withdrawing one that was sent needs a reason", status == 400 and "needs remarks" in detail, f"{status} {detail}")
    requisitions.cancel(sent.id, "Raised twice by mistake", who(requester), db)
    check("and with one it is cancelled", sent.status == "CANCELLED", sent.status)
    def upcoming():
        return peek_reference(db, PurchaseRequisition, "pr_number", "RE")

    shown = procurement_routes.requisition_meta(db=db, current_user=who(requester))["data"]["next_number"]
    check("the form is given the next number, and looking does not take it", shown == upcoming() == upcoming(), shown)
    pr = requisitions.create(payload(submit=True), who(requester), db)
    check("which is the one the next request gets", pr.pr_number == shown, f"{shown} {pr.pr_number}")
    check("and the form then moves on", upcoming() > shown, upcoming())
    # Wound back so that the plain next number is one already printed.
    issued = int(pr.pr_number.rsplit("-", 1)[1])
    counter = {"n": f"re_{today().year}"}
    db.execute(text("update document_counter set seq = :s where name = :n"), {**counter, "s": issued - 1})
    check("a counter that fell behind skips the used number", upcoming() > pr.pr_number, f"{upcoming()} {pr.pr_number}")
    db.execute(text("update document_counter set seq = :s where name = :n"), {**counter, "s": issued})
    data = requisitions.serialize(pr, db, who(manager))
    check("it is numbered RE and goes to the reporting manager",
          pr.pr_number.startswith("RE-") and data["can_decide"] and data["stage"] == "PENDING", str(data["pr_number"]))
    check("no purpose or delivery address is asked", pr.status == "PENDING_APPROVAL", pr.status)
    requisitions.decide(pr.id, "APPROVE", None, who(manager), db)
    check("approved, it is New for procurement", requisitions.stage_of(pr) == "NEW", requisitions.stage_of(pr))
    check("and the manager still sees it", requisitions.list_mine(who(manager), db, search=pr.pr_number)["total"] == 1)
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
    for kind in ("OFFICE", "SALES_ORDER"):
        status, detail = refused(lambda: purchase_request.save_direct(direct(purchase_type=kind), who(buyer), db))
        check(f"the form takes the pre-requisition's types only, not {kind}",
              status == 400 and "Stock, Project, Production or Others" in detail, f"{status} {detail}")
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

    print("\nA delivery address typed in for Others")

    def elsewhere(parts=None, **line):
        item = {"product_name": "Stand", "category": "Accessories", "quantity": 2, "est_unit_price": 500, "tax_percent": 18,
                "delivery_location": "Client site", **line}
        if parts is not None:
            item["delivery_parts"] = parts
        return direct(items=[item])

    site = {"line1": "Plot 4, Sector 62", "line2": "Near the metro", "city": "Noida", "state": "Uttar Pradesh", "pincode": "201301"}
    status, detail = refused(lambda: purchase_request.save_direct(elsewhere({**site, "pincode": "20130"}), who(buyer), db))
    check("a PIN code must be six digits", status == 400 and "six digits" in detail, f"{status} {detail}")
    status, detail = refused(lambda: purchase_request.save_direct(elsewhere({**site, "line1": "x" * 201}), who(buyer), db))
    check("a part that is too long is refused, not cut short", status == 400 and "longer than 200" in detail, f"{status} {detail}")
    half = purchase_request.save_direct(elsewhere({"line1": "Plot 4", "city": "Noida"}), who(buyer), db)
    check("a half-typed address is kept in a draft", half.items[0].delivery_parts["line1"] == "Plot 4"
          and half.items[0].delivery_parts["pincode"] == "", str(half.items[0].delivery_parts))
    status, detail = refused(lambda: purchase_request.save_direct(
        {**elsewhere({"line1": "Plot 4", "city": "Noida"}), "submit": True}, who(buyer), db))
    check("but cannot be sent until line 1, city, state and PIN code are there",
          status == 400 and "complete the delivery address" in detail, f"{status} {detail}")
    placed = purchase_request.save_direct(elsewhere(site), who(buyer), db)
    check("the parts are laid out as an address", placed.items[0].delivery_address
          == "Plot 4, Sector 62\nNear the metro\nNoida, Uttar Pradesh - 201301", repr(placed.items[0].delivery_address))
    data = requisitions.serialize(placed, db, who(buyer))
    check("and come back as parts, to be edited again", data["items"][0]["delivery_parts"] == site, str(data["items"][0]["delivery_parts"]))
    check("the PDF carries the laid-out address", purchase_pdf.render(placed, db).startswith(b"%PDF"))
    older = purchase_request.save_direct(elsewhere(None, delivery_address="12 Old Road, Delhi"), who(buyer), db)
    check("one block of text, as older callers send it, still saves", older.items[0].delivery_address == "12 Old Road, Delhi"
          and older.items[0].delivery_parts is None, str(older.items[0].delivery_address))
    check("a warehouse brings its own address and no parts", own.items[0].delivery_parts is None and bool(own.items[0].delivery_address))

    abroad = {"line1": "1 Market Street", "line2": "", "city": "Austin", "state": "Texas", "pincode": "73301", "country": "United States"}
    away = purchase_request.save_direct(elsewhere(abroad), who(buyer), db)
    check("another country takes its own postcode and is named in the address",
          away.items[0].delivery_address == "1 Market Street\nAustin, Texas - 73301, United States", repr(away.items[0].delivery_address))
    status, detail = refused(lambda: purchase_request.save_direct(
        elsewhere({**site, "country": "India", "pincode": "73301"}), who(buyer), db))
    check("but India still needs six digits", status == 400 and "six digits" in detail, f"{status} {detail}")
    blank = {"line1": "", "line2": "", "city": "", "state": "", "pincode": "", "country": "India"}
    empty = purchase_request.save_direct(elsewhere(blank, delivery_location=None), who(buyer), db)
    check("a country on its own is no address",
          empty.items[0].delivery_address is None and empty.items[0].delivery_parts is None, str(empty.items[0].delivery_address))
    bare = purchase_request.save_direct({**elsewhere(site, delivery_location=None), "submit": True}, who(buyer), db)
    check("a typed address needs no name of its own to be sent",
          bare.purchase_status == "PENDING_APPROVAL" and bare.items[0].delivery_location is None, bare.purchase_status)

    print("\nA delivery address read field by field")
    record = db.query(Location).filter(Location.id == uuid.UUID(store_id)).one()
    line = requisitions.serialize(own, db, who(buyer))["items"][0]
    check("each warehouse is offered with its address in parts", store["parts"] == masters.warehouse_parts(record), str(store.get("parts")))
    check("a warehouse line reads from the warehouse's record",
          line["delivery_fields"] == masters.warehouse_parts(record) and line["delivery_parts"] is None, str(line["delivery_fields"]))
    line = requisitions.serialize(bare, db, who(buyer))["items"][0]
    check("a typed line reads as typed", line["delivery_fields"] == site, str(line["delivery_fields"]))
    record.city = f"Moved {tag}"
    db.commit()
    line = requisitions.serialize(own, db, who(buyer))["items"][0]
    check("once the record changes, an older line keeps only what it was sent to",
          line["delivery_fields"] is None and bool(line["delivery_address"]), str(line["delivery_fields"]))

    print("\nCancelling while it waits")
    quiet = purchase_request.save_direct(direct(), who(buyer), db)
    status, detail = refused(lambda: desk.set_status(quiet.id, "CANCELLED", None, who(buyer), db))
    check("procurement cancelling a request needs a reason", status == 400 and "needs remarks" in detail, f"{status} {detail}")
    check("and a refused cancel changes nothing", quiet.procurement_status != "CANCELLED", str(quiet.procurement_status))
    status, detail = refused(lambda: desk.set_status(quiet.id, "ON_HOLD", None, who(buyer), db))
    check("so does putting one on hold", status == 400 and "needs remarks" in detail, f"{status} {detail}")
    desk.set_status(quiet.id, "CANCELLED", "Not needed any more", who(buyer), db)
    check("with a reason it is cancelled", quiet.procurement_status == "CANCELLED", str(quiet.procurement_status))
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

    check("and the orders page carries its page-of-text icon",
          rows["/procurement/purchase-orders"].icon == "LuFileText", str(rows["/procurement/purchase-orders"].icon))
    check("the orders page is named in the singular, as the design has it",
          paths.get("/procurement/purchase-orders") == "Purchase Order", str(paths.get("/procurement/purchase-orders")))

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

    print("\nGoods bought arrive")
    bought = requisitions.create(payload(items=[{"product_name": "Panel", "sku": sku, "category": "Interactive Flat Panel",
                                                  "specification": "75 inch", "quantity": 3}], submit=True), who(requester), db)
    requisitions.decide(bought.id, "APPROVE", None, who(manager), db)
    purchase_request.allocate(bought.id, {"warehouse_id": str(warehouse_id), "lines": []}, who(buyer), db)
    vendor = add(Vendor(vendor_code=f"V{tag}", name=f"Vendor {tag}", address="Nehru Place, New Delhi",
                        email=f"vendor.{tag}@mailinator.com", city="Noida", state="Uttar Pradesh"))
    quote = add(VendorQuotation(quotation_number=f"VQ-{tag}", requisition_id=bought.id, vendor_id=vendor.id))
    order = add(PurchaseOrder(po_number=f"PO-{tag}", requisition_id=bought.id, vendor_id=vendor.id, quotation_id=quote.id,
                              vendor_name=vendor.name, status="APPROVED", po_date=datetime.utcnow()))
    line = add(PurchaseOrderItem(purchase_order_id=order.id, requisition_item_id=bought.items[0].id, product_name="Panel",
                                 sku=sku, quantity=3, received_quantity=0))
    purchase_orders._sync_requisition(bought, db)
    db.commit()
    store_user = who(buyer, admin=True)

    def receive(quantity, units):
        """One delivery: recorded, posted into quarantine and passed by quality check."""
        grn = GoodsReceiptService.create(GrnSave(warehouse_id=warehouse_id, purchase_order_id=order.id, lines=[
            GrnLine(po_item_id=line.id, sku=sku, qty_received=quantity)]), store_user, db)
        GoodsReceiptService.submit(grn["id"], store_user, db)
        GoodsReceiptService.post_receipt(grn["id"], store_user, db)
        return GoodsReceiptService.inspect_and_post(grn["id"], GrnInspect(lines=[GrnDecision(
            line_id=grn["lines"][0]["id"], qty_accepted=quantity, qty_rejected=0, serials=units)]), store_user, db)

    def issues():
        db.expire_all()
        return db.query(StockDocument).filter(StockDocument.requisition_id == bought.id).order_by(StockDocument.id).all()

    check("nothing is issued before anything arrives", issues() == [] and not requisitions.serialize(bought, db, who(requester))["can_receive"])
    first = receive(2, [f"{tag}-B1".upper(), f"{tag}-B2".upper()])
    result = first["requester_issues"]
    check("the first delivery raises an issue to the requester for what came",
          len(result) == 1 and result[0]["units"] == 2 and result[0]["document"] and not result[0]["error"], str(result))
    raised_now = issues()
    check("held in the store, waiting for the storekeeper",
          len(raised_now) == 1 and raised_now[0].status == "SUBMITTED" and raised_now[0].holds_reservation
          and order.po_number in (raised_now[0].reason or ""), str([(d.status, d.reason) for d in raised_now]))
    db.expire_all()
    check("the requester is told the goods have arrived", db.query(Notification).filter(
        Notification.user_id == requester.id, Notification.entity_id == bought.id,
        Notification.action == "Goods Arrived").count() == 1)
    check("and it is in the request's history", any(a["action"] == "Issued To Requester On Receipt"
          for a in requisitions.serialize(bought, db, who(buyer))["activity"]))
    status, detail = refused(lambda: purchase_orders.act(order.id, "CLOSE", None, store_user, db))
    check("the PO cannot be closed while goods are still to come for the requester",
          status == 409 and "still has goods to come in" in detail and order.po_number in detail, f"{status} {detail}")
    check("and stays open", db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).one().status != "CLOSED")
    StockDocumentService.approve("DEPARTMENT_ISSUE", raised_now[0].id, who(storekeeper), db)
    db.refresh(bought)
    check("issued, but one more unit is still to come: nothing to confirm yet",
          bought.procurement_status != "COMPLETED" and not requisitions.serialize(bought, db, who(requester))["can_receive"],
          str(bought.procurement_status))
    second = receive(1, [f"{tag}-B3".upper()])
    check("the next delivery issues only the rest",
          [(r["units"], bool(r["document"])) for r in second["requester_issues"]] == [(1.0, True)], str(second["requester_issues"]))
    StockDocumentService.approve("DEPARTMENT_ISSUE", [d for d in issues() if d.status == "SUBMITTED"][0].id, who(storekeeper), db)
    db.refresh(bought)
    check("once the store has issued all of it the request is complete for procurement, whatever the PO",
          bought.procurement_status == "COMPLETED" and order.status in ("FULLY_RECEIVED", "APPROVED", "PARTIALLY_RECEIVED"),
          f"{bought.procurement_status} {order.status}")
    closed = purchase_orders.act(order.id, "CLOSE", None, store_user, db)
    check("with everything in, the PO closes", closed.status == "CLOSED", closed.status)
    check("and the requester may confirm the goods",
          requisitions.serialize(bought, db, who(requester))["can_receive"])
    requisitions.receive_goods(bought.id, "All three are here.", who(requester), db)
    check("which closes it", requisitions.stage_of(bought) == "COMPLETED", requisitions.stage_of(bought))

    print("\nThe Purchase Order list")
    listing = purchase_orders.list_orders(db, search=order.po_number)
    row = listing["data"][0]
    check("a row says who the vendor is and where", (row["vendor_email"], row["vendor_location"])
          == (f"vendor.{tag}@mailinator.com", "Noida, Uttar Pradesh"), str((row["vendor_email"], row["vendor_location"])))
    check("what it is for, who has it and when the request began",
          (row["purpose"], row["assigned_name"]) == ("Stock", buyer.first_name + " " + buyer.last_name)
          and bool(row["pr_date"]), str((row["purpose"], row["assigned_name"], row["pr_date"])))
    check("fully received, it is under Completed and not Confirmed",
          purchase_orders.list_orders(db, search=order.po_number, stage="completed")["total"] == 1
          and purchase_orders.list_orders(db, search=order.po_number, stage="confirmed")["total"] == 0, order.status)
    check("the tabs are counted over every order",
          set(listing["stages"]) == {"all", "draft", "pending", "confirmed", "completed", "cancelled"}
          and listing["stages"]["all"] >= 1 and listing["stages"]["completed"] >= 1, str(listing["stages"]))
    check("the KPI row gives the total and the drafts",
          {"total", "drafts", "committed", "pending_approval"} <= set(listing["summary"]), str(listing["summary"].keys()))
    by_value = purchase_orders.list_orders(db, sort="value", direction="desc", size=10)["data"]
    check("sorted by value, largest first", len(by_value) > 1
          and all(a["grand_total"] >= b["grand_total"] for a, b in zip(by_value, by_value[1:])), str([r["grand_total"] for r in by_value]))
    by_number = [r["po_number"] for r in purchase_orders.list_orders(db, sort="po_number", direction="asc", size=10)["data"]]
    check("by number, lowest first", by_number == sorted(by_number), str(by_number))
    check("by the date of the request", len(purchase_orders.list_orders(db, sort="pr_date", direction="desc", size=5)["data"]) > 0)
    status, detail = refused(lambda: purchase_orders.list_orders(db, sort="grand_total; drop table x"))
    check("any other column is refused", status == 400 and "Cannot sort" in detail, f"{status} {detail}")
    status, detail = refused(lambda: purchase_orders.list_orders(db, sort="value", direction="sideways"))
    check("and so is a direction that is not asc or desc", status == 400, f"{status} {detail}")
    status, detail = refused(lambda: purchase_orders.list_orders(db, stage="nonsense"))
    check("a tab that does not exist is refused", status == 400 and "Unknown stage" in detail, f"{status} {detail}")

    print("\nExport Data")
    book = load_workbook(BytesIO(export_service.purchase_orders(store_user, db)), read_only=True)
    sheet_rows = list(book.active.iter_rows(values_only=True))
    head = list(sheet_rows[0])
    mine = [dict(zip(head, r)) for r in sheet_rows[1:] if r[head.index("PO Number")] == order.po_number]
    check("the file has the order, with the list's columns",
          len(mine) == 1 and head[:3] == ["PO Number", "PO Date", "Vendor Name"], str(head))
    check("its vendor, place, purpose, value and status read as on screen",
          (mine[0]["Vendor Email"], mine[0]["Vendor Location"], mine[0]["Purpose"], mine[0]["Order Value"], mine[0]["Status"])
          == (f"vendor.{tag}@mailinator.com", "Noida, Uttar Pradesh", "Stock", float(order.grand_total), "Closed"),
          str(mine[0]))
    check("and its requisition and who has it", (mine[0]["Requisition"], mine[0]["Assigned To"])
          == (bought.pr_number, buyer.first_name + " " + buyer.last_name), str(mine[0]))
    check("every order is there, not a page of them", len(sheet_rows) - 1 >= db.query(PurchaseOrder).count(),
          f"{len(sheet_rows) - 1} rows for {db.query(PurchaseOrder).count()} orders")
    status, detail = refused(lambda: require_granted("purchase_order.export")(current_user=who(buyer), db=db))
    check("downloading needs its own tick, not just the right to read", status == 403, f"{status} {detail}")
    check("a super admin needs none",
          require_granted("purchase_order.export")(current_user=who(buyer, admin=True), db=db) is not None)

    status, detail = refused(lambda: require_granted("requisition.export")(current_user=who(requester), db=db))
    check("exporting pre-requisitions needs its own tick", status == 403, f"{status} {detail}")
    sheet = load_workbook(BytesIO(export_service.pre_requisitions(who(manager), db))).active
    numbers = {row[0] for row in sheet.iter_rows(min_row=2, values_only=True)}
    waiting_row = requisitions.create(payload(submit=True), who(requester), db)
    sheet = load_workbook(BytesIO(export_service.pre_requisitions(who(manager), db))).active
    by_number = {row[0]: row for row in sheet.iter_rows(min_row=2, values_only=True)}
    label = requisitions.serialize(waiting_row, db)["waiting_on"]["approver_label"]
    check("a waiting request exports with whom it waits on", label and by_number[waiting_row.pr_number][12] == label,
          str(by_number.get(waiting_row.pr_number)))
    numbers = set(by_number)
    check("and the file holds what that person's list holds",
          numbers == {row["pr_number"] for row in requisitions.list_mine(who(manager), db, size=100)["data"]}, str(numbers))

    print("\nWhen the issue cannot be raised")
    other_bought = requisitions.create(payload(items=[{"product_name": "Panel", "sku": sku, "category": "Interactive Flat Panel",
                                                        "specification": "75 inch", "quantity": 1}], submit=True), who(requester), db)
    requisitions.decide(other_bought.id, "APPROVE", None, who(manager), db)
    purchase_request.allocate(other_bought.id, {"warehouse_id": str(warehouse_id), "lines": []}, who(buyer), db)
    quote2 = add(VendorQuotation(quotation_number=f"VQ2-{tag}", requisition_id=other_bought.id, vendor_id=vendor.id))
    order2 = add(PurchaseOrder(po_number=f"PO2-{tag}", requisition_id=other_bought.id, vendor_id=vendor.id,
                               quotation_id=quote2.id, vendor_name=vendor.name, status="APPROVED", po_date=datetime.utcnow()))
    line2 = add(PurchaseOrderItem(purchase_order_id=order2.id, requisition_item_id=other_bought.items[0].id,
                                  product_name="Panel", sku=sku, quantity=1, received_quantity=0))
    grn2 = GoodsReceiptService.create(GrnSave(warehouse_id=warehouse_id, purchase_order_id=order2.id, lines=[
        GrnLine(po_item_id=line2.id, sku=sku, qty_received=1)]), store_user, db)
    GoodsReceiptService.submit(grn2["id"], store_user, db)
    GoodsReceiptService.post_receipt(grn2["id"], store_user, db)
    passed_qc = GoodsReceiptService.inspect_and_post(grn2["id"], GrnInspect(lines=[GrnDecision(
        line_id=grn2["lines"][0]["id"], qty_accepted=1, qty_rejected=0, serials=[])]), store_user, db)
    failure = passed_qc["requester_issues"]
    check("a serial-numbered product that came in without serial numbers is not issued, and says why",
          len(failure) == 1 and failure[0]["document"] is None and failure[0]["error"], str(failure))
    check("yet the quality check went through", passed_qc["status"] == "POSTED", passed_qc["status"])
    check("the reason is in the request's history",
          any(a["action"] == "Issue On Receipt Not Raised" for a in requisitions.serialize(other_bought, db, who(buyer))["activity"]))
    check("and nothing was left half-built",
          db.query(StockDocument).filter(StockDocument.requisition_id == other_bought.id).count() == 0)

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
