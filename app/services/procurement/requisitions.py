"""The purchase requisition: what an employee needs, confirmed by their manager.

The requester says what is needed, how many and by when - not the price;
pricing is procurement's, from the vendors' quotations. So a requisition
is approved by the requester's reporting manager alone, and the amount
bands of the approval matrix are applied to the purchase order instead
(see purchase_orders.py), once the price is known.

Returning a PR for correction ends that round; the next submission starts
another, and both stay on record. Where the requester has no manager the
super admins decide. Nobody ever decides a step on their own PR.

Procurement may also raise a requisition directly (create_direct): it is
their own need-to-buy, so it goes straight to the desk without a manager's
approval.
"""

from datetime import date, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import String, cast, func, or_
from sqlalchemy.orm import Session

from app.core.procurement import (
    PRE_REQUISITION_TYPES,
    PRIORITIES,
    PRIORITY_LABELS,
    PURCHASE_STAGE,
    PURCHASE_TYPES,
    ApprovalStep,
    PRStatus,
    ProcurementStatus,
    PurchaseStatus,
)
from app.core.timezone import iso
from app.models.location import Location
from app.models.procurement import (
    Department,
    Project,
    PurchaseRequisition,
    PurchaseRequisitionApproval,
    PurchaseRequisitionItem,
    Vendor,
)
from app.models.user import User
from app.services.company_scope_service import CompanyScopeService
from app.services.procurement import approval_chain, masters
from app.services.procurement.common import (
    activity_rows,
    actor,
    as_uuid,
    attachments,
    can_link_sales_order,
    full_name,
    has_permission,
    holders_of,
    is_super_admin,
    log,
    may_raise_requisition,
    money,
    names_for,
    notify,
    next_reference,
    text,
    today,
    user_row,
)

MODULE = "purchase_requisition"


def assert_purchase_approved(pr: PurchaseRequisition) -> None:
    """Once a purchase requisition has been raised, nothing is ordered
    until it is approved."""

    if pr.purchase_number and pr.purchase_status != PurchaseStatus.APPROVED:
        waiting = "waiting for approval" if pr.purchase_status == PurchaseStatus.PENDING_APPROVAL else "not approved"
        raise HTTPException(status_code=409, detail=f"{pr.purchase_number} is {waiting}. A purchase order can be raised once it is approved.")


def link(pr: PurchaseRequisition) -> str:
    return f"/procurement/requisitions/{pr.id}"


def type_label(pr: PurchaseRequisition) -> str:
    """The purchase type in words; "Others" says which other."""

    if pr.purchase_type == "OTHER" and pr.purchase_type_other:
        return f"Others: {pr.purchase_type_other}"
    return PURCHASE_TYPES.get(pr.purchase_type, pr.purchase_type)


def lines_from_order(order) -> list[dict]:
    """A sales order's products as requisition lines: what is to be bought
    for it. Prices stay behind - a requisition carries none."""

    lines = []
    for raw in order.items or []:
        if not isinstance(raw, dict):
            continue
        name = text(raw.get("product") or raw.get("description") or raw.get("item"), 300)
        if not name:
            continue
        quantity = raw.get("quantity_case")
        if quantity is None:
            quantity = raw.get("qty")
        note = text(raw.get("description"))
        lines.append({
            "product_name": name,
            "sku": text(raw.get("sku"), 100) or "",
            "model": text(raw.get("model"), 150) or "",
            "specification": note if note and note != name else "",
            "uom": text(raw.get("uom") or raw.get("unit"), 30) or "Nos",
            "quantity": quantity,
        })
    return lines


# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------
def get(pr_id: int, db: Session, *, lock: bool = False) -> PurchaseRequisition:
    query = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == pr_id)
    if lock:
        query = query.with_for_update()
    pr = query.first()
    if pr is None:
        raise HTTPException(status_code=404, detail="Purchase requisition not found.")
    return pr


def approvals(pr: PurchaseRequisition, db: Session) -> list[PurchaseRequisitionApproval]:
    return (
        db.query(PurchaseRequisitionApproval)
        .filter(PurchaseRequisitionApproval.requisition_id == pr.id)
        .order_by(PurchaseRequisitionApproval.round, PurchaseRequisitionApproval.level)
        .all()
    )


def pending_step(pr: PurchaseRequisition, db: Session) -> PurchaseRequisitionApproval | None:
    if pr.status != PRStatus.PENDING_APPROVAL:
        return None
    return (
        db.query(PurchaseRequisitionApproval)
        .filter(
            PurchaseRequisitionApproval.requisition_id == pr.id,
            PurchaseRequisitionApproval.round == pr.approval_round,
            PurchaseRequisitionApproval.decision == "PENDING",
        )
        .first()
    )


def may_decide(step: PurchaseRequisitionApproval | None, pr: PurchaseRequisition, current_user: dict) -> bool:
    """Whether this person may decide the step the PR is waiting on: someone
    named on it, or a super admin standing in - never the requester."""

    if step is None:
        return False
    return approval_chain.may_decide(step.approver_ids, current_user, exclude={str(pr.requested_by)})


def assert_can_view(pr: PurchaseRequisition, current_user: dict, db: Session) -> None:
    """The requester, their managers, everyone on the chain, and procurement
    once it is approved."""

    if is_super_admin(current_user):
        return

    me = str(current_user.get("user_id") or "")

    if me == str(pr.requested_by):
        return

    for step in approvals(pr, db):
        if me in [str(i) for i in step.approver_ids or []] or me == str(step.decided_by or ""):
            return

    if pr.status == PRStatus.APPROVED and has_permission(current_user, "procurement.read", db):
        return

    from app.services.hierarchy_service import HierarchyService

    if HierarchyService.can_see_user(current_user, pr.requested_by, db):
        return

    raise HTTPException(status_code=403, detail="This requisition is not yours to see.")


def stage_of(pr: PurchaseRequisition) -> str:
    """Where the request stands, as the list's tabs sort it. Kept in step
    with ``_stage_filters``."""

    if pr.status == PRStatus.DRAFT:
        return "DRAFT"
    if pr.status in (PRStatus.RETURNED, PRStatus.REJECTED):
        return "REJECTED"
    if pr.status == PRStatus.PENDING_APPROVAL or pr.purchase_status == PurchaseStatus.PENDING_APPROVAL:
        return "PENDING"
    if pr.status != PRStatus.APPROVED:
        return pr.status
    if pr.procurement_status == ProcurementStatus.CANCELLED:
        return "CANCELLED"
    # A request that went through stock allocation closes when its requester
    # confirms the goods; older ones close with procurement.
    if pr.procurement_status in (ProcurementStatus.PO_GENERATED, ProcurementStatus.COMPLETED) and (
            pr.allocated_at is None or pr.goods_received_at is not None):
        return "COMPLETED"
    untouched = (ProcurementStatus.AWAITING, ProcurementStatus.ASSIGNED, None)
    if pr.allocated_at is None and pr.purchase_number is None and pr.procurement_status in untouched:
        return "NEW"
    return "APPROVED"


def _stage_filters() -> dict:
    """The list tabs as SQL, matching ``stage_of``."""

    P = PurchaseRequisition
    settled = (P.status == PRStatus.APPROVED) & or_(
        P.purchase_status.is_(None), P.purchase_status != PurchaseStatus.PENDING_APPROVAL)
    return {
        "NEW": settled & P.allocated_at.is_(None) & P.purchase_number.is_(None) & or_(
            P.procurement_status.is_(None),
            P.procurement_status.in_((ProcurementStatus.AWAITING, ProcurementStatus.ASSIGNED))),
        "DRAFT": P.status == PRStatus.DRAFT,
        "REJECTED": P.status.in_((PRStatus.RETURNED, PRStatus.REJECTED)),
        "PENDING": or_(P.status == PRStatus.PENDING_APPROVAL,
                       (P.status == PRStatus.APPROVED) & (P.purchase_status == PurchaseStatus.PENDING_APPROVAL)),
        "COMPLETED": settled & P.procurement_status.in_(
            (ProcurementStatus.PO_GENERATED, ProcurementStatus.COMPLETED)) & or_(
            P.allocated_at.is_(None), P.goods_received_at.isnot(None)),
    }


def serialize_item(item: PurchaseRequisitionItem) -> dict:
    return {
        "id": item.id,
        "line_no": item.line_no,
        "product_name": item.product_name,
        "sku": item.sku,
        "category": item.category,
        "brand": item.brand,
        "model": item.model,
        "description": item.description,
        "specification": item.specification,
        "uom": item.uom,
        "quantity": item.quantity,
        "approved_quantity": item.approved_quantity,
        "effective_quantity": item.approved_quantity if item.approved_quantity is not None else item.quantity,
        "quantity_change_reason": item.quantity_change_reason,
        "est_unit_price": item.est_unit_price,
        "tax_percent": item.tax_percent,
        "est_total": item.est_total,
        "required_date": item.required_date.isoformat() if item.required_date else None,
        "preferred_vendor_id": item.preferred_vendor_id,
        "rfq_vendor_ids": item.rfq_vendor_ids or [],
        "remarks": item.remarks,
        "attachments": item.attachments or [],
        "delivery_location_id": str(item.delivery_location_id) if item.delivery_location_id else None,
        "delivery_location": item.delivery_location,
        "delivery_address": item.delivery_address,
        "delivery_parts": item.delivery_parts,
        # Field by field, for reading. A warehouse line is filled in by
        # _lay_out_warehouses, since only its text is stored.
        "delivery_fields": item.delivery_parts,
    }


def _lay_out_warehouses(items: list[dict], db: Session) -> None:
    """A line delivered to a warehouse keeps the address as text. Its fields
    are read from the warehouse's record - only while that record still says
    the same, so an old requisition never shows an address it was not sent to."""

    wanted = {UUID(i["delivery_location_id"]) for i in items if i["delivery_location_id"] and not i["delivery_fields"]}
    if not wanted:
        return
    found = {str(w.id): w for w in db.query(Location).filter(Location.id.in_(wanted)).all()}
    for item in items:
        store = found.get(item["delivery_location_id"])
        if store and item["delivery_address"] == masters.warehouse_address(store)[:600].strip():
            item["delivery_fields"] = masters.warehouse_parts(store)


def serialize_project(project: Project | None) -> dict | None:
    if project is None:
        return None
    return {
        "id": project.id,
        "project_code": project.project_code,
        "name": project.name,
        "budget": project.budget,
        "created_at": iso(project.created_at),
    }


def serialize_step(step: PurchaseRequisitionApproval, db: Session) -> dict:
    # The label is written when the chain is built; names are looked up
    # only for a row that somehow has none.
    names = [] if step.approver_label else names_for(step.approver_ids, db)
    return {
        "id": step.id,
        "stage": step.stage,
        "round": step.round,
        "level": step.level,
        "step": step.step,
        "step_label": ApprovalStep.label(step.step),
        "approver_ids": [str(i) for i in step.approver_ids or []],
        "approver_label": step.approver_label or (", ".join(names) if names else "Super admins"),
        "decision": step.decision,
        "decided_by": str(step.decided_by) if step.decided_by else None,
        "decided_by_name": step.decided_by_name,
        "decided_at": iso(step.decided_at),
        "remarks": step.remarks,
    }


def _pending_days(pr: PurchaseRequisition) -> int:
    since = pr.submitted_at or pr.created_at
    return max(0, (datetime.utcnow() - since).days) if since else 0


_UNSET = object()


def serialize(pr: PurchaseRequisition, db: Session, current_user: dict | None = None, *, full: bool = True,
              step=_UNSET, item_count: int | None = None, requester=_UNSET) -> dict:
    """One requisition. A list passes ``step`` and ``item_count`` already
    looked up for the whole page (serialize_many), so a row costs no
    queries of its own."""

    from app.services.procurement import purchase_request

    if step is _UNSET:
        step = pending_step(pr, db) or purchase_request.pending_step(pr, db)
    if requester is _UNSET:
        requester = user_row(pr.requested_by, db)
    data = {
        "id": pr.id,
        "pr_number": pr.pr_number,
        "pr_date": iso(pr.pr_date),
        "requested_by": str(pr.requested_by),
        "requester_name": pr.requester_name,
        "requester_email": requester.email if requester else None,
        "requester_location": requester.location if requester else None,
        "employee_id": pr.employee_id,
        "designation": pr.designation,
        "department_id": pr.department_id,
        "department_name": pr.department_name,
        "cost_center_id": pr.cost_center_id,
        "cost_center_code": pr.cost_center_code,
        "company_id": str(pr.company_id) if pr.company_id else None,
        "company_name": pr.company_name,
        "reporting_manager_id": str(pr.reporting_manager_id) if pr.reporting_manager_id else None,
        "reporting_manager_name": pr.reporting_manager_name,
        "purchase_type": pr.purchase_type,
        "purchase_type_other": pr.purchase_type_other,
        "purchase_type_label": type_label(pr),
        "priority": pr.priority,
        "priority_label": PRIORITY_LABELS.get(pr.priority, pr.priority),
        "required_by": pr.required_by.isoformat() if pr.required_by else None,
        "currency": pr.currency,
        "sales_order_id": pr.sales_order_id,
        "sales_order_number": pr.sales_order_number,
        "customer_name": pr.customer_name,
        "project_code": pr.project_code,
        "linked_record": pr.linked_record,
        "delivery_location": pr.delivery_location,
        "delivery_location_id": str(pr.delivery_location_id) if pr.delivery_location_id else None,
        "delivery_address": pr.delivery_address,
        "purpose": pr.purpose,
        "remarks": pr.remarks,
        "budget_code": pr.budget_code,
        "budget_available": pr.budget_available,
        "budgeted": pr.budgeted,
        "preferred_vendor_id": pr.preferred_vendor_id,
        "preferred_vendor_name": pr.preferred_vendor_name,
        "preferred_vendor_reason": pr.preferred_vendor_reason,
        "alternatives_considered": pr.alternatives_considered,
        "special_requirements": pr.special_requirements,
        "attachments": pr.attachments or [],
        "estimated_total": pr.estimated_total,
        "status": pr.status,
        "stage": stage_of(pr),
        "project_id": pr.project_id,
        "allocated_at": iso(pr.allocated_at),
        "goods_received_at": iso(pr.goods_received_at),
        "goods_received_name": pr.goods_received_name,
        "purchase_number": pr.purchase_number,
        "purchase_status": pr.purchase_status,
        "purchase_stage": purchase_request.stage_of(pr),
        "direct": purchase_request.is_direct(pr),
        "purchase_raised_name": pr.purchase_raised_name,
        "purchase_raised_at": iso(pr.purchase_raised_at),
        "purchase_submitted_at": iso(pr.purchase_submitted_at),
        "purchase_approved_at": iso(pr.purchase_approved_at),
        "approval_round": pr.approval_round,
        "current_level": pr.current_level,
        "submitted_at": iso(pr.submitted_at),
        "approved_at": iso(pr.approved_at),
        "resubmitted": pr.resubmitted,
        "procurement_status": pr.procurement_status,
        "procurement_since": iso(pr.procurement_since),
        "assigned_to": str(pr.assigned_to) if pr.assigned_to else None,
        "assigned_name": pr.assigned_name,
        "item_count": item_count if item_count is not None else len(pr.items or []),
        "pending_days": _pending_days(pr),
        "waiting_on": serialize_step(step, db) if step else None,
        "created_at": iso(pr.created_at),
    }

    if current_user is not None:
        mine = str(current_user.get("user_id") or "") == str(pr.requested_by)
        data["can_edit"] = mine and pr.status in PRStatus.EDITABLE
        data["can_cancel"] = mine and pr.status in (*PRStatus.EDITABLE, PRStatus.PENDING_APPROVAL)
        data["can_decide"] = step is not None and step.stage != PURCHASE_STAGE and may_decide(step, pr, current_user)
        data["is_requester"] = mine
        data["can_receive"] = mine and awaiting_receipt(pr)
        if full:
            data.update(purchase_request.permissions(pr, current_user, db))

    if full:
        # Requisitions raised before the cost centre followed the
        # department have none stored: read it from the department.
        if not pr.cost_center_code and pr.department_id:
            department = db.query(Department).filter(Department.id == pr.department_id).first()
            data["cost_center_code"] = _cost_center(department)
        data["items"] = [serialize_item(i) for i in pr.items or []]
        _lay_out_warehouses(data["items"], db)
        project = db.query(Project).filter(Project.id == pr.project_id).first() if pr.project_id else None
        data["project"] = serialize_project(project)
        data.update(purchase_request.summary(pr, db, data["items"], project))
        # The vendors asked to quote, by name, in one lookup for all lines.
        asked = {v for i in pr.items or [] for v in (i.rfq_vendor_ids or [])}
        if asked:
            names = dict(db.query(Vendor.id, Vendor.name).filter(Vendor.id.in_(asked)).all())
            for row in data["items"]:
                row["rfq_vendors"] = [{"id": v, "name": names.get(v, f"#{v}")} for v in row["rfq_vendor_ids"]]
        data["approvals"] = [serialize_step(s, db) for s in approvals(pr, db)]
        data["procurement_remarks"] = pr.procurement_remarks
        data["internal_notes"] = pr.internal_notes or []
        data["activity"] = activity_rows(db, requisition_id=pr.id)

    return data


def serialize_many(prs: list[PurchaseRequisition], db: Session, current_user: dict | None = None) -> list[dict]:
    """A page of requisitions in three queries rather than three per row:
    the pending steps and the line counts are read for all of them at once."""

    from sqlalchemy import func

    ids = [pr.id for pr in prs]
    if not ids:
        return []
    rounds = {pr.id: pr.approval_round for pr in prs if pr.status == PRStatus.PENDING_APPROVAL}
    steps = {}
    if rounds:
        for row in db.query(PurchaseRequisitionApproval).filter(
            PurchaseRequisitionApproval.requisition_id.in_(list(rounds)),
            PurchaseRequisitionApproval.decision == "PENDING",
        ).all():
            if rounds.get(row.requisition_id) == row.round:
                steps[row.requisition_id] = row
    counts = dict(
        db.query(PurchaseRequisitionItem.requisition_id, func.count(PurchaseRequisitionItem.id))
        .filter(PurchaseRequisitionItem.requisition_id.in_(ids))
        .group_by(PurchaseRequisitionItem.requisition_id).all()
    )
    purchase_waiting = {pr.id: pr.approval_round for pr in prs
                        if pr.purchase_status == PurchaseStatus.PENDING_APPROVAL}
    if purchase_waiting:
        for row in db.query(PurchaseRequisitionApproval).filter(
            PurchaseRequisitionApproval.requisition_id.in_(list(purchase_waiting)),
            PurchaseRequisitionApproval.stage == PURCHASE_STAGE,
            PurchaseRequisitionApproval.decision == "PENDING",
        ).all():
            if purchase_waiting.get(row.requisition_id) == row.round:
                steps[row.requisition_id] = row
    people = {u.id: u for u in db.query(User).filter(User.id.in_([pr.requested_by for pr in prs])).all()}
    return [
        serialize(pr, db, current_user, full=False, step=steps.get(pr.id), item_count=counts.get(pr.id, 0),
                  requester=people.get(pr.requested_by))
        for pr in prs
    ]


# ----------------------------------------------------------------------
# Writing a draft
# ----------------------------------------------------------------------
def _date(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} is not a date.")


def _number(value, field: str, *, positive: bool = False, allow_none: bool = True) -> float | None:
    if value in (None, ""):
        if allow_none:
            return None
        raise HTTPException(status_code=400, detail=f"{field} is required.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} must be a number.")
    if number < 0 or (positive and number <= 0):
        raise HTTPException(status_code=400, detail=f"{field} must be greater than zero.")
    return number


def _cost_center(department: Department | None) -> str | None:
    return (department.code or department.name)[:60] if department else None


def _apply_delivery(pr: PurchaseRequisition, payload: dict, current_user: dict, db: Session) -> None:
    """Where it goes, and so which company it is for.

    A warehouse is looked up here, so its name and its company come from the
    record rather than from what was sent. For anywhere else the company is
    the form's choice, else the one picked at the top, else the only one.
    """

    stores = {w["id"]: w for w in masters.delivery_warehouses(current_user, db)}
    store_id = text(payload.get("delivery_location_id"), 60)
    if store_id and store_id not in stores:
        raise HTTPException(status_code=400, detail="Choose a delivery warehouse from the list.")
    store = stores.get(store_id)

    pr.delivery_location_id = UUID(store_id) if store else None
    pr.delivery_location = store["name"] if store else text(payload.get("delivery_location"), 300)
    pr.delivery_address = text(payload.get("delivery_address"), 600) or (store["address"][:600] if store else None)

    if store:
        _set_company(pr, store["company_id"], current_user, db)
    else:
        _apply_company(pr, payload.get("company_id"), current_user, db)


def _apply_company(pr: PurchaseRequisition, chosen, current_user: dict, db: Session) -> None:
    """The company it is for: the form's choice, else the one picked at the
    top, else the only one."""

    options = {c["id"] for c in masters.company_options(current_user, db)}
    company_id = text(chosen, 60)
    if company_id and company_id not in options:
        raise HTTPException(status_code=400, detail="Choose one of your companies.")
    if not company_id:
        picked = CompanyScopeService.active_company(current_user, db)
        if picked in options:
            company_id = picked
        elif len(options) == 1:
            company_id = next(iter(options))
    _set_company(pr, company_id, current_user, db)


def _set_company(pr: PurchaseRequisition, company_id: str | None, current_user: dict, db: Session) -> None:
    names = {c["id"]: c["name"] for c in masters.company_options(current_user, db)}
    pr.company_id = company_id or None
    pr.company_name = names.get(company_id) if company_id else None


def _apply(pr: PurchaseRequisition, payload: dict, current_user: dict, db: Session, *, priced: bool = False) -> None:
    """The requester's fields and lines, written onto the PR.

    Only procurement prices a line (``priced``, from New Procurement): a
    requester says what is needed, and any price they send is ignored.
    """

    sent = (text(payload.get("purchase_type")) or "").upper()
    if sent and sent not in PURCHASE_TYPES:
        raise HTTPException(status_code=400, detail="Choose a purchase type from the list.")
    # ``priced`` is procurement raising its own; anything else is an
    # employee's pre-requisition, which has its own types. A draft of one
    # may be saved before its type is chosen: sending it asks for it.
    if priced:
        purchase_type = sent or pr.purchase_type or "OTHER"
    elif sent and sent not in PRE_REQUISITION_TYPES:
        raise HTTPException(status_code=400, detail="Requisition type is Stock, Project, Production or Others.")
    else:
        purchase_type = sent or (pr.purchase_type if pr.purchase_type in PRE_REQUISITION_TYPES else "")

    priority = (text(payload.get("priority")) or "NORMAL").upper()
    if priority not in PRIORITIES:
        raise HTTPException(status_code=400, detail="Priority is Low, Medium or High.")

    pr.purchase_type = purchase_type
    pr.purchase_type_other = text(payload.get("purchase_type_other"), 150) if purchase_type == "OTHER" else None
    pr.priority = priority
    pr.required_by = _date(payload.get("required_by"), "Required by date")
    pr.currency = (text(payload.get("currency"), 10) or "INR").upper()

    # The department is the requester's own when they have one; otherwise
    # the form's choice.
    requester = user_row(pr.requested_by, db)
    department = masters.department_of(requester, db)
    if department is None and payload.get("department_id"):
        department = db.query(Department).filter(Department.id == int(payload["department_id"])).first()
        if department is None:
            raise HTTPException(status_code=400, detail="That department does not exist.")
    pr.department_id = department.id if department else None
    pr.department_name = department.name if department else text(payload.get("department_name"), 150)
    pr.cost_center_code = _cost_center(department)

    if purchase_type == "SALES_ORDER" and not can_link_sales_order(current_user, db):
        raise HTTPException(
            status_code=403,
            detail="Only the sales team raises a requisition against a sales order.",
        )

    # A sales order reference fills the customer from the order.
    previous_order = pr.sales_order_id
    pr.sales_order_id = None
    pr.sales_order_number = None
    if payload.get("sales_order_id") and purchase_type == "SALES_ORDER":
        from app.models.sales_order import SalesOrder

        order = db.query(SalesOrder).filter(SalesOrder.id == int(payload["sales_order_id"])).first()
        if order is None:
            raise HTTPException(status_code=400, detail="That sales order does not exist.")
        # Only an order this person may open - the same rule as the Sales
        # Order list - so a PR cannot be used to read another region's
        # customer. An order already on the PR is kept as it is.
        if order.id != previous_order:
            from app.services.sales_order_service import SalesOrderService

            SalesOrderService.assert_can_view(order, current_user, db)
        pr.sales_order_id = order.id
        pr.sales_order_number = order.order_number
        pr.customer_name = order.company_name or order.customer_name
    else:
        pr.customer_name = text(payload.get("customer_name"), 200)

    pr.project_code = text(payload.get("project_code"), 100)
    pr.linked_record = text(payload.get("linked_record"), 200)
    # A pre-requisition names the company it is for; delivery is settled on
    # the purchase requisition. Procurement's own forms send both.
    if priced or any(k in payload for k in ("delivery_location_id", "delivery_location", "delivery_address")):
        _apply_delivery(pr, payload, current_user, db)
    else:
        _apply_company(pr, payload.get("company_id"), current_user, db)

    pr.project_id = None
    if purchase_type == "PROJECT" and payload.get("project_id"):
        project = masters.project_for(payload["project_id"], pr.company_id, db)
        pr.project_id = project.id
        pr.project_code = project.project_code
    pr.purpose = text(payload.get("purpose"))
    pr.remarks = text(payload.get("remarks"))
    # The budget is the manager's to record when approving, and vendors are
    # the purchase team's: the requester's form sends neither, so they are
    # only changed when a caller does send them.
    if "budget_code" in payload:
        pr.budget_code = text(payload.get("budget_code"), 100)
    if "budget_available" in payload:
        pr.budget_available = _number(payload.get("budget_available"), "Budget available")
    if "budgeted" in payload:
        pr.budgeted = payload.get("budgeted") if payload.get("budgeted") in (True, False) else None

    if "preferred_vendor_id" in payload or "preferred_vendor_name" in payload:
        pr.preferred_vendor_id = None
        pr.preferred_vendor_name = text(payload.get("preferred_vendor_name"), 200)
        if payload.get("preferred_vendor_id"):
            vendor = db.query(Vendor).filter(Vendor.id == int(payload["preferred_vendor_id"])).first()
            if vendor is None:
                raise HTTPException(status_code=400, detail="That vendor does not exist.")
            pr.preferred_vendor_id = vendor.id
            pr.preferred_vendor_name = vendor.name
    if "preferred_vendor_reason" in payload:
        pr.preferred_vendor_reason = text(payload.get("preferred_vendor_reason"), 500)
    if "alternatives_considered" in payload:
        pr.alternatives_considered = text(payload.get("alternatives_considered"), 1000)
    pr.special_requirements = text(payload.get("special_requirements"), 1000)
    pr.attachments = attachments(payload.get("attachments"))

    # The lines are replaced whole: a draft is the requester's to rework.
    lines = payload.get("items") or []
    pr.items = []
    total = 0.0

    for number, raw in enumerate(lines, start=1):
        name = text(raw.get("product_name"), 300)
        quantity = _number(raw.get("quantity"), f"Line {number} quantity", positive=True, allow_none=True)
        price = _number(raw.get("est_unit_price"), f"Line {number} estimated unit price") if priced else None
        tax = _number(raw.get("tax_percent"), f"Line {number} tax %")
        if tax is not None and tax > 100:
            raise HTTPException(status_code=400, detail=f"Line {number} tax % cannot be over 100.")

        line_total = money((quantity or 0) * (price or 0) * (1 + (tax or 0) / 100))
        total += line_total

        pr.items.append(PurchaseRequisitionItem(
            line_no=number,
            product_name=name or "",
            sku=text(raw.get("sku"), 100),
            category=text(raw.get("category"), 150),
            brand=text(raw.get("brand"), 150),
            model=text(raw.get("model"), 150),
            description=text(raw.get("description")),
            specification=text(raw.get("specification")),
            uom=text(raw.get("uom"), 30) or "Nos",
            quantity=quantity or 0,
            est_unit_price=price,
            tax_percent=tax,
            est_total=line_total,
            required_date=_date(raw.get("required_date"), f"Line {number} required date"),
            preferred_vendor_id=int(raw["preferred_vendor_id"]) if raw.get("preferred_vendor_id") else None,
            remarks=text(raw.get("remarks"), 1000),
            attachments=attachments(raw.get("attachments")),
        ))

    pr.estimated_total = money(total)


def assert_complete(pr: PurchaseRequisition, db: Session, current_user: dict, *, direct: bool = False,
                    purchase: bool = False) -> None:
    """Everything the form marks required, checked again on the server. A
    pre-requisition, a purchase requisition of procurement's own
    (``purchase``) and a requisition procurement raises with its delivery and
    reason (``direct``, also a direct PO) ask for different things."""

    problems = []

    if not pr.items:
        problems.append("Add at least one item.")
    for item in pr.items:
        if not item.product_name:
            problems.append(f"Line {item.line_no} needs a product name.")
        if not item.quantity or item.quantity <= 0:
            problems.append(f"Line {item.line_no} needs a quantity above nothing.")
        if not item.uom:
            problems.append(f"Line {item.line_no} needs a unit of measure.")

    if not pr.required_by:
        problems.append("Enter the required by date.")
    elif pr.required_by < (pr.pr_date.date() if pr.pr_date else today()):
        problems.append("The required by date cannot be before the date the PR was raised.")

    if direct or purchase:
        if pr.purchase_type == "OTHER" and not pr.purchase_type_other:
            problems.append("Specify the purchase type.")
        if pr.purchase_type == "SALES_ORDER" and not pr.sales_order_id:
            problems.append("Pick the sales order this purchase is for.")
    elif pr.purchase_type not in PRE_REQUISITION_TYPES:
        problems.append("Requisition type is Stock, Project, Production or Others.")
    elif pr.purchase_type == "OTHER" and not pr.purchase_type_other:
        problems.append("Specify the requisition type.")
    if direct:
        if not pr.purpose:
            problems.append("Say why this is needed - the business justification.")
        if not pr.delivery_location:
            problems.append("Enter the delivery location.")
        if not pr.delivery_address:
            problems.append("Enter the complete delivery address.")
    elif pr.purchase_type == "PROJECT" and not pr.project_id:
        problems.append("Select the project.")

    # Only asked for once the masters exist, so a fresh install can raise PRs.
    if not pr.department_id and db.query(Department.id).filter(Department.is_active.is_(True)).first():
        problems.append("Choose the department.")
    # Someone with no company on their profile has none to choose.
    if not pr.company_id and masters.company_options(current_user, db):
        problems.append("Choose the company this purchase is for.")

    if pr.preferred_vendor_name and not pr.preferred_vendor_reason:
        problems.append("Say why the preferred vendor is preferred.")

    if problems:
        raise HTTPException(status_code=400, detail=" ".join(problems))


def _assert_may_raise(current_user: dict, db: Session) -> None:
    """Raising, changing or submitting a requisition needs the My
    Requisitions tick. Every role has it unless a super admin removed it;
    someone with no role at all may still raise one."""

    if not may_raise_requisition(current_user, db):
        raise HTTPException(
            status_code=403,
            detail="Your role may not raise purchase requisitions. Ask a super admin to tick "
                   "Pre-Requisitions for your role on Roles & Access.",
        )


def create(payload: dict, current_user: dict, db: Session) -> PurchaseRequisition:
    """A new PR as a draft, owned by whoever is signed in."""

    _assert_may_raise(current_user, db)

    me = user_row(current_user.get("user_id"), db)
    if me is None:
        raise HTTPException(status_code=401, detail="Sign in again.")

    manager = user_row(me.reports_to_id, db) if me.reports_to_id else None

    pr = PurchaseRequisition(
        pr_number=next_reference(db, PurchaseRequisition, "pr_number", "RE"),
        requested_by=me.id,
        requester_name=full_name(me),
        employee_id=me.employee_id,
        designation=me.roles[0].role_name if me.roles else None,
        reporting_manager_id=manager.id if manager else None,
        reporting_manager_name=full_name(manager) or None,
        status=PRStatus.DRAFT,
    )
    db.add(pr)

    _apply(pr, payload, current_user, db)
    # Submitting straight away: check it first, so a refusal saves nothing.
    # Otherwise the draft stays behind and the corrected retry makes a second.
    if payload.get("submit"):
        assert_complete(pr, db, current_user)
    db.flush()

    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="PR Created", new={"status": pr.status, "estimated_total": pr.estimated_total})
    db.commit()
    db.refresh(pr)

    if payload.get("submit"):
        return submit(pr.id, current_user, db)
    return pr


def approved_record(pr_number: str, requester, current_user: dict, db: Session) -> PurchaseRequisition:
    """A requisition procurement raises itself: no manager to confirm the
    need, and already assigned to whoever is raising it."""

    manager = user_row(requester.reports_to_id, db) if requester.reports_to_id else None
    now = datetime.utcnow()
    who, name = actor(current_user, db)
    return PurchaseRequisition(
        pr_number=pr_number,
        requested_by=requester.id,
        requester_name=full_name(requester),
        employee_id=requester.employee_id,
        designation=requester.roles[0].role_name if requester.roles else None,
        reporting_manager_id=manager.id if manager else None,
        reporting_manager_name=full_name(manager) or None,
        status=PRStatus.APPROVED,
        submitted_at=now,
        approved_at=now,
        procurement_status=ProcurementStatus.ASSIGNED,
        procurement_since=now,
        assigned_to=who,
        assigned_name=name,
    )


def apply_priced(pr: PurchaseRequisition, payload: dict, current_user: dict, db: Session) -> None:
    """Procurement's own fields and priced lines, written onto the record."""

    _apply(pr, payload, current_user, db, priced=True)


def create_direct(payload: dict, current_user: dict, db: Session, *, commit: bool = True) -> PurchaseRequisition:
    """Procurement raising a requisition straight onto the desk.

    The manager's approval confirms an employee's need; when the purchase
    team raises one - for itself or on someone's behalf (``requested_for``)
    - the need is already confirmed, so it skips that step and is assigned
    to whoever raised it. Each line may carry its GST % and the vendors to
    ask for a quotation (``vendor_ids``); those are recorded as the first
    quotation request, so the desk starts at collecting quotes.
    """

    me = user_row(current_user.get("user_id"), db)
    if me is None:
        raise HTTPException(status_code=401, detail="Sign in again.")

    requester = me
    if payload.get("requested_for"):
        requester = user_row(payload["requested_for"], db)
        if requester is None or not requester.is_active:
            raise HTTPException(status_code=400, detail="Choose an active person the requisition is for.")

    # The vendors are checked before anything is saved, so a vendor that
    # cannot be asked fails the whole request rather than leaving a PR
    # behind that a retry would duplicate.
    asked = set()
    for number, raw in enumerate(payload.get("items") or [], start=1):
        try:
            asked |= {int(v) for v in (raw.get("vendor_ids") or [])}
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"Line {number}: vendors are ids.")
    if asked:
        from app.core.procurement import VendorStatus

        found = {v.id: v for v in db.query(Vendor).filter(Vendor.id.in_(asked)).all()}
        if set(found) != asked:
            raise HTTPException(status_code=400, detail="Some vendors do not exist.")
        unusable = [v.name for v in found.values() if v.status not in VendorStatus.USABLE]
        if unusable:
            raise HTTPException(status_code=409, detail=f"Not approved or active: {', '.join(sorted(unusable))}.")

    pr = approved_record(next_reference(db, PurchaseRequisition, "pr_number", "PR"), requester, current_user, db)
    name = pr.assigned_name
    db.add(pr)
    _apply(pr, payload, current_user, db, priced=True)
    assert_complete(pr, db, current_user, direct=True)
    db.flush()

    on_behalf = requester.id != me.id
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="PR Raised By Procurement",
        new={"status": pr.status, "procurement_status": pr.procurement_status, "assigned_to": name,
             "for": pr.requester_name if on_behalf else None})
    if on_behalf:
        notify(db, [str(requester.id)], module=MODULE, entity_id=pr.id, action="PR Raised For You",
               message=f"{name} raised {pr.pr_number} for you; it is with the procurement team.",
               link=link(pr), current_user=current_user)
    if not commit:
        # Part of a larger write (a direct PO), which commits it all at once.
        db.flush()
        return pr
    db.commit()
    db.refresh(pr)

    # The vendors to ask, line by line, in the order the lines were given.
    plan = {}
    for item, raw in zip(pr.items, payload.get("items") or []):
        vendors = raw.get("vendor_ids") or []
        if vendors:
            plan[item.id] = vendors
    if plan:
        from app.services.procurement import desk

        desk.request_quotations(pr.id, plan, None, "Asked when the requisition was raised.", current_user, db)
        db.refresh(pr)
    return pr


def update(pr_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseRequisition:
    pr = get(pr_id, db, lock=True)

    if str(current_user.get("user_id") or "") != str(pr.requested_by):
        raise HTTPException(status_code=403, detail="Only the person who raised this requisition can change it.")
    _assert_may_raise(current_user, db)
    if pr.status not in PRStatus.EDITABLE:
        raise HTTPException(
            status_code=409,
            detail="A submitted requisition cannot be changed. Ask for it to be returned for correction.",
        )

    before = {"estimated_total": pr.estimated_total, "items": len(pr.items or [])}
    _apply(pr, payload, current_user, db)
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="PR Updated", previous=before,
        new={"estimated_total": pr.estimated_total, "items": len(pr.items or [])})
    db.commit()
    db.refresh(pr)

    if payload.get("submit"):
        return submit(pr.id, current_user, db)
    return pr


# ----------------------------------------------------------------------
# The approval chain
# ----------------------------------------------------------------------
def _build_chain(pr: PurchaseRequisition, db: Session) -> list[PurchaseRequisitionApproval]:
    """One step: the requester's reporting manager confirms the need."""

    rows = approval_chain.build(
        [ApprovalStep.REPORTING_MANAGER],
        requester_id=pr.requested_by, department_id=pr.department_id,
        exclude={str(pr.requested_by)}, db=db,
    )
    approval_chain.assert_decidable(rows, {str(pr.requested_by)}, db)
    return [
        PurchaseRequisitionApproval(requisition_id=pr.id, round=pr.approval_round, **row)
        for row in rows
    ]


def _step_people(step: PurchaseRequisitionApproval, pr: PurchaseRequisition, db: Session) -> list[str]:
    return approval_chain.people(step.approver_ids, db, exclude={str(pr.requested_by)})


def submit(pr_id: int, current_user: dict, db: Session) -> PurchaseRequisition:
    pr = get(pr_id, db, lock=True)

    if str(current_user.get("user_id") or "") != str(pr.requested_by):
        raise HTTPException(status_code=403, detail="Only the person who raised this requisition can submit it.")
    _assert_may_raise(current_user, db)
    if pr.status not in PRStatus.EDITABLE:
        raise HTTPException(status_code=409, detail="This requisition has already been submitted.")

    assert_complete(pr, db, current_user)

    resubmission = pr.status == PRStatus.RETURNED
    pr.approval_round = (pr.approval_round or 0) + 1
    pr.status = PRStatus.PENDING_APPROVAL
    pr.submitted_at = datetime.utcnow()
    pr.resubmitted = resubmission

    # The manager as they are today, in case it changed since the draft.
    requester = user_row(pr.requested_by, db)
    manager = user_row(requester.reports_to_id, db) if requester and requester.reports_to_id else None
    pr.reporting_manager_id = manager.id if manager else None
    pr.reporting_manager_name = full_name(manager) or None

    chain = _build_chain(pr, db)
    for row in chain:
        db.add(row)
    pr.current_level = chain[0].level

    action = "PR Resubmitted" if resubmission else "PR Submitted"
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action=action, new={"status": pr.status, "round": pr.approval_round,
                            "chain": [ApprovalStep.label(r.step) for r in chain]})

    notify(db, _step_people(chain[0], pr, db), module=MODULE, entity_id=pr.id,
           action=f"{action} For Your Approval",
           message=f"{pr.pr_number} from {pr.requester_name}: {len(pr.items)} item(s), "
                   f"needed by {pr.required_by.isoformat() if pr.required_by else '-'}.",
           link=link(pr), current_user=current_user)

    db.commit()
    db.refresh(pr)
    return pr


def decide(pr_id: int, decision: str, remarks: str | None, current_user: dict, db: Session,
           budget: dict | None = None) -> PurchaseRequisition:
    """Approve, reject or return the step the PR is waiting on.

    Approving, the manager may record the budget the purchase is charged
    to - the code, what is available, and whether it was budgeted. That is
    the manager's to know rather than the requester's; it is optional.
    """

    decision = (decision or "").upper()
    if decision not in ("APPROVE", "REJECT", "RETURN"):
        raise HTTPException(status_code=400, detail="Approve, reject or return for correction.")

    remarks = text(remarks, 2000)
    if decision in ("REJECT", "RETURN") and not remarks:
        raise HTTPException(
            status_code=400,
            detail="Say why - a rejection or a return for correction needs remarks.",
        )

    pr = get(pr_id, db, lock=True)
    step = pending_step(pr, db)

    if step is None:
        raise HTTPException(status_code=409, detail="This requisition is not waiting on an approval.")

    if str(current_user.get("user_id") or "") == str(pr.requested_by):
        raise HTTPException(status_code=403, detail="You cannot approve your own requisition.")
    if not may_decide(step, pr, current_user):
        raise HTTPException(status_code=403, detail="This requisition is not waiting on you.")

    actor_id, actor_name = actor(current_user, db)
    step.decided_by = actor_id
    step.decided_by_name = actor_name
    step.decided_at = datetime.utcnow()
    step.remarks = remarks
    label = ApprovalStep.label(step.step)

    if decision == "APPROVE":
        step.decision = "APPROVED"
        if budget:
            if "budget_code" in budget:
                pr.budget_code = text(budget.get("budget_code"), 100)
            if "budget_available" in budget:
                pr.budget_available = _number(budget.get("budget_available"), "Budget available")
            if "budgeted" in budget:
                pr.budgeted = budget.get("budgeted") if budget.get("budgeted") in (True, False) else None
        following = (
            db.query(PurchaseRequisitionApproval)
            .filter(
                PurchaseRequisitionApproval.requisition_id == pr.id,
                PurchaseRequisitionApproval.round == pr.approval_round,
                PurchaseRequisitionApproval.level > step.level,
            )
            .order_by(PurchaseRequisitionApproval.level)
            .first()
        )

        if following is not None:
            following.decision = "PENDING"
            pr.current_level = following.level
            log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
                action=f"Approved By {label}", remarks=remarks,
                new={"next": ApprovalStep.label(following.step)})
            notify(db, _step_people(following, pr, db), module=MODULE, entity_id=pr.id,
                   action="PR Waiting For Your Approval",
                   message=f"{pr.pr_number} from {pr.requester_name} was approved by {actor_name} "
                           f"({label}) and now needs your approval.",
                   link=link(pr), current_user=current_user)
        else:
            pr.status = PRStatus.APPROVED
            pr.current_level = None
            pr.approved_at = datetime.utcnow()
            pr.procurement_status = ProcurementStatus.AWAITING
            pr.procurement_since = datetime.utcnow()
            log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
                action="PR Approved", remarks=remarks,
                previous={"status": PRStatus.PENDING_APPROVAL},
                new={"status": pr.status, "procurement_status": pr.procurement_status})
            notify(db, [str(pr.requested_by)], module=MODULE, entity_id=pr.id, action="PR Approved",
                   message=f"{pr.pr_number} is approved and has gone to the procurement team.",
                   link=link(pr), current_user=current_user)
            notify(db, holders_of("procurement.read", db), module=MODULE, entity_id=pr.id,
                   action="Approved PR Received",
                   message=f"{pr.pr_number} from {pr.requester_name} ({pr.department_name or '-'}) "
                           f"is approved and waiting for procurement.",
                   link=link(pr), current_user=current_user)
    else:
        step.decision = "REJECTED" if decision == "REJECT" else "RETURNED"
        pr.status = PRStatus.REJECTED if decision == "REJECT" else PRStatus.RETURNED
        pr.current_level = None

        # Steps after this one in the round never came up.
        for later in db.query(PurchaseRequisitionApproval).filter(
            PurchaseRequisitionApproval.requisition_id == pr.id,
            PurchaseRequisitionApproval.round == pr.approval_round,
            PurchaseRequisitionApproval.decision == "WAITING",
        ):
            later.decision = "SKIPPED"

        action = "PR Rejected" if decision == "REJECT" else "PR Returned For Correction"
        log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
            action=action, remarks=remarks,
            previous={"status": PRStatus.PENDING_APPROVAL}, new={"status": pr.status})
        notify(db, [str(pr.requested_by)], module=MODULE, entity_id=pr.id, action=action,
               message=f"{pr.pr_number}: {remarks}", link=link(pr), current_user=current_user)

    db.commit()
    db.refresh(pr)
    return pr


def awaiting_receipt(pr: PurchaseRequisition) -> bool:
    """Procurement has finished - everything issued or delivered - and the
    requester has yet to say they have the goods."""

    return (pr.status == PRStatus.APPROVED and pr.allocated_at is not None and pr.goods_received_at is None
            and pr.procurement_status == ProcurementStatus.COMPLETED)


def receive_goods(pr_id: int, remarks: str | None, current_user: dict, db: Session) -> PurchaseRequisition:
    """The requester confirms the goods are with them, which closes the request."""

    pr = get(pr_id, db, lock=True)

    if str(current_user.get("user_id") or "") != str(pr.requested_by):
        raise HTTPException(status_code=403, detail="Only the person who asked for the goods can confirm them.")
    if pr.goods_received_at is not None:
        raise HTTPException(status_code=409, detail=f"{pr.pr_number} is already closed.")
    if pr.status != PRStatus.APPROVED or pr.allocated_at is None:
        raise HTTPException(status_code=409, detail=f"Procurement has not allocated stock for {pr.pr_number} yet.")
    if not awaiting_receipt(pr):
        raise HTTPException(
            status_code=409,
            detail="Not everything has been issued to you yet. Confirm once the store has handed over all of it.",
        )

    _, name = actor(current_user, db)
    pr.goods_received_at = datetime.utcnow()
    pr.goods_received_name = name
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="Goods Received", remarks=text(remarks, 2000), new={"closed": True})
    if pr.assigned_to and str(pr.assigned_to) != str(pr.requested_by):
        notify(db, [str(pr.assigned_to)], module=MODULE, entity_id=pr.id, action="Goods Received",
               message=f"{name} confirmed the goods for {pr.pr_number}; the request is closed.",
               link=link(pr), current_user=current_user)
    db.commit()
    db.refresh(pr)
    return pr


def cancel(pr_id: int, remarks: str | None, current_user: dict, db: Session) -> PurchaseRequisition:
    pr = get(pr_id, db, lock=True)

    if str(current_user.get("user_id") or "") != str(pr.requested_by):
        raise HTTPException(status_code=403, detail="Only the person who raised this requisition can cancel it.")
    if pr.status not in (*PRStatus.EDITABLE, PRStatus.PENDING_APPROVAL):
        raise HTTPException(status_code=409, detail="An approved, rejected or cancelled requisition cannot be cancelled.")
    # Dropping a draft that was never sent needs no reason; withdrawing one
    # that has gone to an approver does.
    if pr.status != PRStatus.DRAFT and not text(remarks):
        raise HTTPException(status_code=400, detail="Say why - cancelling a request that was sent needs remarks.")

    previous = pr.status
    for step in db.query(PurchaseRequisitionApproval).filter(
        PurchaseRequisitionApproval.requisition_id == pr.id,
        PurchaseRequisitionApproval.decision.in_(("PENDING", "WAITING")),
    ):
        step.decision = "SKIPPED"

    pr.status = PRStatus.CANCELLED
    pr.current_level = None
    log(db, current_user, entity_type="requisition", entity_id=pr.id, requisition_id=pr.id,
        action="PR Cancelled", remarks=text(remarks, 2000),
        previous={"status": previous}, new={"status": pr.status})
    db.commit()
    db.refresh(pr)
    return pr


# ----------------------------------------------------------------------
# Lists
# ----------------------------------------------------------------------
def search_filters(search: str | None, priority: str | None = None, purchase_type: str | None = None) -> list:
    """The lists' search box and filter panel, as SQL conditions."""

    P = PurchaseRequisition
    where = []
    if search and search.strip():
        like = f"%{search.strip()}%"
        where.append(or_(P.pr_number.ilike(like), P.purchase_number.ilike(like),
                         P.purpose.ilike(like), P.requester_name.ilike(like)))
    if priority:
        wanted = priority.upper()
        # "Urgent" was folded into High; see PRIORITY_LABELS.
        where.append(P.priority.in_(("HIGH", "URGENT") if wanted == "HIGH" else (wanted,)))
    if purchase_type:
        where.append(P.purchase_type == purchase_type.upper())
    return where


def _approved_by(me: UUID | None, db: Session):
    """The requests this person confirms or has decided as manager, whatever
    became of them since. Purchase approvals are not counted: those are
    followed on the Purchase Requisition and Purchase Order lists."""

    if me is None:
        return PurchaseRequisition.id.in_([])
    step = PurchaseRequisitionApproval
    return PurchaseRequisition.id.in_(
        db.query(step.requisition_id).filter(
            or_(step.stage.is_(None), step.stage != PURCHASE_STAGE),
            or_(step.decided_by == me, cast(step.approver_ids, String).like(f'%"{me}"%')),
        )
    )


def visible(current_user: dict, db: Session) -> tuple[str, list]:
    """Which pre-requisitions this person's list holds: the scope's name and
    the SQL conditions. The export reads the same ones."""

    me = as_uuid(current_user.get("user_id"))
    if is_super_admin(current_user):
        scope, seen = "all", []
    elif has_permission(current_user, "procurement.read", db):
        scope = "procurement"
        seen = [or_(PurchaseRequisition.requested_by == me, _approved_by(me, db),
                    PurchaseRequisition.status == PRStatus.APPROVED)]
    else:
        scope, seen = "mine", [or_(PurchaseRequisition.requested_by == me, _approved_by(me, db))]
    # A purchase requisition raised on its own has no pre-requisition: it is
    # on the Purchase Requisition list, not here.
    seen.append(or_(PurchaseRequisition.purchase_number.is_(None),
                    PurchaseRequisition.purchase_number != PurchaseRequisition.pr_number))
    return scope, seen


#: The column headers the list can be sorted by.
SORTS = {
    "number": (PurchaseRequisition.pr_number,),
    "requestor": (PurchaseRequisition.requester_name,),
    "purpose": (PurchaseRequisition.purchase_type,),
    "cost_center": (PurchaseRequisition.company_name,),
    "assigned": (PurchaseRequisition.assigned_name,),
    "date": (PurchaseRequisition.pr_date,),
    "status": (PurchaseRequisition.status, PurchaseRequisition.procurement_status),
}


def list_order(sort: str | None, direction: str | None) -> tuple:
    """A pressed column header; otherwise what moved last - raised, sent or
    approved - comes first, so a request just approved is on top."""

    P = PurchaseRequisition
    if not sort:
        return (func.coalesce(P.approved_at, P.submitted_at, P.created_at).desc(), P.id.desc())
    if sort not in SORTS:
        raise HTTPException(status_code=400, detail=f"Cannot sort requisitions by {sort}.")
    way = (direction or "asc").lower()
    if way not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="Sort ascending (asc) or descending (desc).")
    return (*(column.asc() if way == "asc" else column.desc() for column in SORTS[sort]), P.id.desc())


def list_mine(current_user: dict, db: Session, status: str | None = None, search: str | None = None,
              page: int = 1, size: int = 20, stage: str | None = None, priority: str | None = None,
              purchase_type: str | None = None, sort: str | None = None, direction: str | None = None) -> dict:
    """The pre-requisitions this person sees: their own and the ones they
    approve as manager; procurement also every approved one, to act on; a
    super admin all of them (``scope`` says which)."""

    order = list_order(sort, direction)
    scope, seen = visible(current_user, db)

    def count(*where) -> int:
        return db.query(func.count(PurchaseRequisition.id)).filter(*seen, *where).scalar() or 0

    stages = _stage_filters()
    counts = {name: count(condition) for name, condition in stages.items()}
    counts["ALL"] = count()

    query = db.query(PurchaseRequisition).filter(*seen)
    if stage and stage.upper() in stages:
        query = query.filter(stages[stage.upper()])
    if status:
        query = query.filter(PurchaseRequisition.status == status.upper())
    query = query.filter(*search_filters(search, priority, purchase_type))

    total = query.count()
    rows = query.order_by(*order).offset(max(0, (page - 1) * size)).limit(min(max(size, 1), 100)).all()

    # The figures across the top: raised this month against last month, what
    # came from stock, what waits and what is done.
    month = today().replace(day=1)
    last_month = (month - timedelta(days=1)).replace(day=1)
    open_statuses = set(ProcurementStatus.OPEN)
    summary = {
        "total": count(PurchaseRequisition.status != PRStatus.CANCELLED),
        "this_month": count(PurchaseRequisition.pr_date >= month),
        "last_month": count(PurchaseRequisition.pr_date >= last_month, PurchaseRequisition.pr_date < month),
        "inhouse_units": _units_from_stock(seen, db),
        "pending": counts["PENDING"],
        "completed": counts["COMPLETED"],
        "with_procurement": count(PurchaseRequisition.status == PRStatus.APPROVED,
                                  PurchaseRequisition.procurement_status.in_(open_statuses)),
    }
    return {
        "data": serialize_many(rows, db, current_user),
        "total": total,
        "counts": counts,
        "summary": summary,
        "scope": scope,
    }


def _units_from_stock(seen: list, db: Session) -> float:
    """Units those requests are getting from the stores: allocated or issued."""

    from app.core.stock import DEPARTMENT_ISSUE_DOC, POSTED, SUBMITTED
    from app.models.stock import StockDocument, StockDocumentLine

    total = (
        db.query(func.coalesce(func.sum(StockDocumentLine.quantity), 0))
        .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
        .join(PurchaseRequisition, PurchaseRequisition.id == StockDocument.requisition_id)
        .filter(StockDocument.doc_type == DEPARTMENT_ISSUE_DOC, StockDocument.status.in_((SUBMITTED, POSTED)), *seen)
        .scalar()
    )
    return float(total or 0)


def list_for_approval(current_user: dict, db: Session) -> dict:
    """Purchase requisitions waiting on this person's decision, and the
    requests they have decided.

    A pre-requisition waiting on them is not repeated here: it is on their
    own list, under Pending (see ``list_mine``).
    """

    me = str(current_user.get("user_id") or "")

    # This person's latest decision on each PR they decided, so the history
    # can be split into what they approved and what they sent back or rejected.
    mine = {}
    for step in (
        db.query(PurchaseRequisitionApproval)
        .filter(PurchaseRequisitionApproval.decided_by == as_uuid(me))
        .order_by(PurchaseRequisitionApproval.decided_at)
        .all()
    ):
        mine[step.requisition_id] = step

    decided = []
    if mine:
        decided_prs = (
            db.query(PurchaseRequisition)
            .filter(PurchaseRequisition.id.in_(list(mine)))
            .order_by(PurchaseRequisition.id.desc()).limit(100).all()
        )
        for pr, row in zip(decided_prs, serialize_many(decided_prs, db, current_user)):
            step = mine[pr.id]
            row["my_decision"] = step.decision
            row["my_step_label"] = ApprovalStep.label(step.step)
            row["my_decided_at"] = iso(step.decided_at)
            row["my_remarks"] = step.remarks
            decided.append(row)

    return {"purchases": _purchases_waiting(me, current_user, db), "decided": decided}


def _purchases_waiting(me: str, current_user: dict, db: Session) -> list[dict]:
    """Purchase requisitions waiting on this person's approval."""

    from sqlalchemy import String, cast

    steps = db.query(PurchaseRequisitionApproval.requisition_id).join(
        PurchaseRequisition,
        (PurchaseRequisition.id == PurchaseRequisitionApproval.requisition_id)
        & (PurchaseRequisition.approval_round == PurchaseRequisitionApproval.round),
    ).filter(
        PurchaseRequisition.purchase_status == PurchaseStatus.PENDING_APPROVAL,
        PurchaseRequisitionApproval.stage == PURCHASE_STAGE,
        PurchaseRequisitionApproval.decision == "PENDING",
        or_(PurchaseRequisition.purchase_raised_by.is_(None), PurchaseRequisition.purchase_raised_by != as_uuid(me)),
    )
    if not is_super_admin(current_user):
        steps = steps.filter(cast(PurchaseRequisitionApproval.approver_ids, String).like(f'%"{me}"%'))
    ids = [row[0] for row in steps.distinct().all()]
    return serialize_many(
        db.query(PurchaseRequisition).filter(PurchaseRequisition.id.in_(ids or [-1]))
        .order_by(PurchaseRequisition.purchase_submitted_at.desc()).all(),
        db, current_user,
    )
