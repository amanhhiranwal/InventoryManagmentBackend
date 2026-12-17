"""Stock allocation, and the purchase requisition for what stock cannot cover.

Once the reporting manager has approved a request, procurement allocates
what the stores already hold: a store issue to the requester's department
(the document Stock > Department Issues approves), with the quantity held
in the store until it is handed over. What is not allocated goes on a
purchase requisition (PR), which carries prices and delivery addresses and
is approved by amount (Masters > PR Approval Matrix). A request has at most
one PR.
"""

import re
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import String, and_, cast, func, or_
from sqlalchemy.orm import Session

from app.core.procurement import (
    PRE_REQUISITION_TYPES,
    PURCHASE_STAGE,
    ApprovalStep,
    PRStatus,
    ProcurementStatus,
    PurchaseStatus,
)
from app.core.stock import CREATE_DEPARTMENT_ISSUE, DEPARTMENT_ISSUE_DOC, DRAFT, POSTED, SUBMITTED
from app.core.stock import REJECTED_DOC
from app.models.company import Company
from app.models.location import Location
from app.models.procurement import PurchaseRequisition, PurchaseRequisitionApproval
from app.models.stock import StockDocument, StockDocumentLine
from app.schemas.stock import DocumentLine
from app.services.company_scope_service import CompanyScopeService
from app.services.procurement import approval_chain, masters, requisitions
from app.services.procurement.common import (
    actor,
    as_uuid,
    full_name,
    has_permission,
    log,
    money,
    next_reference,
    notify,
    require,
    text,
    today,
    user_row,
)
from app.services.stock import posting

MODULE = "purchase_requisition"

_CLOSED = (ProcurementStatus.CANCELLED, ProcurementStatus.ON_HOLD,
           ProcurementStatus.COMPLETED, ProcurementStatus.PO_GENERATED)


#: An order covers it: the purchase requisition's work is over.
_ORDERED = (ProcurementStatus.PO_GENERATED, ProcurementStatus.COMPLETED)


def link(pr: PurchaseRequisition) -> str:
    return f"/procurement/requisitions/{pr.id}/purchase"


def is_direct(pr: PurchaseRequisition) -> bool:
    """A purchase requisition raised without a pre-requisition (Add Purchase
    Requisition): the record's one reference is its PR number."""

    return pr.purchase_number is not None and pr.purchase_number == pr.pr_number


def stage_of(pr: PurchaseRequisition) -> str | None:
    """The status the Purchase Requisition list shows. Kept in step with
    ``_stage_filters``."""

    if pr.purchase_number is None:
        return None
    if pr.procurement_status == ProcurementStatus.CANCELLED:
        return "CANCELLED"
    if pr.purchase_status == PurchaseStatus.PENDING_APPROVAL:
        return "PENDING"
    if pr.purchase_status != PurchaseStatus.APPROVED:
        return "DRAFT"
    return "COMPLETED" if pr.procurement_status in _ORDERED else "APPROVED"


def _stage_filters() -> dict:
    """The Purchase Requisition list's tabs as SQL, matching ``stage_of``."""

    P = PurchaseRequisition
    status = func.coalesce(P.procurement_status, "")
    live = status != ProcurementStatus.CANCELLED
    approved = P.purchase_status == PurchaseStatus.APPROVED
    return {
        "DRAFT": live & P.purchase_status.in_(PurchaseStatus.EDITABLE),
        "PENDING": live & (P.purchase_status == PurchaseStatus.PENDING_APPROVAL),
        "APPROVED": live & approved & status.notin_(_ORDERED),
        "COMPLETED": approved & status.in_(_ORDERED),
    }


def _list_scope(current_user: dict, db: Session) -> tuple[str, list]:
    """("all", []) for procurement; ("approver", conditions) for someone who
    approves, holding the list to what has been put to them. Anyone else is
    refused."""

    if any(has_permission(current_user, key, db) for key in ("procurement.read", "procurement.manage")):
        return "all", []

    me = str(current_user.get("user_id") or "")
    if not approval_chain.is_approver(me, db):
        raise HTTPException(status_code=403, detail="Permission denied. Required: procurement.read")

    step = PurchaseRequisitionApproval
    mine = db.query(step.requisition_id).filter(
        step.stage == PURCHASE_STAGE,
        or_(cast(step.approver_ids, String).like(f'%"{me}"%'), step.decided_by == as_uuid(me)),
    )
    return "approver", [PurchaseRequisition.id.in_(mine)]


def list_purchases(current_user: dict, db: Session, *, stage: str | None = None, search: str | None = None,
                   priority: str | None = None, purchase_type: str | None = None,
                   page: int = 1, size: int = 20) -> dict:
    """The Purchase Requisition page: every one for procurement, and for a
    head or manager the ones that have come to them, with the tab counts and
    the figures across the top taken over the same ones."""

    P = PurchaseRequisition
    scope, seen = _list_scope(current_user, db)
    raised = and_(P.purchase_number.isnot(None), *seen)

    def count(*where) -> int:
        return db.query(func.count(P.id)).filter(raised, *where).scalar() or 0

    stages = _stage_filters()
    counts = {name: count(condition) for name, condition in stages.items()}
    counts["ALL"] = count()

    query = db.query(P).filter(raised, *requisitions.search_filters(search, priority, purchase_type))
    if stage and stage.upper() in stages:
        query = query.filter(stages[stage.upper()])
    total = query.count()
    rows = (
        query.order_by(P.purchase_raised_at.desc(), P.id.desc())
        .offset(max(0, (page - 1) * size)).limit(min(max(size, 1), 100)).all()
    )

    month = today().replace(day=1)
    last_month = (month - timedelta(days=1)).replace(day=1)
    live = func.coalesce(P.procurement_status, "") != ProcurementStatus.CANCELLED
    draft_value = db.query(func.coalesce(func.sum(P.estimated_total), 0)).filter(raised, stages["DRAFT"]).scalar()
    return {
        "data": requisitions.serialize_many(rows, db, current_user),
        "total": total,
        "counts": counts,
        "scope": scope,
        "summary": {
            "total": count(live),
            "this_month": count(live, P.purchase_raised_at >= month),
            "last_month": count(live, P.purchase_raised_at >= last_month, P.purchase_raised_at < month),
            "draft_value": money(draft_value),
            "pending": counts["PENDING"],
            "approved": counts["APPROVED"],
        },
    }


def _is_open(pr: PurchaseRequisition) -> bool:
    return pr.status == PRStatus.APPROVED and pr.procurement_status not in _CLOSED


def _assert_open(pr: PurchaseRequisition) -> None:
    if pr.status != PRStatus.APPROVED:
        raise HTTPException(status_code=409, detail=f"{pr.pr_number} is not approved yet.")
    if pr.procurement_status in _CLOSED:
        raise HTTPException(
            status_code=409,
            detail=f"{pr.pr_number} is {pr.procurement_status.replace('_', ' ').lower()}.",
        )


def _assert_nothing_ordered(pr: PurchaseRequisition, db: Session) -> None:
    from app.services.procurement import purchase_orders

    if purchase_orders.ordered_quantities(pr.id, db):
        raise HTTPException(status_code=409, detail="Part of this request is already on a purchase order.")


# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------
def allocations(pr: PurchaseRequisition, db: Session) -> list[dict]:
    """What the stores are giving to this request: held, or already issued."""

    rows = (
        db.query(StockDocumentLine.requisition_item_id, StockDocumentLine.quantity,
                 StockDocument.status, StockDocument.doc_number, Location.location_name)
        .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
        .join(Location, Location.id == StockDocument.warehouse_id)
        .filter(StockDocument.doc_type == DEPARTMENT_ISSUE_DOC, StockDocument.requisition_id == pr.id,
                StockDocument.status.in_((DRAFT, SUBMITTED, POSTED)),
                StockDocumentLine.requisition_item_id.isnot(None))
        .order_by(StockDocument.id, StockDocumentLine.line_no)
        .all()
    )
    return [
        {"requisition_item_id": item_id, "quantity": float(quantity), "doc_number": number,
         "warehouse_name": warehouse, "issued": status == POSTED}
        for item_id, quantity, status, number, warehouse in rows
    ]


def _from_stock(rows: list[dict]) -> dict[int, float]:
    held: dict[int, float] = {}
    for row in rows:
        held[row["requisition_item_id"]] = held.get(row["requisition_item_id"], 0.0) + row["quantity"]
    return held


def committed(project_ids: list[int], db: Session, *, excluding: int | None = None) -> dict[int, float]:
    """What the purchase requisitions waiting or approved already hold of
    each project's budget."""

    P = PurchaseRequisition
    query = db.query(P.project_id, func.sum(P.estimated_total)).filter(
        P.project_id.in_(project_ids or [-1]),
        P.purchase_status.in_((PurchaseStatus.PENDING_APPROVAL, PurchaseStatus.APPROVED)),
        func.coalesce(P.procurement_status, "") != ProcurementStatus.CANCELLED,
    )
    if excluding:
        query = query.filter(P.id != excluding)
    return {project_id: money(total) for project_id, total in query.group_by(P.project_id).all()}


def summary(pr: PurchaseRequisition, db: Session, items: list[dict], project) -> dict:
    """The allocation and budget figures of a full record. Marks each of
    ``items`` with how much comes from stock and how much is to be bought."""

    rows = allocations(pr, db)
    held = _from_stock(rows)
    for item in items:
        needed = float(item["effective_quantity"] or 0)
        item["from_stock"] = held.get(item["id"], 0.0)
        item["to_procure"] = max(0.0, needed - item["from_stock"])

    budget = None
    if project is not None and project.budget is not None:
        others = committed([project.id], db, excluding=pr.id).get(project.id, 0.0)
        mine = money(pr.estimated_total) if pr.purchase_number else 0.0
        budget = {"allotted": project.budget, "used_by_others": others, "this_purchase": mine,
                  "left": money(project.budget - others - mine)}

    return {"allocations": rows, "budget": budget}


def pending_step(pr: PurchaseRequisition, db: Session) -> PurchaseRequisitionApproval | None:
    if pr.purchase_status != PurchaseStatus.PENDING_APPROVAL:
        return None
    return (
        db.query(PurchaseRequisitionApproval)
        .filter(PurchaseRequisitionApproval.requisition_id == pr.id,
                PurchaseRequisitionApproval.stage == PURCHASE_STAGE,
                PurchaseRequisitionApproval.round == pr.approval_round,
                PurchaseRequisitionApproval.decision == "PENDING")
        .first()
    )


def permissions(pr: PurchaseRequisition, current_user: dict, db: Session) -> dict:
    """What this person may do next. Each action checks again when called."""

    manage = has_permission(current_user, "procurement.manage", db)
    open_ = _is_open(pr)
    editable = pr.purchase_status in PurchaseStatus.EDITABLE
    step = pending_step(pr, db)
    return {
        "is_procurement": manage,
        "can_allocate": open_ and manage and has_permission(current_user, CREATE_DEPARTMENT_ISSUE, db)
        and (pr.purchase_status is None or editable) and not is_direct(pr),
        "can_raise_purchase": open_ and manage and pr.allocated_at is not None and pr.purchase_number is None,
        "can_edit_purchase": open_ and manage and editable,
        "can_decide_purchase": open_ and step is not None and approval_chain.may_decide(
            step.approver_ids, current_user, exclude={str(pr.purchase_raised_by)}),
        "can_create_po": open_ and manage and pr.purchase_status == PurchaseStatus.APPROVED
        and has_permission(current_user, "purchase_order.manage", db),
    }


# ----------------------------------------------------------------------
# Allocating stock
# ----------------------------------------------------------------------
def release_allocation(pr: PurchaseRequisition, reason: str, current_user: dict, db: Session) -> None:
    """Give back stock still held for this request (not what has already
    been issued). The caller commits."""

    documents = (
        db.query(StockDocument)
        .filter(StockDocument.requisition_id == pr.id, StockDocument.doc_type == DEPARTMENT_ISSUE_DOC,
                StockDocument.status == SUBMITTED, StockDocument.holds_reservation.is_(True))
        .with_for_update()
        .all()
    )
    for document in documents:
        release_document(document, db)
        document.status = REJECTED_DOC
        document.rejection_reason = reason
        document.rejected_by_name = actor(current_user, db)[1]


def release_document(document: StockDocument, db: Session) -> None:
    """Free the quantities a document holds in its store. The caller commits."""

    if not document.holds_reservation:
        return
    for line in document.lines:
        posting.release(db, document.company_id, document.warehouse_id, line.bin_id, line.sku, Decimal(line.quantity))
    document.holds_reservation = False


def allocate(pr_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseRequisition:
    """Hold stock in one store for chosen lines. Replaces what was held
    before; allocating nothing is allowed and sends everything to the PR."""

    require(current_user, "procurement.manage", db)
    require(current_user, CREATE_DEPARTMENT_ISSUE, db)
    pr = requisitions.get(pr_id, db, lock=True)
    _assert_open(pr)
    if pr.purchase_status and pr.purchase_status not in PurchaseStatus.EDITABLE:
        raise HTTPException(status_code=409, detail=f"{pr.purchase_number} has already been sent for approval.")
    _assert_nothing_ordered(pr, db)

    remarks = text(payload.get("remarks"), 2000)
    try:
        release_allocation(pr, "Allocation changed", current_user, db)
        db.flush()
        asked = _asked(payload.get("lines"))
        document = _hold(pr, payload.get("warehouse_id"), asked, remarks, current_user, db) if asked else None
    except HTTPException:
        db.rollback()
        raise

    pr.allocated_at = datetime.utcnow()
    if pr.procurement_status in (None, ProcurementStatus.AWAITING, ProcurementStatus.ASSIGNED):
        pr.procurement_status = ProcurementStatus.IN_PROGRESS
    if not pr.assigned_to:
        pr.assigned_to, pr.assigned_name = actor(current_user, db)

    held = sum((row["quantity"] for row in asked), Decimal(0))
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="Stock Allocated" if document else "Nothing Allocated From Stock", remarks=remarks,
        new={"units": float(held), "issue": document.doc_number if document else None})
    if document:
        notify(db, [str(pr.requested_by)], module=MODULE, entity_id=pr.id, action="Stock Allocated",
               message=f"{held.normalize():f} unit(s) for {pr.pr_number} are held in stock under {document.doc_number}.",
               link=requisitions.link(pr), current_user=current_user)
    db.commit()
    db.refresh(pr)
    return pr


def _asked(lines) -> list[dict]:
    """The lines with a quantity to take from stock, checked for shape."""

    asked = []
    for number, raw in enumerate(lines or [], start=1):
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail=f"Line {number} is not a line.")
        if raw.get("quantity") in (None, "", 0, "0"):
            continue
        try:
            line = DocumentLine(
                sku="-", quantity=raw.get("quantity"), serials=raw.get("serials") or [],
                requisition_item_id=raw.get("requisition_item_id"),
            )
        except ValidationError:
            raise HTTPException(status_code=400, detail=f"Line {number}: enter a quantity above zero.")
        asked.append({"item_id": line.requisition_item_id, "quantity": line.quantity, "serials": line.serials})
    return asked


def _hold(pr: PurchaseRequisition, warehouse_id, asked: list[dict], remarks: str | None,
          current_user: dict, db: Session, reason: str | None = None) -> StockDocument:
    from app.services.procurement import desk
    from app.services.stock.documents import StockDocumentService

    if not warehouse_id:
        raise HTTPException(status_code=400, detail="Choose the store to allocate from.")
    warehouse = CompanyScopeService.assert_warehouse_allowed(current_user, warehouse_id, db)
    skus = {row["requisition_item_id"]: row["sku"] for row in desk.stock_for(pr, current_user, db)}
    lines = []
    for row in asked:
        sku = skus.get(row["item_id"])
        if not sku:
            raise HTTPException(status_code=400, detail="Only a product in the catalogue can be allocated from stock.")
        lines.append(DocumentLine(sku=sku, quantity=row["quantity"], serials=row["serials"],
                                  requisition_item_id=row["item_id"]))

    company = db.query(Company).filter(Company.id == warehouse.company_id).first()
    user_id, name = actor(current_user, db)
    document = StockDocument(
        doc_number=next_reference(db, StockDocument, "doc_number", f"{(company.company_code or 'CO').upper()}-DIS"),
        doc_type=DEPARTMENT_ISSUE_DOC, company_id=warehouse.company_id, warehouse_id=warehouse.id,
        status=SUBMITTED, submitted_at=datetime.utcnow(), movement_date=today(),
        reason=reason or f"Allocated to {pr.pr_number}", remarks=remarks, created_by=user_id, created_by_name=name,
        holds_reservation=True,
    )
    db.add(document)
    # The same checks as an issue raised on the Stock page: the store's
    # company, the catalogue, serial numbers, and never more than the line
    # still needs.
    checked = StockDocumentService._department_issue_lines(
        document, SimpleNamespace(requisition_id=pr.id, lines=lines), warehouse, db)

    held = []
    for line in checked:
        # One document line per bin the quantity is held in.
        serials = list(line.serials or [])
        for balance, taken in posting.reserve(db, warehouse.company_id, warehouse.id, line.sku, Decimal(line.quantity)):
            count = int(taken) if serials else 0
            held.append(StockDocumentLine(
                line_no=len(held) + 1, sku=line.sku, product_name=line.product_name, bin_id=balance.bin_id,
                quantity=taken, serials=serials[:count] or None, stock_status=line.stock_status,
                requisition_item_id=line.requisition_item_id,
            ))
            serials = serials[count:]
    document.lines = held
    db.flush()
    return document


def issue_received(grn, current_user: dict, db: Session) -> list[dict]:
    """Goods bought for a pre-requisition, once accepted into stock, go on to
    the person who asked: an issue to them for their share is raised for the
    store to approve, as the allocation from stock was.

    Only a request that went through stock allocation is served this way
    (older requests and a procurement team's own PR have no one to hand
    over to), and never more than a line still needs - so two receipts, or
    stock already held for it, cannot hand over twice.

    A refused issue never fails the quality check. If the issue cannot be
    raised (the store is not the requisition's company's, a serial-numbered
    product came in without serial numbers) it is left undone, written to
    the request's history and sent to procurement's bell, and the store can
    still raise the issue from Stock > Department Issues. What happened for
    each request is returned, so the caller can show it.
    """

    from app.models.procurement import PurchaseOrder, PurchaseOrderItem, PurchaseRequisitionItem
    from app.services.procurement import purchase_orders

    if not grn.purchase_order_id:
        return []
    po = db.query(PurchaseOrder).filter(PurchaseOrder.id == grn.purchase_order_id).first()
    if po is None:
        return []
    # The session does not autoflush: the accepted stock must be in the
    # tables before the issue looks for it to hold.
    db.flush()

    # What the GRN accepted, per requisition: line -> quantity and serials.
    accepted: dict[int, dict[int, dict]] = {}
    for line in grn.lines:
        quantity = Decimal(line.qty_accepted or 0)
        if line.non_stock or not line.po_item_id or quantity <= 0:
            continue
        po_item = db.query(PurchaseOrderItem).filter(PurchaseOrderItem.id == line.po_item_id).first()
        if po_item is None or po_item.requisition_item_id is None:
            continue
        item = db.query(PurchaseRequisitionItem).filter(PurchaseRequisitionItem.id == po_item.requisition_item_id).first()
        if item is None:
            continue
        slot = accepted.setdefault(item.requisition_id, {}).setdefault(item.id, {"quantity": Decimal(0), "serials": []})
        slot["quantity"] += quantity
        slot["serials"] += list(line.serials or [])

    results = []
    for pr_id, lines in accepted.items():
        pr = requisitions.get(pr_id, db, lock=True)
        if (pr.allocated_at is None or is_direct(pr) or pr.status != PRStatus.APPROVED
                or pr.goods_received_at is not None):
            continue

        issued = purchase_orders.issued_quantities(pr.id, db)
        items = {item.id: item for item in pr.items}
        asked = []
        for item_id, got in lines.items():
            item = items[item_id]
            still = Decimal(str(purchase_orders.needed(item))) - Decimal(str(issued.get(item_id, 0)))
            quantity = min(got["quantity"], still)
            if quantity <= 0:
                continue
            serials = got["serials"][:int(quantity)] if got["serials"] else []
            asked.append({"item_id": item_id, "quantity": quantity, "serials": serials})
        if not asked:
            continue

        units = sum((row["quantity"] for row in asked), Decimal(0))
        remarks = f"Received on {grn.grn_number} against {po.po_number}"
        result = {"requisition_id": pr.id, "pr_number": pr.pr_number, "units": float(units),
                  "document": None, "error": None}
        try:
            # Its own savepoint: a refusal undoes the half-built issue and
            # nothing else of the quality check.
            with db.begin_nested():
                document = _hold(pr, str(grn.warehouse_id), asked, remarks, current_user, db,
                                 reason=f"Received for {pr.pr_number} on {po.po_number}")
            result["document"] = document.doc_number
            log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
                action="Issued To Requester On Receipt", remarks=remarks,
                new={"units": float(units), "issue": document.doc_number, "purchase_order": po.po_number})
            notify(db, [str(pr.requested_by)], module=MODULE, entity_id=pr.id, action="Goods Arrived",
                   message=(f"{units.normalize():f} unit(s) bought for {pr.pr_number} have arrived; the store is "
                            f"issuing them to you under {document.doc_number}."),
                   link=requisitions.link(pr), current_user=current_user)
        except HTTPException as error:
            result["error"] = str(error.detail)
            log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
                action="Issue On Receipt Not Raised", remarks=result["error"],
                new={"units": float(units), "grn": grn.grn_number, "purchase_order": po.po_number})
            owner = [str(pr.assigned_to)] if pr.assigned_to else []
            notify(db, owner, module=MODULE, entity_id=pr.id, action="Issue On Receipt Not Raised",
                   message=(f"Goods for {pr.pr_number} were accepted on {grn.grn_number} but could not be issued to "
                            f"the requester: {result['error']} Raise the issue from Stock > Department Issues."),
                   link=requisitions.link(pr), current_user=current_user)
        results.append(result)
    return results


# ----------------------------------------------------------------------
# The purchase requisition
# ----------------------------------------------------------------------
def raise_purchase(pr_id: int, current_user: dict, db: Session) -> PurchaseRequisition:
    """Open the PR for what stock does not cover. Asked twice, it is the
    same PR."""

    require(current_user, "procurement.manage", db)
    pr = requisitions.get(pr_id, db, lock=True)
    if pr.purchase_number:
        db.rollback()
        return requisitions.get(pr_id, db)
    _assert_open(pr)
    if pr.allocated_at is None:
        raise HTTPException(status_code=409, detail="Allocate stock first; the PR is for what stock does not cover.")
    _assert_nothing_ordered(pr, db)
    if not _to_buy(pr, db):
        raise HTTPException(status_code=409, detail="Everything is covered from stock; there is nothing to buy.")

    pr.purchase_number = next_reference(db, PurchaseRequisition, "purchase_number", "PR")
    pr.purchase_status = PurchaseStatus.DRAFT
    pr.purchase_raised_by, pr.purchase_raised_name = actor(current_user, db)
    pr.purchase_raised_at = datetime.utcnow()
    pr.estimated_total = _total(pr, db)
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="Purchase Requisition Raised", new={"purchase": pr.purchase_number})
    db.commit()
    db.refresh(pr)
    return pr


def _to_buy(pr: PurchaseRequisition, db: Session) -> list[tuple]:
    """(line, quantity) for each line stock does not cover in full."""

    from app.services.procurement import purchase_orders

    held = _from_stock(allocations(pr, db))
    out = []
    for item in pr.items:
        quantity = float(purchase_orders.needed(item)) - held.get(item.id, 0.0)
        if quantity > 0:
            out.append((item, quantity))
    return out


def _total(pr: PurchaseRequisition, db: Session) -> float:
    total = 0.0
    buying = {item.id: quantity for item, quantity in _to_buy(pr, db)}
    for item in pr.items:
        quantity = buying.get(item.id, 0.0)
        item.est_total = money(quantity * (item.est_unit_price or 0) * (1 + (item.tax_percent or 0) / 100))
        total += item.est_total
    return money(total)


def _amount(value, field: str, *, ceiling: float) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} must be a number.")
    # Written this way round so "nan" is refused too.
    if not 0 <= number <= ceiling:
        raise HTTPException(status_code=400, detail=f"{field} is out of range.")
    return number


def save_purchase(pr_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseRequisition:
    """The PR's quantities, tax, estimated prices and delivery addresses."""

    require(current_user, "procurement.manage", db)
    pr = requisitions.get(pr_id, db, lock=True)
    _assert_open(pr)
    if pr.purchase_status not in PurchaseStatus.EDITABLE:
        raise HTTPException(status_code=409, detail="This purchase requisition can no longer be changed.")

    stores = {w["id"]: w for w in masters.delivery_warehouses(current_user, db)
              if w["company_id"] == str(pr.company_id)}
    items = {item.id: item for item in pr.items}
    held = _from_stock(allocations(pr, db))

    try:
        for raw in payload.get("items") or []:
            item = items.get(raw.get("id")) if isinstance(raw, dict) else None
            if item is None:
                raise HTTPException(status_code=400, detail="That line is not on this requisition.")
            name = item.product_name
            if "quantity" in raw:
                quantity = _amount(raw.get("quantity"), f"{name}: quantity", ceiling=1e9)
                if not quantity:
                    raise HTTPException(status_code=400, detail=f"{name}: the quantity to buy must be above zero.")
                needed = held.get(item.id, 0.0) + quantity
                changed = needed != float(item.quantity)
                item.approved_quantity = needed if changed else None
                item.quantity_change_reason = "Changed on the purchase requisition" if changed else None
            if "est_unit_price" in raw:
                item.est_unit_price = _amount(raw.get("est_unit_price"), f"{name}: estimated price", ceiling=1e11)
            if "tax_percent" in raw:
                item.tax_percent = _amount(raw.get("tax_percent"), f"{name}: tax %", ceiling=100)
            if any(k in raw for k in ("delivery_location_id", "delivery_location", "delivery_address", "delivery_parts")):
                _set_delivery(item, raw, stores)
    except HTTPException:
        db.rollback()
        raise

    pr.estimated_total = _total(pr, db)
    db.commit()
    db.refresh(pr)
    return pr


#: An Indian PIN code: six digits, not starting with 0.
PINCODE = re.compile(r"^[1-9]\d{5}$")
#: A postal code anywhere else: letters and digits, with spaces or hyphens.
POSTCODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 -]{1,11}$")
#: The parts of a typed-in address, and which of them a send needs. A country
#: is kept too when one is sent.
ADDRESS_PARTS = ("line1", "line2", "city", "state", "pincode")
ADDRESS_REQUIRED = ("line1", "city", "state", "pincode")


def _address_parts(item, raw) -> dict | None:
    """The parts of a typed-in address, checked, or None when none were sent.
    A part left empty is kept empty (a draft may be half done); a PIN code that
    is filled in must be one."""

    if raw in (None, "", {}):
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail=f"{item.product_name}: the delivery address is not valid.")
    parts = {key: text(raw.get(key)) or "" for key in ADDRESS_PARTS}
    too_long = [key for key, value in parts.items() if len(value) > 200]
    if too_long:
        raise HTTPException(
            status_code=400,
            detail=f"{item.product_name}: the delivery address {too_long[0].replace('line', 'line ')} is longer than 200 characters.",
        )
    # A country on its own is no address: the form starts with one chosen.
    if not any(parts.values()):
        return None
    country = text(raw.get("country"), 100)
    if country:
        parts["country"] = country
    in_india = (country or "India").lower() == "india"
    if parts["pincode"] and not (PINCODE if in_india else POSTCODE).match(parts["pincode"]):
        problem = "a PIN code is six digits, not starting with 0." if in_india else "the ZIP code is not valid."
        raise HTTPException(status_code=400, detail=f"{item.product_name}: {problem}")
    return parts


def _address_text(parts: dict) -> str:
    """The parts laid out as an address: line 1, line 2, then city, state - PIN,
    country."""

    place = ", ".join(p for p in (parts["city"], parts["state"]) if p)
    if parts["pincode"]:
        place = f"{place} - {parts['pincode']}" if place else parts["pincode"]
    place = ", ".join(p for p in (place, parts.get("country")) if p)
    return "\n".join(p for p in (parts["line1"], parts["line2"], place) if p)


def _set_delivery(item, raw: dict, stores: dict) -> None:
    store_id = text(raw.get("delivery_location_id"), 60)
    if store_id and store_id not in stores:
        raise HTTPException(status_code=400, detail=f"{item.product_name}: choose a warehouse from the list.")
    store = stores.get(store_id)
    item.delivery_location_id = store_id if store else None
    item.delivery_location = store["name"] if store else text(raw.get("delivery_location"), 300)
    # A warehouse brings its own address; any other is typed in as parts, or
    # (older callers) as one block of text. It need not be given a name.
    parts = None if store else _address_parts(item, raw.get("delivery_parts"))
    item.delivery_parts = parts
    if parts:
        item.delivery_address = _address_text(parts)[:600]
    else:
        item.delivery_address = text(raw.get("delivery_address"), 600) or (store["address"][:600] if store else None)


def submit_purchase(pr_id: int, current_user: dict, db: Session, remarks: str | None = None) -> PurchaseRequisition:
    require(current_user, "procurement.manage", db)
    pr = requisitions.get(pr_id, db, lock=True)
    _assert_open(pr)
    if pr.purchase_status not in PurchaseStatus.EDITABLE:
        raise HTTPException(status_code=409, detail="This purchase requisition has already been sent.")
    _send(pr, text(remarks, 2000), current_user, db)
    db.commit()
    db.refresh(pr)
    return pr


def _send(pr: PurchaseRequisition, remarks: str | None, current_user: dict, db: Session) -> None:
    """Put the PR in front of its approvers, by amount. The caller commits."""

    buying = _to_buy(pr, db)
    problems = [] if buying else ["Everything is covered from stock; there is nothing to buy."]
    for item, _ in buying:
        if not item.est_unit_price:
            problems.append(f"{item.product_name}: enter the estimated price.")
        if not item.delivery_address:
            problems.append(f"{item.product_name}: enter the delivery address.")
        elif item.delivery_parts and not all(item.delivery_parts.get(k) for k in ADDRESS_REQUIRED):
            problems.append(f"{item.product_name}: complete the delivery address (street address, PIN code, city and state).")
    if problems:
        raise HTTPException(status_code=400, detail=" ".join(problems))

    pr.estimated_total = _total(pr, db)
    raiser = user_row(pr.purchase_raised_by, db)
    exclude = {str(pr.purchase_raised_by), str(current_user.get("user_id"))}
    chain = approval_chain.build(
        masters.steps_for_amount(pr.estimated_total, db),
        requester_id=raiser.id if raiser else None,
        department_id=raiser.department_id if raiser else None,
        exclude=exclude, db=db, company_id=pr.company_id,
    )
    approval_chain.assert_decidable(chain, exclude, db)

    pr.approval_round = (pr.approval_round or 0) + 1
    rows = [PurchaseRequisitionApproval(requisition_id=pr.id, round=pr.approval_round, stage=PURCHASE_STAGE, **row)
            for row in chain]
    db.add_all(rows)
    pr.current_level = rows[0].level
    pr.purchase_status = PurchaseStatus.PENDING_APPROVAL
    pr.purchase_submitted_at = datetime.utcnow()

    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="PR Sent For Approval", remarks=remarks,
        new={"purchase": pr.purchase_number, "chain": [ApprovalStep.label(r.step) for r in rows]})
    notify(db, approval_chain.people(rows[0].approver_ids, db, exclude=exclude), module=MODULE, entity_id=pr.id,
           action="Purchase Requisition For Your Approval",
           message=f"{pr.purchase_number}: estimated Rs. {pr.estimated_total:,.2f}.",
           link=link(pr), current_user=current_user)


def save_direct(payload: dict, current_user: dict, db: Session, pr_id: int | None = None) -> PurchaseRequisition:
    """Procurement's own purchase requisition (Add Purchase Requisition): no
    pre-requisition and no stock step. Saved as a draft, or sent for approval
    in the same write, so a refused send saves nothing."""

    require(current_user, "procurement.manage", db)

    if pr_id is None:
        me = user_row(current_user.get("user_id"), db)
        if me is None:
            raise HTTPException(status_code=401, detail="Sign in again.")
        number = next_reference(db, PurchaseRequisition, "purchase_number", "PR")
        pr = requisitions.approved_record(number, me, current_user, db)
        pr.purchase_number, pr.purchase_status = number, PurchaseStatus.DRAFT
        pr.purchase_raised_by, pr.purchase_raised_name = me.id, full_name(me)
        pr.purchase_raised_at = datetime.utcnow()
        db.add(pr)
        action = "Purchase Requisition Raised"
    else:
        pr = requisitions.get(pr_id, db, lock=True)
        if not is_direct(pr):
            raise HTTPException(status_code=409, detail="This purchase requisition is changed on its own page.")
        _assert_open(pr)
        if pr.purchase_status not in PurchaseStatus.EDITABLE:
            raise HTTPException(status_code=409, detail="This purchase requisition can no longer be changed.")
        _assert_nothing_ordered(pr, db)
        action = "Purchase Requisition Updated"

    # The form offers the same types as a pre-requisition. A draft saved
    # earlier under another type keeps it until it is changed.
    chosen = (text(payload.get("purchase_type")) or "").upper()
    if chosen and chosen not in PRE_REQUISITION_TYPES and chosen != pr.purchase_type:
        db.rollback()
        raise HTTPException(status_code=400, detail="Requisition type is Stock, Project, Production or Others.")

    send = bool(payload.get("submit"))
    remarks = text(payload.get("remarks"), 2000)
    try:
        requisitions.apply_priced(pr, payload, current_user, db)
        stores = {w["id"]: w for w in masters.delivery_warehouses(current_user, db)
                  if w["company_id"] == str(pr.company_id)}
        for item, raw in zip(pr.items, payload.get("items") or []):
            _set_delivery(item, raw, stores)
        db.flush()
        pr.estimated_total = _total(pr, db)
        log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
            action=action, remarks=None if send else remarks, new={"purchase": pr.purchase_number})
        if send:
            requisitions.assert_complete(pr, db, current_user, purchase=True)
            _send(pr, remarks, current_user, db)
    except HTTPException:
        db.rollback()
        raise

    db.commit()
    db.refresh(pr)
    return pr


def withdraw(pr: PurchaseRequisition, db: Session) -> None:
    """A cancelled request's purchase requisition waits on nobody. The caller
    commits."""

    if pr.purchase_status != PurchaseStatus.PENDING_APPROVAL:
        return
    for step in (
        db.query(PurchaseRequisitionApproval)
        .filter(PurchaseRequisitionApproval.requisition_id == pr.id,
                PurchaseRequisitionApproval.stage == PURCHASE_STAGE,
                PurchaseRequisitionApproval.round == pr.approval_round,
                PurchaseRequisitionApproval.decision.in_(("PENDING", "WAITING")))
        .all()
    ):
        step.decision = "SKIPPED"
    pr.purchase_status = PurchaseStatus.DRAFT
    pr.current_level = None


def decide_purchase(pr_id: int, decision: str, remarks: str | None, current_user: dict,
                    db: Session) -> PurchaseRequisition:
    """Approve or reject the PR's waiting step. A rejected PR goes back to
    procurement to change and send again."""

    decision = (decision or "").upper()
    if decision not in ("APPROVE", "REJECT"):
        raise HTTPException(status_code=400, detail="Approve or reject.")
    remarks = text(remarks, 2000)
    if decision == "REJECT" and not remarks:
        raise HTTPException(status_code=400, detail="Say why it is rejected.")

    pr = requisitions.get(pr_id, db, lock=True)
    step = pending_step(pr, db)
    if step is None:
        raise HTTPException(status_code=409, detail="This purchase requisition is not waiting on an approval.")
    _assert_open(pr)
    raiser = {str(pr.purchase_raised_by)}
    if not approval_chain.may_decide(step.approver_ids, current_user, exclude=raiser):
        raise HTTPException(status_code=403, detail="This purchase requisition is not waiting on you.")

    step.decided_by, step.decided_by_name = actor(current_user, db)
    step.decided_at = datetime.utcnow()
    step.remarks = remarks
    label = ApprovalStep.label(step.step)
    later = (
        db.query(PurchaseRequisitionApproval)
        .filter(PurchaseRequisitionApproval.requisition_id == pr.id,
                PurchaseRequisitionApproval.round == pr.approval_round,
                PurchaseRequisitionApproval.level > step.level)
        .order_by(PurchaseRequisitionApproval.level)
        .all()
    )

    if decision == "APPROVE" and later:
        step.decision = "APPROVED"
        later[0].decision = "PENDING"
        pr.current_level = later[0].level
        log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
            action=f"PR Approved By {label}", remarks=remarks, new={"next": ApprovalStep.label(later[0].step)})
        notify(db, approval_chain.people(later[0].approver_ids, db, exclude=raiser), module=MODULE,
               entity_id=pr.id, action="Purchase Requisition For Your Approval",
               message=f"{pr.purchase_number} was approved by {step.decided_by_name} and now needs yours.",
               link=link(pr), current_user=current_user)
    else:
        approved = decision == "APPROVE"
        step.decision = "APPROVED" if approved else "REJECTED"
        for row in later:
            row.decision = "SKIPPED"
        pr.current_level = None
        pr.purchase_status = PurchaseStatus.APPROVED if approved else PurchaseStatus.RETURNED
        pr.purchase_approved_at = datetime.utcnow() if approved else None
        action = "PR Approved" if approved else "PR Rejected"
        log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
            action=action, remarks=remarks, new={"purchase": pr.purchase_number})
        notify(db, [str(pr.purchase_raised_by)], module=MODULE, entity_id=pr.id, action=action,
               message=f"{pr.purchase_number}: {remarks or 'approved; a purchase order can be raised.'}",
               link=link(pr), current_user=current_user)

    db.commit()
    db.refresh(pr)
    return pr
