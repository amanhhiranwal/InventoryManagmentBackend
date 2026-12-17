"""Purchase orders, created from a vendor's quotation.

Procurement asks several vendors to quote for each line, compares what
comes back and creates the PO by picking a vendor's quotation and the
lines it will supply. Nothing is typed in again: the lines, rates, taxes
and charges come from that quotation.

The PO carries the price, so it is the PO that runs the amount bands of
the approval matrix (Masters > PR Approval Matrix): the requester's
reporting manager, then the department head and finance, then the
director. Whoever created the PO never approves it.

Payment is agreed on the PO: the terms (advance, on delivery, after credit
days), the mode (bank transfer or post-dated cheque) and the schedule of
instalments those terms produce, each marked paid as it is paid.

A PO touches no stock - goods are received against it by a GRN, which is
not part of this module. The PO is not sent anywhere by the system:
procurement downloads the PDF, shares it and marks it sent.
"""

import re
from datetime import date, datetime, timedelta
from io import BytesIO

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.field_checks import check_email, check_mobile, digits
from app.core.procurement import (
    CREDIT_DAY_OPTIONS,
    PAYMENT_MODES,
    PAYMENT_TERMS,
    PRE_REQUISITION_TYPES,
    ApprovalStep,
    POStatus,
    PRStatus,
    ProcurementStatus,
    PurchaseStatus,
    QuotationStatus,
)
from app.core.timezone import iso
from app.models.procurement import (
    PurchaseOrder,
    PurchaseOrderApproval,
    PurchaseOrderItem,
    PurchaseOrderPayment,
    PurchaseRequisition,
    PurchaseRequisitionItem,
    Vendor,
    VendorQuotation,
)
from app.services.procurement import approval_chain, masters, requisitions
from app.services.procurement import vendors as vendor_service
from app.services.procurement.common import (
    activity_rows,
    actor,
    attachments,
    has_permission,
    holders_of,
    is_super_admin,
    log,
    money,
    next_reference,
    peek_reference,
    notify,
    require,
    text,
    today,
    user_row,
)

MODULE = "purchase_order"

DEFAULT_TERMS = [
    "Goods must match the specifications and quantities on this order; deviations need written approval.",
    "Each delivery must carry the invoice, delivery challan and this PO number.",
    "Goods are accepted only after inspection; rejected goods are returned at the vendor's cost.",
    "Payment as per the payment terms above, against an invoice quoting this PO number.",
]

#: Statuses a PO is still live in: its lines are taken.
LIVE = (POStatus.DRAFT, POStatus.PENDING_APPROVAL, POStatus.APPROVED, POStatus.SENT,
        POStatus.ACKNOWLEDGED, POStatus.PARTIALLY_RECEIVED, POStatus.FULLY_RECEIVED, POStatus.CLOSED)

#: From approval on, money may be paid against the PO.
PAYABLE = (POStatus.APPROVED, POStatus.SENT, POStatus.ACKNOWLEDGED, POStatus.PARTIALLY_RECEIVED,
           POStatus.FULLY_RECEIVED, POStatus.CLOSED)


def link(po: PurchaseOrder) -> str:
    return f"/procurement/purchase-orders/{po.id}"


def get(po_id: int, db: Session, *, lock: bool = False) -> PurchaseOrder:
    query = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id)
    if lock:
        query = query.with_for_update()
    po = query.first()
    if po is None:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    return po


def _company(db: Session) -> dict:
    from app.services.quotation_pdf_service import QuotationPDFService

    return QuotationPDFService.company(db)


def _bill_to(db: Session) -> str:
    company = _company(db)
    lines = [company.get("name"), *(company.get("address") or [])]
    if company.get("gstin"):
        lines.append(f"GSTIN: {company['gstin']}")
    return "\n".join(line for line in lines if line)


def needed(item: PurchaseRequisitionItem) -> float:
    """How much of a requisition line is to be bought: what procurement
    approved, else what was asked for."""

    return float(item.approved_quantity if item.approved_quantity is not None else item.quantity or 0)


def ordered_quantities(requisition_id: int, db: Session, *, excluding_po: int | None = None) -> dict[int, float]:
    """How much of each requisition line is on live (not cancelled) POs. A
    line can be split across vendors, so it may be on several.
    ``excluding_po`` leaves one order out, as when it is being edited."""

    rows = (
        db.query(PurchaseOrderItem.requisition_item_id, func.sum(PurchaseOrderItem.quantity))
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderItem.purchase_order_id)
        .filter(PurchaseOrder.requisition_id == requisition_id, PurchaseOrder.status.in_(LIVE),
                PurchaseOrderItem.requisition_item_id.isnot(None),
                *([] if excluding_po is None else [PurchaseOrder.id != excluding_po]))
        .group_by(PurchaseOrderItem.requisition_item_id)
        .all()
    )
    return {item_id: float(qty or 0) for item_id, qty in rows}


def still_on_order(requisition_id: int, db: Session) -> dict[int, float]:
    """How much of each requisition line is on live POs and has not arrived:
    the ordered quantity less what the quality check has accepted into
    stock. While goods are on their way the line is covered by the order and
    cannot also be filled from stock; once they are in stock they can be
    issued to the requester against it."""

    from app.core.stock import GRN_POSTED
    from app.models.goods_receipt import GoodsReceipt, GoodsReceiptLine

    arrived = {
        item_id: float(qty or 0)
        for item_id, qty in (
            db.query(PurchaseOrderItem.requisition_item_id, func.sum(GoodsReceiptLine.qty_accepted))
            .join(GoodsReceiptLine, GoodsReceiptLine.po_item_id == PurchaseOrderItem.id)
            .join(GoodsReceipt, GoodsReceipt.id == GoodsReceiptLine.grn_id)
            .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderItem.purchase_order_id)
            .filter(PurchaseOrder.requisition_id == requisition_id, PurchaseOrder.status.in_(LIVE),
                    GoodsReceiptLine.non_stock.isnot(True), GoodsReceipt.status == GRN_POSTED,
                    PurchaseOrderItem.requisition_item_id.isnot(None))
            .group_by(PurchaseOrderItem.requisition_item_id)
            .all()
        )
    }
    return {item_id: max(0.0, qty - arrived.get(item_id, 0.0))
            for item_id, qty in ordered_quantities(requisition_id, db).items()}


def issued_quantities(requisition_id: int, db: Session, *, excluding_document: int | None = None,
                      posted_only: bool = False) -> dict[int, float]:
    """How much of each requisition line is issued from stock, or about to
    be: issues to the department not rejected (a draft or one awaiting the
    store holds its quantity, so it is not bought as well)."""

    from app.core.stock import DEPARTMENT_ISSUE_DOC, DRAFT, POSTED, SUBMITTED
    from app.models.stock import StockDocument, StockDocumentLine

    query = (
        db.query(StockDocumentLine.requisition_item_id, func.sum(StockDocumentLine.quantity))
        .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
        .filter(StockDocument.doc_type == DEPARTMENT_ISSUE_DOC, StockDocument.requisition_id == requisition_id,
                StockDocument.status.in_((POSTED,) if posted_only else (DRAFT, SUBMITTED, POSTED)),
                StockDocumentLine.requisition_item_id.isnot(None))
    )
    if excluding_document:
        query = query.filter(StockDocument.id != excluding_document)
    return {item_id: float(qty or 0) for item_id, qty in query.group_by(StockDocumentLine.requisition_item_id).all()}


def ordered_items(requisition_id: int, db: Session) -> set[int]:
    """The requisition lines fully covered: their whole needed quantity is
    on live POs (one vendor or split across several) or issued from stock."""

    ordered = ordered_quantities(requisition_id, db)
    issued = issued_quantities(requisition_id, db)
    ids = set(ordered) | set(issued)
    if not ids:
        return set()
    items = db.query(PurchaseRequisitionItem).filter(PurchaseRequisitionItem.id.in_(list(ids))).all()
    return {item.id for item in items
            if ordered.get(item.id, 0) + issued.get(item.id, 0) + 1e-9 >= needed(item)}


def received_unstocked(requisition_id: int, db: Session) -> dict[int, float]:
    """How much of each requisition line came in on a PO as a non-stock
    line (an office or one-off purchase): the goods are received but never
    enter stock, so no issue can hand them over - receiving them is the
    delivery."""

    from app.core.stock import GRN_POSTED, GRN_QC_PENDING
    from app.models.goods_receipt import GoodsReceipt, GoodsReceiptLine

    rows = (
        db.query(PurchaseOrderItem.requisition_item_id, func.sum(GoodsReceiptLine.qty_received))
        .join(GoodsReceiptLine, GoodsReceiptLine.po_item_id == PurchaseOrderItem.id)
        .join(GoodsReceipt, GoodsReceipt.id == GoodsReceiptLine.grn_id)
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderItem.purchase_order_id)
        .filter(PurchaseOrder.requisition_id == requisition_id, PurchaseOrder.status.in_(LIVE),
                GoodsReceiptLine.non_stock.is_(True), GoodsReceipt.status.in_((GRN_QC_PENDING, GRN_POSTED)),
                PurchaseOrderItem.requisition_item_id.isnot(None))
        .group_by(PurchaseOrderItem.requisition_item_id)
        .all()
    )
    return {item_id: float(qty or 0) for item_id, qty in rows}


def _with_requester(pr: PurchaseRequisition, db: Session) -> bool:
    """Every line is with the person who asked: issued to them from stock
    (the store has posted it), or bought and received as a non-stock line."""

    issued = issued_quantities(pr.id, db, posted_only=True)
    unstocked = received_unstocked(pr.id, db)
    return bool(pr.items) and all(
        issued.get(item.id, 0) + unstocked.get(item.id, 0) + 1e-9 >= needed(item) for item in pr.items)


def _sync_requisition(pr: PurchaseRequisition, db: Session) -> None:
    """The PR's procurement status from its lines and orders."""

    # The session does not autoflush: write the PO change being made (a
    # cancel, an approval) first, or the queries below read the old status
    # from the table while the object in hand already has the new one.
    db.flush()

    live = db.query(PurchaseOrder).filter(
        PurchaseOrder.requisition_id == pr.id, PurchaseOrder.status.in_(LIVE)
    ).all()
    if not live:
        issued = issued_quantities(pr.id, db, posted_only=True)
        if pr.items and all(issued.get(item.id, 0) + 1e-9 >= needed(item) for item in pr.items):
            # Every line given from stock: nothing left to buy.
            pr.procurement_status = ProcurementStatus.COMPLETED
            return
        # Every PO was cancelled: the lines are back to being sourced.
        if pr.procurement_status in (ProcurementStatus.PO_APPROVAL, ProcurementStatus.PO_GENERATED):
            pr.procurement_status = ProcurementStatus.COMPARISON
        return

    # A request that went through stock allocation is done when the requester
    # has everything - what stock held plus what the POs brought in and the
    # store issued on - whatever state the POs are left in. Older requests
    # and direct PRs have no one to hand over to: they end with the POs.
    direct = pr.purchase_number is not None and pr.purchase_number == pr.pr_number
    if pr.allocated_at is not None and not direct and _with_requester(pr, db):
        pr.procurement_status = ProcurementStatus.COMPLETED
        return

    awaiting = any(po.status in (POStatus.DRAFT, POStatus.PENDING_APPROVAL) for po in live)
    every_line = {item.id for item in pr.items}
    ordered = ordered_items(pr.id, db)

    if awaiting:
        pr.procurement_status = ProcurementStatus.PO_APPROVAL
    elif every_line and every_line <= ordered:
        closed = all(po.status == POStatus.CLOSED for po in live)
        pr.procurement_status = ProcurementStatus.COMPLETED if closed else ProcurementStatus.PO_GENERATED
    else:
        # Some lines are ordered and approved; the rest are still being sourced.
        pr.procurement_status = ProcurementStatus.COMPARISON


# ----------------------------------------------------------------------
# Payment terms and the schedule they produce
# ----------------------------------------------------------------------
def _percent(value, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"Enter the {field} as a percentage.")
    if not 0 < number < 100:
        raise HTTPException(status_code=400, detail=f"The {field} must be between 1 and 99%.")
    return number


def _payment_terms(payload: dict) -> dict:
    """The payment terms from a form, checked, with their wording."""

    kind = (text(payload.get("payment_term_type")) or "").upper()
    if kind not in PAYMENT_TERMS:
        raise HTTPException(status_code=400, detail="Choose the payment terms.")

    advance = None
    days = None
    if kind in ("ADVANCE_DELIVERY", "ADVANCE_CREDIT"):
        advance = _percent(payload.get("advance_percent") or 50, "advance")
    if kind in CREDIT_DAY_OPTIONS:
        try:
            days = int(payload.get("credit_days"))
        except (TypeError, ValueError):
            days = None
        if days not in CREDIT_DAY_OPTIONS[kind]:
            choices = ", ".join(str(d) for d in CREDIT_DAY_OPTIONS[kind])
            raise HTTPException(status_code=400, detail=f"Choose the credit days: {choices}.")

    mode = (text(payload.get("payment_mode")) or "").upper() or None
    if mode is not None and mode not in PAYMENT_MODES:
        raise HTTPException(status_code=400, detail="Payment is by bank transfer or post-dated cheque.")

    def pct(value: float) -> str:
        return f"{value:g}%"

    wording = {
        "ADVANCE_100": "100% advance",
        "ADVANCE_DELIVERY": f"{pct(advance or 0)} advance, {pct(100 - (advance or 0))} on delivery",
        "ADVANCE_CREDIT": f"{pct(advance or 0)} advance, {pct(100 - (advance or 0))} after {days} days",
        "CREDIT_100": f"100% after {days} days",
    }[kind]
    if mode:
        wording += f", by {PAYMENT_MODES[mode].lower()}"

    return {"payment_term_type": kind, "advance_percent": advance, "credit_days": days,
            "payment_mode": mode, "payment_terms": wording}


def _instalments(po: PurchaseOrder) -> list[tuple[str, float, date | None]]:
    """(label, percent, due date) for each instalment the terms produce.

    Advances fall due on the PO date, delivery payments on the expected
    delivery date, and credit days run from delivery.
    """

    placed = (po.po_date or datetime.utcnow()).date()
    delivery = po.expected_delivery or placed
    kind, advance, days = po.payment_term_type, po.advance_percent or 0, po.credit_days or 0

    if kind == "ADVANCE_100":
        return [("Advance", 100.0, placed)]
    if kind == "ADVANCE_DELIVERY":
        return [("Advance", advance, placed), ("On delivery", 100 - advance, delivery)]
    if kind == "ADVANCE_CREDIT":
        return [("Advance", advance, placed),
                (f"After {days} days", 100 - advance, delivery + timedelta(days=days))]
    if kind == "CREDIT_100":
        return [(f"After {days} days", 100.0, delivery + timedelta(days=days))]
    return []


def _rebuild_schedule(po: PurchaseOrder, db: Session) -> None:
    """The instalments, laid out afresh from the terms and the total.

    Only while every instalment is still untouched: once one has been
    submitted to accounts, approved or paid, the schedule is a record and
    is kept as it is.
    """

    existing = db.query(PurchaseOrderPayment).filter(PurchaseOrderPayment.purchase_order_id == po.id).all()
    if any(row.status != "PENDING" for row in existing):
        return
    for row in existing:
        db.delete(row)
    db.flush()

    plan = _instalments(po)
    remaining = money(po.grand_total)
    for number, (label, percent, due) in enumerate(plan, start=1):
        # The last instalment takes what is left, so the rows add up to the total.
        amount = remaining if number == len(plan) else money(po.grand_total * percent / 100)
        remaining = money(remaining - amount)
        db.add(PurchaseOrderPayment(
            purchase_order_id=po.id, line_no=number, label=label, percent=round(percent, 2),
            amount=amount, due_date=due, mode=po.payment_mode,
        ))


# ----------------------------------------------------------------------
# Creating a PO from a quotation
# ----------------------------------------------------------------------
def _transport(payload: dict) -> tuple[bool | None, float | None]:
    """Transport on the PO: (True, 0) in the product price; (False, amount)
    paid separately; (None, None) when not chosen, keeping the quoted freight."""

    if "transport_included" not in payload or payload.get("transport_included") is None:
        return None, None
    included = payload.get("transport_included")
    if not isinstance(included, bool):
        raise HTTPException(status_code=400, detail="Say whether transport is included in the price.")
    if included:
        return True, 0.0
    try:
        amount = float(payload.get("transport_charge"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter the transport charge paid separately.")
    if not amount > 0 or amount > 1e9:
        raise HTTPException(status_code=400, detail="The transport charge must be more than 0.")
    return False, money(amount)


def _quantities(payload: dict, lines: list, pr: PurchaseRequisition, db: Session) -> dict[int, float]:
    """The quantity each chosen line goes on this PO at.

    ``quantities`` ({requisition_item_id: qty}) splits a line across
    vendors: each part is at most what this vendor quoted and at most what
    is still to be ordered. A line left out takes the quoted quantity, or,
    once part of it is on another PO, what is still open.
    """

    raw = payload.get("quantities") or {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Quantities must be given per line.")
    ordered = ordered_quantities(pr.id, db)
    issued = issued_quantities(pr.id, db)
    items = {item.id: item for item in pr.items}
    take: dict[int, float] = {}
    for line in lines:
        item_id = line.requisition_item_id
        item = items.get(item_id)
        # What other POs and issues from stock already cover.
        already = ordered.get(item_id, 0.0) + issued.get(item_id, 0.0)
        still_open = max(0.0, needed(item) - already) if item is not None else float(line.quantity or 0)
        value = raw.get(str(item_id), raw.get(item_id))
        if value is None:
            quantity = float(line.quantity or 0) if already == 0 else min(float(line.quantity or 0), still_open)
        else:
            try:
                quantity = float(value)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"{line.product_name}: the quantity is not a number.")
            if not quantity > 0:
                raise HTTPException(status_code=400, detail=f"{line.product_name}: the quantity must be more than 0.")
            if quantity > float(line.quantity or 0) + 1e-9:
                raise HTTPException(status_code=400, detail=f"{line.product_name}: more than the {line.quantity:g} this vendor quoted.")
            if quantity > still_open + 1e-9:
                raise HTTPException(status_code=409, detail=f"{line.product_name}: only {still_open:g} is still to be ordered.")
        if not quantity > 0:
            raise HTTPException(status_code=409, detail=f"Already fully ordered: {line.product_name}.")
        take[item_id] = quantity
    return take


def create_many(pr_id: int, payload: dict, current_user: dict, db: Session) -> list[PurchaseOrder]:
    """One draft PO per vendor, from the vendor chosen for each line.

    ``orders`` is a list of {quotation_id, requisition_item_ids, quantities,
    payment terms, delivery_terms, warranty_terms, transport_included,
    transport_charge, remarks}. Every quotation must be for this
    requisition. A line may be split across orders by quantity; each order
    is checked against what the ones before it took, and either every PO is
    created or none is.
    """

    orders = payload.get("orders")
    if not isinstance(orders, list) or not orders:
        raise HTTPException(status_code=400, detail="Choose a vendor for at least one line.")
    if len(orders) > 50:
        raise HTTPException(status_code=400, detail="At most 50 purchase orders at once.")

    seen_quotes: set[int] = set()
    for order in orders:
        if not isinstance(order, dict):
            raise HTTPException(status_code=400, detail="Each order must say its quotation and lines.")
        try:
            qid = int(order.get("quotation_id") or 0)
            items = {int(i) for i in order.get("requisition_item_ids") or []}
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Each order must say its quotation and lines.")
        if not qid or not items:
            raise HTTPException(status_code=400, detail="Each order must say its quotation and at least one line.")
        if qid in seen_quotes:
            raise HTTPException(status_code=400, detail="One order per vendor: the same quotation was sent twice.")
        quote = db.query(VendorQuotation.requisition_id).filter(VendorQuotation.id == qid).first()
        if quote is None or quote.requisition_id != pr_id:
            raise HTTPException(status_code=400, detail="Every quotation must be for this requisition.")
        seen_quotes.add(qid)

    try:
        created = [create(order, current_user, db, commit=False) for order in orders]
        db.commit()
    except Exception:
        db.rollback()
        raise
    for po in created:
        db.refresh(po)
    return created


def create(payload: dict, current_user: dict, db: Session, *, commit: bool = True,
           into: PurchaseOrder | None = None) -> PurchaseOrder:
    """A draft PO to the vendor of ``quotation_id``, for the chosen lines.

    ``into`` is a draft being edited, its lines already taken off: it is
    filled again and keeps its number, creator and history.

    The requisition row is locked first, so two people creating POs for
    the same lines at once cannot both succeed.
    """

    try:
        quotation_id = int(payload.get("quotation_id") or 0)
    except (TypeError, ValueError):
        quotation_id = 0
    quotation = db.query(VendorQuotation).filter(VendorQuotation.id == quotation_id).first()
    if quotation is None:
        raise HTTPException(status_code=404, detail="Quotation not found.")

    pr = requisitions.get(quotation.requisition_id, db, lock=True)
    if pr.status != PRStatus.APPROVED:
        raise HTTPException(status_code=409, detail="A PO is raised only for an approved requisition.")
    if pr.procurement_status in (ProcurementStatus.CANCELLED, ProcurementStatus.ON_HOLD):
        raise HTTPException(status_code=409, detail="This requisition is on hold or cancelled.")
    requisitions.assert_purchase_approved(pr)

    if not quotation.is_latest:
        raise HTTPException(status_code=409, detail="Raise the PO from the latest version of the quotation.")
    if quotation.status in (QuotationStatus.DRAFT, QuotationStatus.REJECTED):
        raise HTTPException(status_code=409, detail="A draft or rejected quotation cannot become a PO.")
    if quotation.valid_until and quotation.valid_until < today():
        raise HTTPException(status_code=409, detail="This quotation has expired. Record a revised one first.")

    vendor = vendor_service.get(quotation.vendor_id, db)
    vendor_service.assert_usable(vendor)

    taken = ordered_items(pr.id, db)
    wanted = {int(i) for i in (payload.get("requisition_item_ids") or [])}
    quoted = [line for line in quotation.items if line.requisition_item_id]
    lines = [line for line in quoted if (not wanted or line.requisition_item_id in wanted)]
    if wanted - {line.requisition_item_id for line in quoted}:
        raise HTTPException(status_code=400, detail="Some chosen lines are not on this vendor's quotation.")
    clash = [line.product_name for line in lines if line.requisition_item_id in taken]
    if clash:
        raise HTTPException(status_code=409, detail=f"Already on another PO: {', '.join(clash)}.")
    if not lines:
        raise HTTPException(status_code=400, detail="Choose at least one line for this PO.")
    take = _quantities(payload, lines, pr, db)

    terms = _payment_terms(payload) if payload.get("payment_term_type") else None
    transport_included, transport_charge = _transport(payload)

    from app.services.sales_order_service import _hsn_for_sku

    who, name = actor(current_user, db)
    expected = None
    if quotation.delivery_days is not None:
        expected = today() + timedelta(days=quotation.delivery_days)
    elif pr.required_by:
        expected = pr.required_by

    vendor_address = ", ".join(p for p in (vendor.address, vendor.city, vendor.state, vendor.pin_code) if p)

    fields = dict(
        requisition_id=pr.id,
        sales_order_id=pr.sales_order_id,
        vendor_id=vendor.id,
        quotation_id=quotation.id,
        vendor_name=vendor.name,
        vendor_address=vendor_address or None,
        vendor_gstin=vendor.gstin,
        vendor_reference=quotation.vendor_reference,
        quotation_version=quotation.version_label,
        bill_to=text(payload.get("bill_to"), 600) or _bill_to(db),
        ship_to=(text(payload.get("ship_to"), 600)
                 or "\n".join(p for p in (pr.delivery_location, pr.delivery_address) if p)[:600]
                 or _bill_to(db)),
        payment_terms=(terms or {}).get("payment_terms") or quotation.payment_terms or vendor.payment_terms,
        delivery_terms=text(payload.get("delivery_terms"), 300) or quotation.delivery_terms,
        freight_terms=(
            "Included in the product price" if transport_included
            else f"Paid separately: Rs. {transport_charge:,.2f}" if transport_included is False
            else quotation.freight_terms or vendor.freight_terms
        ),
        warranty_terms=text(payload.get("warranty_terms"), 300) or quotation.warranty_terms or vendor.warranty_terms,
        transport_included=transport_included,
        transport_charge=transport_charge,
        terms=[t for t in (payload.get("terms") or DEFAULT_TERMS) if str(t).strip()],
        expected_delivery=expected,
        currency=quotation.currency,
        remarks=text(payload.get("remarks")),
    )
    if into is None:
        po = PurchaseOrder(po_number=next_reference(db, PurchaseOrder, "po_number", "PO"), status=POStatus.DRAFT,
                           created_by=who, created_by_name=name, **fields)
    else:
        po = into
        for key, value in fields.items():
            setattr(po, key, value)
    if terms:
        for key in ("payment_term_type", "advance_percent", "credit_days", "payment_mode"):
            setattr(po, key, terms[key])

    sums = {"gross": 0.0, "discount": 0.0, "taxable": 0.0, "gst": 0.0, "charges": 0.0, "total": 0.0}
    for line in lines:
        # Part of a split line: every quoted amount in proportion to the
        # quantity this vendor supplies.
        quantity = take[line.requisition_item_id]
        part = quantity / line.quantity if line.quantity else 1.0
        # Transport chosen on the PO replaces the freight quoted per line,
        # so it is never counted twice.
        quoted_freight = (line.freight or 0) * part
        freight = 0.0 if transport_included is not None else quoted_freight
        other = ((line.packing or 0) + (line.other_charges or 0)) * part
        line_total = money((line.total or 0) * part - (quoted_freight - freight))
        po.items.append(PurchaseOrderItem(
            requisition_item_id=line.requisition_item_id,
            quotation_item_id=line.id,
            product_name=line.vendor_product_name or line.product_name,
            sku=line.sku,
            hsn=line.hsn or (_hsn_for_sku(line.sku) if line.sku else None),
            description=", ".join(p for p in (line.brand, line.vendor_model) if p) or None,
            uom=line.uom,
            quantity=quantity,
            unit_rate=line.unit_rate,
            discount_amount=money((line.discount_amount or 0) * part),
            taxable_amount=money((line.taxable_amount or 0) * part),
            gst_rate=line.gst_rate,
            gst_amount=money((line.gst_amount or 0) * part),
            freight=money(freight),
            other_charges=money(other),
            total=line_total,
        ))
        sums["gross"] += quantity * line.unit_rate
        sums["discount"] += (line.discount_amount or 0) * part
        sums["taxable"] += (line.taxable_amount or 0) * part
        sums["gst"] += (line.gst_amount or 0) * part
        sums["charges"] += freight + other
        sums["total"] += line_total
    if transport_charge:
        sums["charges"] += transport_charge
        sums["total"] += transport_charge

    po.subtotal = money(sums["gross"])
    po.discount_total = money(sums["discount"])
    po.taxable_total = money(sums["taxable"])
    po.gst_total = money(sums["gst"])
    po.charges_total = money(sums["charges"])
    po.grand_total = money(sums["total"])

    db.add(po)
    db.flush()
    if terms:
        _rebuild_schedule(po, db)

    quotation.status = QuotationStatus.SELECTED
    previous = pr.procurement_status
    _sync_requisition(pr, db)

    if into is None:
        log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=pr.id,
            action="Purchase Order Created", previous={"procurement_status": previous},
            new={"po": po.po_number, "vendor": vendor.name, "total": po.grand_total,
                 "quotation": quotation.quotation_number, "lines": len(lines),
                 "procurement_status": pr.procurement_status})
    if not commit:
        db.flush()
        return po
    db.commit()
    db.refresh(po)
    return po


def update(po_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseOrder:
    """What may change on a draft: where it goes, when, and the payment
    terms - not the prices, which are the quotation's."""

    po = get(po_id, db, lock=True)
    if po.status != POStatus.DRAFT:
        raise HTTPException(status_code=409, detail="Only a draft PO can be changed.")

    before = {"ship_to": po.ship_to, "expected_delivery": iso(po.expected_delivery),
              "payment_terms": po.payment_terms}

    if "ship_to" in payload:
        po.ship_to = text(payload.get("ship_to"), 600)
    if "bill_to" in payload:
        po.bill_to = text(payload.get("bill_to"), 600)
    if "expected_delivery" in payload:
        value = payload.get("expected_delivery")
        try:
            po.expected_delivery = datetime.fromisoformat(str(value)[:10]).date() if value else None
        except ValueError:
            raise HTTPException(status_code=400, detail="Expected delivery is not a date.")
    if "terms" in payload:
        po.terms = [str(t).strip() for t in payload.get("terms") or [] if str(t).strip()]
    if "remarks" in payload:
        po.remarks = text(payload.get("remarks"))

    reschedule = "expected_delivery" in payload
    if payload.get("payment_term_type"):
        terms = _payment_terms(payload)
        for key, value in terms.items():
            setattr(po, key, value)
        reschedule = True
    if reschedule and po.payment_term_type:
        _rebuild_schedule(po, db)

    log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=po.requisition_id,
        action="Purchase Order Updated", previous=before,
        new={"ship_to": po.ship_to, "expected_delivery": iso(po.expected_delivery),
             "payment_terms": po.payment_terms})
    db.commit()
    db.refresh(po)
    return po


# ----------------------------------------------------------------------
# Approval: the amount bands, on the PO
# ----------------------------------------------------------------------
def approvals(po: PurchaseOrder, db: Session) -> list[PurchaseOrderApproval]:
    return (
        db.query(PurchaseOrderApproval)
        .filter(PurchaseOrderApproval.purchase_order_id == po.id)
        .order_by(PurchaseOrderApproval.round, PurchaseOrderApproval.level)
        .all()
    )


def pending_step(po: PurchaseOrder, db: Session) -> PurchaseOrderApproval | None:
    if po.status != POStatus.PENDING_APPROVAL:
        return None
    return (
        db.query(PurchaseOrderApproval)
        .filter(PurchaseOrderApproval.purchase_order_id == po.id,
                PurchaseOrderApproval.round == po.approval_round,
                PurchaseOrderApproval.decision == "PENDING")
        .first()
    )


def _creator(po: PurchaseOrder) -> set[str]:
    return {str(po.created_by)} if po.created_by else set()


def may_decide(step: PurchaseOrderApproval | None, po: PurchaseOrder, current_user: dict) -> bool:
    if step is None:
        return False
    return approval_chain.may_decide(step.approver_ids, current_user, exclude=_creator(po))


def assert_can_view(po: PurchaseOrder, current_user: dict, db: Session) -> None:
    """The purchase team, and anyone on the PO's approval chain - an approver
    may hold no procurement permission at all."""

    if is_super_admin(current_user) or any(
        has_permission(current_user, key, db) for key in ("purchase_order.read", "purchase_order.pay")
    ):
        return
    me = str(current_user.get("user_id") or "")
    for step in approvals(po, db):
        if me in [str(i) for i in step.approver_ids or []] or me == str(step.decided_by or ""):
            return
    raise HTTPException(status_code=403, detail="This purchase order is not yours to see.")


def _submit(po: PurchaseOrder, current_user: dict, db: Session) -> None:
    if not po.payment_term_type:
        raise HTTPException(status_code=400, detail="Set the payment terms before submitting the PO.")

    pr = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == po.requisition_id).first()
    po.approval_round = (po.approval_round or 0) + 1
    # The PO is the procurement person's: its chain runs up their reporting
    # line and their department (procurement), not the requester's. A PO
    # with no recorded creator falls back to the requester, as before.
    raiser = user_row(po.created_by, db) if po.created_by else None
    rows = approval_chain.build(
        masters.steps_for_amount(po.grand_total, db),
        requester_id=raiser.id if raiser else (pr.requested_by if pr else None),
        department_id=raiser.department_id if raiser else (pr.department_id if pr else None),
        exclude=_creator(po), db=db,
        company_id=pr.company_id if pr else None,
    )
    approval_chain.assert_decidable(rows, _creator(po), db)
    chain = [PurchaseOrderApproval(purchase_order_id=po.id, round=po.approval_round, **row) for row in rows]
    for row in chain:
        db.add(row)
    po.current_level = chain[0].level
    po.submitted_at = datetime.utcnow()

    notify(db, approval_chain.people(chain[0].approver_ids, db, exclude=_creator(po)), module=MODULE,
           entity_id=po.id, action="Purchase Order Waiting For Your Approval",
           message=f"{po.po_number} to {po.vendor_name} - ₹{po.grand_total:,.2f}"
                   f"{f' for {pr.pr_number}' if pr else ''}.",
           link=link(po), current_user=current_user)


def decide(po_id: int, decision: str, remarks: str | None, current_user: dict, db: Session) -> PurchaseOrder:
    """Approve or reject the step the PO is waiting on. A rejection sends
    it back to draft for procurement to change and resubmit."""

    decision = (decision or "").upper()
    if decision not in ("APPROVE", "REJECT"):
        raise HTTPException(status_code=400, detail="Approve or reject.")
    remarks = text(remarks, 2000)
    if decision == "REJECT" and not remarks:
        raise HTTPException(status_code=400, detail="Say why - a rejection needs remarks.")

    po = get(po_id, db, lock=True)
    step = pending_step(po, db)
    if step is None:
        raise HTTPException(status_code=409, detail="This purchase order is not waiting on an approval.")
    if str(current_user.get("user_id") or "") in _creator(po):
        raise HTTPException(status_code=403, detail="Someone other than the person who created the PO must approve it.")
    if not may_decide(step, po, current_user):
        raise HTTPException(status_code=403, detail="This purchase order is not waiting on you.")

    who, name = actor(current_user, db)
    now = datetime.utcnow()
    step.decided_by, step.decided_by_name, step.decided_at, step.remarks = who, name, now, remarks
    label = ApprovalStep.label(step.step)

    if decision == "APPROVE":
        step.decision = "APPROVED"
        following = (
            db.query(PurchaseOrderApproval)
            .filter(PurchaseOrderApproval.purchase_order_id == po.id,
                    PurchaseOrderApproval.round == po.approval_round,
                    PurchaseOrderApproval.level > step.level)
            .order_by(PurchaseOrderApproval.level)
            .first()
        )
        if following is not None:
            following.decision = "PENDING"
            po.current_level = following.level
            log(db, current_user, entity_type="purchase_order", entity_id=po.id,
                requisition_id=po.requisition_id, action=f"PO Approved By {label}", remarks=remarks,
                new={"next": ApprovalStep.label(following.step)})
            notify(db, approval_chain.people(following.approver_ids, db, exclude=_creator(po)), module=MODULE,
                   entity_id=po.id, action="Purchase Order Waiting For Your Approval",
                   message=f"{po.po_number} to {po.vendor_name} - ₹{po.grand_total:,.2f} was approved by "
                           f"{name} ({label}) and now needs your approval.",
                   link=link(po), current_user=current_user)
        else:
            po.status = POStatus.APPROVED
            po.current_level = None
            po.approved_by, po.approved_by_name, po.approved_at = who, name, now
            log(db, current_user, entity_type="purchase_order", entity_id=po.id,
                requisition_id=po.requisition_id, action="Purchase Order Approved", remarks=remarks,
                previous={"status": POStatus.PENDING_APPROVAL}, new={"status": po.status})
            notify(db, [str(po.created_by)] if po.created_by else [], module=MODULE, entity_id=po.id,
                   action="Purchase Order Approved", message=f"{po.po_number} is approved and can be sent.",
                   link=link(po), current_user=current_user)
            # Approved, it goes to accounts for payment as the schedule falls due.
            from app.services.procurement.common import holders_of

            notify(db, holders_of("purchase_order.pay", db), module=MODULE, entity_id=po.id,
                   action="Purchase Order Approved For Payment",
                   message=f"{po.po_number} to {po.vendor_name} - ₹{po.grand_total:,.2f}, "
                           f"{po.payment_terms or 'terms on the PO'}.",
                   link=link(po), current_user=current_user)
    else:
        step.decision = "REJECTED"
        po.status = POStatus.DRAFT
        po.current_level = None
        for later in db.query(PurchaseOrderApproval).filter(
            PurchaseOrderApproval.purchase_order_id == po.id,
            PurchaseOrderApproval.round == po.approval_round,
            PurchaseOrderApproval.decision == "WAITING",
        ):
            later.decision = "SKIPPED"
        log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=po.requisition_id,
            action="Purchase Order Rejected", remarks=remarks,
            previous={"status": POStatus.PENDING_APPROVAL}, new={"status": po.status})
        notify(db, [str(po.created_by)] if po.created_by else [], module=MODULE, entity_id=po.id,
               action="Purchase Order Rejected", message=f"{po.po_number}: {remarks}",
               link=link(po), current_user=current_user)

    pr = requisitions.get(po.requisition_id, db, lock=True)
    _sync_requisition(pr, db)
    db.commit()
    db.refresh(po)
    return po


#: The moves the purchase team makes by hand. Approval is decide() above.
ACTIONS = {
    "SUBMIT": POStatus.PENDING_APPROVAL,
    "SEND": POStatus.SENT,
    "ACKNOWLEDGE": POStatus.ACKNOWLEDGED,
    "CLOSE": POStatus.CLOSED,
    "CANCEL": POStatus.CANCELLED,
}

LABELS = {
    "SUBMIT": "Purchase Order Submitted For Approval",
    "SEND": "Purchase Order Sent To Vendor",
    "ACKNOWLEDGE": "Purchase Order Acknowledged By Vendor",
    "CLOSE": "Purchase Order Closed",
    "CANCEL": "Purchase Order Cancelled",
}


def _assert_goods_in(po: PurchaseOrder, db: Session) -> None:
    """A PO bought for a pre-requisition that went through stock allocation
    cannot be closed while goods are still to come in: the requester is given
    what arrives, and is waiting for all of it. Closing the order would leave
    the request open for good. Receive the rest on Stock In, or cancel the PO
    (its lines go back to being sourced). Orders for older requests and a
    procurement team's own PRs have no one waiting and close as before."""

    pr = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == po.requisition_id).first()
    if pr is None or pr.allocated_at is None or (pr.purchase_number is not None and pr.purchase_number == pr.pr_number):
        return
    short = [i.product_name or i.sku for i in po.items if (i.received_quantity or 0) + 1e-9 < i.quantity]
    if short:
        raise HTTPException(
            status_code=409,
            detail=(f"{po.po_number} still has goods to come in ({', '.join(short)}). Receive them on Stock In first "
                    f"so {pr.requester_name or 'the requester'} gets them, or cancel the PO."),
        )


def _release_quotation(quotation_id: int, po_id: int, db: Session) -> None:
    """The quotation is free again unless another live PO still uses it: it
    can be revised, or a new PO raised from it."""

    still_used = db.query(PurchaseOrder.id).filter(
        PurchaseOrder.quotation_id == quotation_id, PurchaseOrder.status.in_(LIVE), PurchaseOrder.id != po_id
    ).first()
    quotation = db.query(VendorQuotation).filter(VendorQuotation.id == quotation_id).first()
    if quotation is not None and not still_used and quotation.status == QuotationStatus.SELECTED:
        quotation.status = (
            QuotationStatus.FINAL if quotation.version_label == "Final Negotiated" else QuotationStatus.RECEIVED
        )


def act(po_id: int, action: str, remarks: str | None, current_user: dict, db: Session) -> PurchaseOrder:
    from app.services.procurement.common import require

    action = (action or "").upper()
    if action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown purchase order action {action}.")
    require(current_user, "purchase_order.manage", db)

    target = ACTIONS[action]
    po = get(po_id, db, lock=True)
    remarks = text(remarks, 2000)

    if target not in POStatus.MOVES.get(po.status, ()):
        raise HTTPException(
            status_code=409,
            detail=f"A {po.status.replace('_', ' ').lower()} PO cannot move to {target.replace('_', ' ').lower()}.",
        )
    if action == "CLOSE":
        _assert_goods_in(po, db)
    if action == "CANCEL" and not remarks:
        raise HTTPException(status_code=400, detail="Say why - cancelling a PO needs remarks.")
    if action == "CANCEL" and db.query(PurchaseOrderPayment.id).filter(
        PurchaseOrderPayment.purchase_order_id == po.id, PurchaseOrderPayment.status == "PAID"
    ).first():
        raise HTTPException(status_code=409, detail="Money has been paid against this PO; it cannot be cancelled.")

    previous = po.status
    now = datetime.utcnow()

    if action == "SUBMIT":
        _submit(po, current_user, db)
    elif action == "SEND":
        po.sent_at = now
    elif action == "ACKNOWLEDGE":
        po.acknowledged_at = now
    elif action == "CLOSE":
        po.closed_at = now
    elif action == "CANCEL":
        for step in db.query(PurchaseOrderApproval).filter(
            PurchaseOrderApproval.purchase_order_id == po.id,
            PurchaseOrderApproval.decision.in_(("PENDING", "WAITING")),
        ):
            step.decision = "SKIPPED"
        po.current_level = None
    po.status = target

    if action == "CANCEL":
        db.flush()
        _release_quotation(po.quotation_id, po.id, db)

    pr = requisitions.get(po.requisition_id, db, lock=True)
    _sync_requisition(pr, db)
    log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=po.requisition_id,
        action=LABELS[action], previous={"status": previous}, new={"status": po.status}, remarks=remarks)
    db.commit()
    db.refresh(po)
    return po


# ----------------------------------------------------------------------
# Payments
# ----------------------------------------------------------------------
def _payment(po: PurchaseOrder, payment_id: int, db: Session) -> PurchaseOrderPayment:
    row = db.query(PurchaseOrderPayment).filter(
        PurchaseOrderPayment.id == payment_id, PurchaseOrderPayment.purchase_order_id == po.id
    ).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Instalment not found on this PO.")
    return row


def _day(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} is not a date.")


#: Who does what to an instalment. Procurement fills in the cheque or
#: transfer and submits it; accounts approve it (or send it back) and
#: then mark it paid.
DETAILS_PERMISSION = "purchase_order.manage"
ACCOUNTS_PERMISSION = "purchase_order.pay"

#: Statuses in which procurement may still change the details.
EDITABLE_PAYMENT = ("PENDING", "RETURNED")


def _details_missing(row: PurchaseOrderPayment) -> str | None:
    if row.mode == "PDC":
        if not (row.cheque_number and row.bank_name and row.cheque_date):
            return "Enter the cheque number, bank and cheque date first."
    elif row.mode == "BANK_TRANSFER":
        if not row.bank_name:
            return "Enter the bank the transfer is made from first."
    else:
        return "Choose how it is paid: bank transfer or post-dated cheque."
    return None


def update_payment(po_id: int, payment_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseOrder:
    """Procurement filling in one instalment: how it is paid, the bank, the
    cheque. Only while it is still with procurement - once submitted,
    accounts have it, and a rejection hands it back.

    Approving and paying are separate steps (payment_action), done by
    accounts.
    """

    require(current_user, DETAILS_PERMISSION, db)
    if "paid" in payload:
        raise HTTPException(
            status_code=400,
            detail="Submit the instalment to accounts; they approve it and mark it paid.",
        )

    po = get(po_id, db, lock=True)
    if po.status == POStatus.CANCELLED:
        raise HTTPException(status_code=409, detail="This PO is cancelled.")
    row = _payment(po, payment_id, db)
    if row.status not in EDITABLE_PAYMENT:
        raise HTTPException(
            status_code=409,
            detail=f"This instalment is {row.status.lower()}; ask accounts to send it back to change it.",
        )
    before = {"status": row.status, "mode": row.mode, "amount": row.amount}

    if "mode" in payload:
        mode = (text(payload.get("mode")) or "").upper() or None
        if mode is not None and mode not in PAYMENT_MODES:
            raise HTTPException(status_code=400, detail="Payment is by bank transfer or post-dated cheque.")
        row.mode = mode
    for key, limit in (("bank_name", 150), ("cheque_number", 50), ("reference", 150), ("remarks", 500)):
        if key in payload:
            setattr(row, key, text(payload.get(key), limit))
    if "cheque_date" in payload:
        row.cheque_date = _day(payload.get("cheque_date"), "Cheque date")
    if "due_date" in payload:
        row.due_date = _day(payload.get("due_date"), "Due date")

    log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=po.requisition_id,
        action="Payment Updated", previous=before,
        new={"instalment": row.label, "status": row.status, "mode": row.mode, "amount": row.amount})
    db.commit()
    db.refresh(po)
    return po


#: action -> (permission, statuses it may come from, status it goes to, log entry)
PAYMENT_ACTIONS = {
    "SUBMIT": (DETAILS_PERMISSION, EDITABLE_PAYMENT, "SUBMITTED", "Payment Submitted To Accounts"),
    "APPROVE": (ACCOUNTS_PERMISSION, ("SUBMITTED",), "APPROVED", "Payment Approved By Accounts"),
    "REJECT": (ACCOUNTS_PERMISSION, ("SUBMITTED",), "RETURNED", "Payment Returned By Accounts"),
    "MARK_PAID": (ACCOUNTS_PERMISSION, ("APPROVED",), "PAID", "Payment Marked Paid"),
}


def payment_action(po_id: int, payment_id: int, action: str | None, remarks: str | None,
                   current_user: dict, db: Session, *, paid: dict | None = None) -> PurchaseOrder:
    """Move one instalment along: procurement submits it to accounts with
    its details; accounts approve it or return it with a reason, then
    mark it paid once the money has gone."""

    key = (action or "").strip().upper()
    if key not in PAYMENT_ACTIONS:
        raise HTTPException(status_code=400, detail="Action must be SUBMIT, APPROVE, REJECT or MARK_PAID.")
    permission, sources, target, entry = PAYMENT_ACTIONS[key]
    require(current_user, permission, db)

    po = get(po_id, db, lock=True)
    if po.status not in PAYABLE:
        raise HTTPException(status_code=409, detail="Payments are made once the PO is approved.")
    row = _payment(po, payment_id, db)
    if row.status not in sources:
        raise HTTPException(
            status_code=409,
            detail=f"This instalment is {row.status.lower()}; it cannot be {entry.split(' ')[1].lower()} now.",
        )

    note = text(remarks, 500)
    if key == "REJECT" and not note:
        raise HTTPException(status_code=400, detail="Say why it is being returned - procurement sees the reason.")
    if key == "SUBMIT":
        missing = _details_missing(row)
        if missing:
            raise HTTPException(status_code=400, detail=missing)

    who, name = actor(current_user, db)
    now = datetime.utcnow()
    previous = row.status
    row.status = target

    if key == "SUBMIT":
        row.submitted_at, row.submitted_by, row.submitted_by_name = now, who, name
        row.returned_reason = None
    elif key == "APPROVE":
        row.approved_at, row.approved_by_name = now, name
    elif key == "REJECT":
        row.returned_reason, row.returned_at, row.returned_by_name = note, now, name
    elif key == "MARK_PAID":
        row.paid_at, row.paid_by, row.paid_by_name = now, who, name
        # What accounts record with the payment: all optional, all checked.
        paid = paid or {}
        row.paid_reference = text(paid.get("paid_reference"), 150)
        when = paid.get("paid_on")
        if when not in (None, ""):
            try:
                when = date.fromisoformat(str(when)[:10])
            except ValueError:
                raise HTTPException(status_code=400, detail="The paid-on date is not a date.")
            if when > today():
                raise HTTPException(status_code=400, detail="The paid-on date cannot be in the future.")
        row.paid_on = when or today()
        row.proof = attachments(paid.get("proof")) or None
    if note and key != "REJECT":
        row.remarks = note

    log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=po.requisition_id,
        action=entry, remarks=note or None,
        previous={"instalment": row.label, "status": previous},
        new={"instalment": row.label, "status": target, "mode": row.mode, "amount": row.amount,
             **({"paid_reference": row.paid_reference, "paid_on": iso(row.paid_on),
                 "proof": len(row.proof or [])} if key == "MARK_PAID" else {})})

    # Whoever acts next is told: accounts on a submission, procurement when
    # accounts send it back. The daily reminder covers the rest. Added in
    # this transaction (notify does not commit), so step and notice are
    # saved together.
    amount = f"Rs {row.amount:,.2f}"
    if key == "SUBMIT":
        notify(db, holders_of(ACCOUNTS_PERMISSION, db), module=MODULE, entity_id=po.id,
               action="Payment To Approve", link=link(po), current_user=current_user,
               message=f"{po.po_number}: {row.label} of {amount} to {po.vendor_name or 'the vendor'} is waiting for your approval.")
    elif key == "REJECT":
        notify(db, [row.submitted_by, po.created_by], module=MODULE, entity_id=po.id,
               action="Payment Returned", link=link(po), current_user=current_user,
               message=f"{po.po_number}: accounts returned {row.label} of {amount} - {note}")

    db.commit()
    db.refresh(po)
    return po


def payments(po: PurchaseOrder, db: Session) -> list[dict]:
    rows = (
        db.query(PurchaseOrderPayment)
        .filter(PurchaseOrderPayment.purchase_order_id == po.id)
        .order_by(PurchaseOrderPayment.line_no)
        .all()
    )
    return [
        {
            "id": r.id,
            "line_no": r.line_no,
            "label": r.label,
            "percent": r.percent,
            "amount": r.amount,
            "due_date": r.due_date.isoformat() if r.due_date else None,
            "week": r.due_date.isocalendar()[1] if r.due_date else None,
            "mode": r.mode,
            "bank_name": r.bank_name,
            "cheque_number": r.cheque_number,
            "cheque_date": r.cheque_date.isoformat() if r.cheque_date else None,
            "reference": r.reference,
            "status": r.status,
            "submitted_at": iso(r.submitted_at),
            "submitted_by_name": r.submitted_by_name,
            "approved_at": iso(r.approved_at),
            "approved_by_name": r.approved_by_name,
            "returned_reason": r.returned_reason,
            "returned_at": iso(r.returned_at),
            "returned_by_name": r.returned_by_name,
            "paid_at": iso(r.paid_at),
            "paid_by_name": r.paid_by_name,
            "paid_reference": r.paid_reference,
            "paid_on": r.paid_on.isoformat() if r.paid_on else None,
            "proof": r.proof or [],
            "remarks": r.remarks,
        }
        for r in rows
    ]


# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------
def serialize_step(step: PurchaseOrderApproval, db: Session) -> dict:
    from app.services.procurement.common import names_for

    return {
        "id": step.id,
        "round": step.round,
        "level": step.level,
        "step": step.step,
        "step_label": ApprovalStep.label(step.step),
        "approver_label": step.approver_label or ", ".join(names_for(step.approver_ids, db)) or "Super admins",
        "decision": step.decision,
        "decided_by_name": step.decided_by_name,
        "decided_at": iso(step.decided_at),
        "remarks": step.remarks,
    }


_UNSET = object()


def request_info(pr: PurchaseRequisition, db: Session) -> dict:
    """Who asked for the goods and for what: the 'Requester Info' of a PO,
    on its own page and on the form that is filled from the request."""

    requester = user_row(pr.requested_by, db)
    return {
        "pr_number": pr.pr_number, "employee_id": pr.employee_id, "requester_name": pr.requester_name,
        "requester_location": requester.location if requester else None,
        "department_name": pr.department_name, "company_name": pr.company_name,
        "purchase_type_label": requisitions.type_label(pr) if pr.purchase_type else None,
        "required_by": iso(pr.required_by),
    }


def serialize(po: PurchaseOrder, db: Session, *, full: bool = True, current_user: dict | None = None,
              pr=_UNSET, quote=_UNSET, step=_UNSET, item_count: int | None = None, vendor=_UNSET) -> dict:
    """One PO. A list passes what it already looked up for the whole page
    (serialize_many), so a row costs no queries of its own."""

    if pr is _UNSET:
        pr = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == po.requisition_id).first()
    if quote is _UNSET:
        quote = db.query(VendorQuotation.quotation_number).filter(VendorQuotation.id == po.quotation_id).scalar()
    if step is _UNSET:
        step = pending_step(po, db)
    if vendor is _UNSET:
        vendor = db.query(Vendor).filter(Vendor.id == po.vendor_id).first()

    data = {
        "id": po.id,
        "po_number": po.po_number,
        "po_date": iso(po.po_date),
        "requisition_id": po.requisition_id,
        "pr_number": pr.pr_number if pr else None,
        "sales_order_id": po.sales_order_id,
        "sales_order_number": pr.sales_order_number if pr else None,
        "vendor_id": po.vendor_id,
        "vendor_name": po.vendor_name,
        "vendor_address": po.vendor_address,
        "vendor_gstin": po.vendor_gstin,
        "vendor_reference": po.vendor_reference,
        "contact_name": po.contact_name,
        "contact_designation": po.contact_designation,
        "contact_mobile": po.contact_mobile,
        "contact_email": po.contact_email,
        "quotation_id": po.quotation_id,
        "quotation_number": quote,
        "quotation_version": po.quotation_version,
        "bill_to": po.bill_to,
        "ship_to": po.ship_to,
        "payment_terms": po.payment_terms,
        "payment_term_type": po.payment_term_type,
        "advance_percent": po.advance_percent,
        "credit_days": po.credit_days,
        "payment_mode": po.payment_mode,
        "delivery_terms": po.delivery_terms,
        "freight_terms": po.freight_terms,
        "warranty_terms": po.warranty_terms,
        "transport_included": po.transport_included,
        "transport_charge": po.transport_charge,
        "terms": po.terms or [],
        "expected_delivery": po.expected_delivery.isoformat() if po.expected_delivery else None,
        "currency": po.currency,
        "subtotal": po.subtotal,
        "discount_total": po.discount_total,
        "taxable_total": po.taxable_total,
        "gst_total": po.gst_total,
        "charges_total": po.charges_total,
        "grand_total": po.grand_total,
        "status": po.status,
        "submitted_at": iso(po.submitted_at),
        "approved_by_name": po.approved_by_name,
        "approved_at": iso(po.approved_at),
        "sent_at": iso(po.sent_at),
        "acknowledged_at": iso(po.acknowledged_at),
        "closed_at": iso(po.closed_at),
        "remarks": po.remarks,
        "created_by": str(po.created_by) if po.created_by else None,
        "created_by_name": po.created_by_name,
        "created_at": iso(po.created_at),
        "item_count": item_count if item_count is not None else len(po.items or []),
        "next_actions": [a for a, target in ACTIONS.items() if target in POStatus.MOVES.get(po.status, ())],
        "waiting_on": serialize_step(step, db) if step else None,
        "requester_name": pr.requester_name if pr else None,
        # The list's own columns: who the vendor is and where, what the
        # order is for, who in procurement has it and when the request began.
        "vendor_email": vendor.email if vendor else None,
        "vendor_location": ", ".join(p for p in (vendor.city, vendor.state) if p) if vendor else None,
        "purpose": requisitions.type_label(pr) if pr and pr.purchase_type else None,
        "assigned_name": (pr.assigned_name if pr and pr.assigned_name else po.created_by_name),
        "pr_date": iso(pr.created_at) if pr else None,
    }
    if current_user is not None:
        data["can_decide"] = may_decide(step, po, current_user)
        # Which payment steps this person may take; the server checks
        # again on every action.
        data["can_submit_payments"] = has_permission(current_user, DETAILS_PERMISSION, db)
        data["can_approve_payments"] = has_permission(current_user, ACCOUNTS_PERMISSION, db)

    if full:
        data["items"] = [
            {
                "id": i.id,
                "requisition_item_id": i.requisition_item_id,
                "quotation_item_id": i.quotation_item_id,
                "product_name": i.product_name,
                "sku": i.sku,
                "hsn": i.hsn,
                "description": i.description,
                "uom": i.uom,
                "quantity": i.quantity,
                "received_quantity": i.received_quantity,
                "unit_rate": i.unit_rate,
                "discount_amount": i.discount_amount,
                "taxable_amount": i.taxable_amount,
                "gst_rate": i.gst_rate,
                "gst_amount": i.gst_amount,
                "freight": i.freight,
                "other_charges": i.other_charges,
                "total": i.total,
            }
            for i in po.items
        ]
        # The request behind the order and the vendor, as the detail page shows them.
        data["requisition"] = request_info(pr, db) if pr else None
        data["vendor"] = {
            "name": vendor.name, "contact_person": vendor.contact_person, "designation": vendor.designation,
            "mobile": vendor.mobile, "email": vendor.email, "address": vendor.address, "city": vendor.city,
            "state": vendor.state, "pin_code": vendor.pin_code, "gstin": vendor.gstin, "pan": vendor.pan,
        } if vendor else None
        data["approvals"] = [serialize_step(a, db) for a in approvals(po, db)]
        data["payments"] = payments(po, db)
        # The files sent with the order, kept with the vendor's quotation.
        files = db.query(VendorQuotation.attachments).filter(VendorQuotation.id == po.quotation_id).scalar()
        data["attachments"] = files or []
        data["activity"] = activity_rows(db, entity_type="purchase_order", entity_id=po.id)

    return data


def serialize_many(pos: list[PurchaseOrder], db: Session, current_user: dict | None = None) -> list[dict]:
    """A page of POs with their requisitions, quotation numbers, pending
    steps and line counts read once for the page."""

    from sqlalchemy import func

    if not pos:
        return []
    ids = [po.id for po in pos]
    prs = {pr.id: pr for pr in db.query(PurchaseRequisition).filter(
        PurchaseRequisition.id.in_({po.requisition_id for po in pos})).all()}
    quotes = dict(db.query(VendorQuotation.id, VendorQuotation.quotation_number).filter(
        VendorQuotation.id.in_({po.quotation_id for po in pos})).all())
    rounds = {po.id: po.approval_round for po in pos if po.status == POStatus.PENDING_APPROVAL}
    steps = {}
    if rounds:
        for row in db.query(PurchaseOrderApproval).filter(
            PurchaseOrderApproval.purchase_order_id.in_(list(rounds)),
            PurchaseOrderApproval.decision == "PENDING",
        ).all():
            if rounds.get(row.purchase_order_id) == row.round:
                steps[row.purchase_order_id] = row
    counts = dict(
        db.query(PurchaseOrderItem.purchase_order_id, func.count(PurchaseOrderItem.id))
        .filter(PurchaseOrderItem.purchase_order_id.in_(ids))
        .group_by(PurchaseOrderItem.purchase_order_id).all()
    )
    vendors = {v.id: v for v in db.query(Vendor).filter(Vendor.id.in_({po.vendor_id for po in pos})).all()}
    return [
        serialize(po, db, full=False, current_user=current_user, pr=prs.get(po.requisition_id),
                  quote=quotes.get(po.quotation_id), step=steps.get(po.id), item_count=counts.get(po.id, 0),
                  vendor=vendors.get(po.vendor_id))
        for po in pos
    ]


#: The tabs on the Purchase Order list, each a group of statuses.
STAGES = {
    "draft": (POStatus.DRAFT,),
    "pending": (POStatus.PENDING_APPROVAL,),
    "confirmed": (POStatus.APPROVED, POStatus.SENT, POStatus.ACKNOWLEDGED, POStatus.PARTIALLY_RECEIVED),
    "completed": (POStatus.FULLY_RECEIVED, POStatus.CLOSED),
    "cancelled": (POStatus.CANCELLED,),
}


#: The columns the Purchase Order list can be sorted by.
SORTS = {
    "po_number": PurchaseOrder.po_number,
    "vendor": PurchaseOrder.vendor_name,
    "value": PurchaseOrder.grand_total,
    "status": PurchaseOrder.status,
    "pr_date": PurchaseRequisition.created_at,
}


def list_orders(db: Session, *, search: str | None = None, status: str | None = None,
                vendor_id: int | None = None, requisition_id: int | None = None,
                page: int = 1, size: int = 20, stage: str | None = None,
                sort: str | None = None, direction: str | None = None) -> dict:
    query = db.query(PurchaseOrder)

    from sqlalchemy import func

    counts = dict(db.query(PurchaseOrder.status, func.count(PurchaseOrder.id)).group_by(PurchaseOrder.status).all())
    stages = {name: sum(counts.get(s, 0) for s in statuses) for name, statuses in STAGES.items()}
    stages["all"] = sum(counts.values())

    if stage:
        if stage.lower() not in STAGES:
            raise HTTPException(status_code=400, detail=f"Unknown stage {stage}.")
        query = query.filter(PurchaseOrder.status.in_(STAGES[stage.lower()]))
    if status:
        query = query.filter(PurchaseOrder.status == status.upper())
    if vendor_id:
        query = query.filter(PurchaseOrder.vendor_id == vendor_id)
    if requisition_id:
        query = query.filter(PurchaseOrder.requisition_id == requisition_id)
    if search:
        like = f"%{search.strip()}%"
        query = query.filter(or_(PurchaseOrder.po_number.ilike(like), PurchaseOrder.vendor_name.ilike(like)))

    if sort:
        if sort not in SORTS:
            raise HTTPException(status_code=400, detail=f"Cannot sort purchase orders by {sort}.")
        if direction and direction.lower() not in ("asc", "desc"):
            raise HTTPException(status_code=400, detail="Sort ascending (asc) or descending (desc).")
        if sort == "pr_date":
            query = query.join(PurchaseRequisition, PurchaseRequisition.id == PurchaseOrder.requisition_id)
        column = SORTS[sort]
        order = (column.asc() if (direction or "asc").lower() == "asc" else column.desc(), PurchaseOrder.id.desc())
    else:
        order = (PurchaseOrder.id.desc(),)

    total = query.count()
    size = min(max(size, 1), 100)
    rows = query.order_by(*order).offset(max(0, (page - 1) * size)).limit(size).all()
    return {"data": serialize_many(rows, db), "total": total, "counts": counts, "stages": stages,
            "summary": summary(db)}


# ----------------------------------------------------------------------
# New Purchase Order: raised directly, the way a sales order is
# ----------------------------------------------------------------------
#: GST slabs a line may carry.
GST_RATES = (0, 5, 12, 18, 28)
MAX_DIRECT_LINES = 100


def _gst_rate(number: int, raw: dict) -> float:
    """A form line's GST slab, 18% when none was chosen."""

    try:
        gst = float(raw.get("gst_rate") if raw.get("gst_rate") not in (None, "") else 18)
    except (TypeError, ValueError):
        gst = -1
    if gst not in GST_RATES:
        raise HTTPException(status_code=400, detail=f"Line {number} GST is one of {', '.join(map(str, GST_RATES))}%.")
    return gst


def _added_line(number: int, raw: dict, company_id: str) -> PurchaseOrderItem:
    """A product the requisition does not list, added on the order itself. It
    has no requisition line, so the requisition is left as it was approved;
    the order's own approval by amount covers it with the rest."""

    from app.services.procurement.quotations import price_line
    from app.services.sales_order_service import _hsn_for_sku
    from app.services.stock.documents import catalogue_product

    sku = (text(raw.get("sku"), 100) or "").upper() or None
    name = text(raw.get("product_name"), 300)
    if sku:
        product = catalogue_product(sku, company_id)
        if product is None:
            raise HTTPException(status_code=400, detail=f"Line {number}: {sku} is not in this company's catalogue.")
        name = name or product.get("name")
    if not name:
        raise HTTPException(status_code=400, detail=f"Line {number} needs a product.")
    if raw.get("unit_rate") in (None, ""):
        raise HTTPException(status_code=400, detail=f"Line {number} needs a rate.")
    figures = price_line({"quantity": raw.get("quantity"), "unit_rate": raw.get("unit_rate"),
                          "gst_rate": _gst_rate(number, raw)}, number)
    return PurchaseOrderItem(
        product_name=name, sku=sku, hsn=text(raw.get("hsn"), 20) or (_hsn_for_sku(sku) if sku else None),
        description=text(raw.get("description"), 500), uom=text(raw.get("uom"), 30) or "Nos",
        **{key: figures[key] for key in ("quantity", "unit_rate", "discount_amount", "taxable_amount",
                                         "gst_rate", "gst_amount", "total")},
    )


def _company_bill_to(company) -> str:
    """The company's name, address and GSTIN, as the PO's Bill To."""

    place = " ".join(p for p in (company.city, company.state, company.postal_code) if p)
    lines = [company.company_name, company.address_line_1, company.address_line_2, place]
    if company.gst_number:
        lines.append(f"GSTIN: {company.gst_number}")
    return "\n".join(line for line in lines if line)


def form_meta(current_user: dict, db: Session) -> dict:
    """What the New Purchase Order form offers: the caller's companies, each
    with its Bill To and active warehouses to ship to, and the standard terms."""

    from app.models.company import Company

    require(current_user, "purchase_order.manage", db)
    allowed = [c["id"] for c in masters.company_options(current_user, db)]
    companies = db.query(Company).filter(Company.id.in_(allowed or ["00000000-0000-0000-0000-000000000000"])).all()
    stores = masters.warehouses_of([c.id for c in companies], db)
    return {
        "companies": [
            {
                "id": str(c.id),
                "name": c.company_name,
                "bill_to": _company_bill_to(c),
                "warehouses": [
                    {"id": str(w.id), "name": w.location_name,
                     "address": "\n".join(p for p in (w.location_name, masters.warehouse_address(w)) if p)}
                    for w in stores if w.company_id == c.id
                ],
            }
            for c in sorted(companies, key=lambda c: c.company_name)
        ],
        "terms": DEFAULT_TERMS,
        "gst_rates": list(GST_RATES),
        # The number the order will take, unless someone saves one first.
        "next_number": peek_reference(db, PurchaseOrder, "po_number", "PO"),
    }


def catalogue(company_id: str, search: str | None, current_user: dict, db: Session) -> list[dict]:
    """The company's catalogue for the product picker, with each SKU's HSN.
    Only for a company the caller may buy for."""

    from app.services.sales_order_service import _hsn_for_sku
    from app.services.stock.documents import company_catalogue

    require(current_user, "purchase_order.manage", db)
    if company_id not in {c["id"] for c in masters.company_options(current_user, db)}:
        raise HTTPException(status_code=404, detail="Company not found.")
    # Up to 200, so the picker can filter as the buyer types.
    return [{**p, "hsn": _hsn_for_sku(p["sku"])} for p in company_catalogue(company_id, search, limit=200)]


def _direct_date(value, field: str) -> date:
    if value in (None, ""):
        raise HTTPException(status_code=400, detail=f"Enter the {field}.")
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail=f"The {field} is not a date.")


def _direct_contact(payload: dict) -> dict:
    """Who to reach at the vendor about the order: all four are asked for."""

    name = text(payload.get("contact_name"), 150)
    designation = text(payload.get("contact_designation"), 100)
    if not name:
        raise HTTPException(status_code=400, detail="Enter the primary contact's full name.")
    if not designation:
        raise HTTPException(status_code=400, detail="Enter the primary contact's designation.")
    code = text(payload.get("contact_dial_code"), 6) or "+91"
    if not re.fullmatch(r"\+\d{1,4}", code):
        raise HTTPException(status_code=400, detail="Choose the mobile number's country code.")
    number = text(payload.get("contact_mobile"), 30)
    if code == "+91":
        check_mobile(number, required=True)
    elif not number or not 6 <= len(digits(number)) <= 15:
        raise HTTPException(status_code=400, detail="Enter the primary contact's mobile number.")
    number = digits(number)
    email = check_email(payload.get("contact_email"), required=True)
    return {"contact_name": name, "contact_designation": designation,
            "contact_mobile": f"{code} {number}", "contact_email": email[:200]}


def _typed_ship_to(parts) -> str:
    """A delivery address typed into the form, checked and laid out as the
    purchase requisition's is."""

    from app.services.procurement.purchase_request import ADDRESS_REQUIRED, _address_parts, _address_text

    checked = _address_parts("Delivery address", parts)
    if not checked or not all(checked.get(key) for key in ADDRESS_REQUIRED):
        raise HTTPException(status_code=400,
                            detail="Complete the delivery address (street address, PIN code, city and state).")
    return _address_text(checked)[:600]


def _checked_form(payload: dict, current_user: dict, db: Session) -> tuple[str, int, date, str, list]:
    """The order form's own checks: (company, vendor, delivery date, ship to,
    lines). A new order and an edited one pass the same."""

    company_id = text(payload.get("company_id"), 60)
    if company_id not in {c["id"] for c in masters.company_options(current_user, db)}:
        raise HTTPException(status_code=400, detail="Choose one of your companies to buy for.")
    try:
        vendor_id = int(payload.get("vendor_id") or 0)
    except (TypeError, ValueError):
        vendor_id = 0
    if not vendor_id:
        raise HTTPException(status_code=400, detail="Choose the vendor.")
    if not payload.get("payment_term_type"):
        raise HTTPException(status_code=400, detail="Choose the payment terms.")
    expected = _direct_date(payload.get("expected_delivery"), "expected delivery date")
    if expected < today():
        raise HTTPException(status_code=400, detail="The expected delivery date cannot be in the past.")
    _direct_contact(payload)
    ship_to = _typed_ship_to(payload["ship_parts"]) if payload.get("ship_parts") else text(payload.get("ship_to"), 600)
    if not ship_to:
        raise HTTPException(status_code=400, detail="Enter where the goods are to be delivered (Ship To).")

    raw_lines = payload.get("items") or []
    if not isinstance(raw_lines, list) or not raw_lines:
        raise HTTPException(status_code=400, detail="Add at least one product.")
    if len(raw_lines) > MAX_DIRECT_LINES:
        raise HTTPException(status_code=400, detail=f"A PO takes up to {MAX_DIRECT_LINES} lines.")
    if any(not isinstance(raw, dict) for raw in raw_lines):
        raise HTTPException(status_code=400, detail="Each product line must be an object.")

    return company_id, vendor_id, expected, ship_to, raw_lines


def create_direct(payload: dict, current_user: dict, db: Session) -> PurchaseOrder:
    """A PO raised straight from the New Purchase Order form.

    Under the hood it is the same chain the desk builds - a requisition
    raised by procurement (no manager approval, as on New Procurement), the
    vendor's prices recorded as their quotation, then the PO - all in one
    transaction, so a refusal at any step saves nothing. Approvals by
    amount, payments, goods receipt and the PDF then work as for any PO.
    """

    from app.services.procurement import quotations
    from app.services.stock.documents import catalogue_product

    require(current_user, "purchase_order.manage", db)
    require(current_user, "procurement.manage", db)
    company_id, vendor_id, expected, ship_to, raw_lines = _checked_form(payload, current_user, db)

    if payload.get("requisition_id") not in (None, ""):
        return _direct_against_requisition(payload, raw_lines, company_id, vendor_id, expected, ship_to,
                                           current_user, db)

    # A new purchase takes the same requisition types as the other forms.
    if (text(payload.get("purchase_type")) or "STOCK").upper() not in PRE_REQUISITION_TYPES:
        raise HTTPException(status_code=400, detail="Requisition type is Stock, Project, Production or Others.")

    pr_lines, priced = [], []
    for number, raw in enumerate(raw_lines, start=1):
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail=f"Line {number} is not a product line.")
        sku = (text(raw.get("sku"), 100) or "").upper() or None
        name = text(raw.get("product_name"), 300)
        if sku:
            product = catalogue_product(sku, company_id)
            if product is None:
                raise HTTPException(status_code=400, detail=f"Line {number}: {sku} is not in this company's catalogue.")
            name = name or product.get("name")
        if not name:
            raise HTTPException(status_code=400, detail=f"Line {number} needs a product.")
        gst = _gst_rate(number, raw)
        if raw.get("unit_rate") in (None, ""):
            raise HTTPException(status_code=400, detail=f"Line {number} needs a rate.")
        uom = text(raw.get("uom"), 30) or "Nos"
        pr_lines.append({"product_name": name, "sku": sku, "uom": uom, "quantity": raw.get("quantity"),
                         "est_unit_price": raw.get("unit_rate"), "tax_percent": gst,
                         "description": text(raw.get("description"), 500)})
        priced.append({"quantity": raw.get("quantity"), "unit_rate": raw.get("unit_rate"), "gst_rate": gst,
                       "discount_type": "PERCENT", "discount_value": raw.get("discount_percent") or 0,
                       "freight": raw.get("freight") or 0, "hsn": text(raw.get("hsn"), 20), "uom": uom,
                       "warranty": text(raw.get("warranty"), 200)})

    vendor = vendor_service.get(vendor_id, db)
    vendor_service.assert_usable(vendor)

    pr = requisitions.create_direct({
        "purchase_type": payload.get("purchase_type") or "STOCK",
        "priority": payload.get("priority") or "NORMAL",
        "required_by": expected.isoformat(),
        "company_id": company_id,
        "department_id": payload.get("department_id"),
        "purchase_type_other": payload.get("purchase_type_other"),
        "delivery_location": ship_to.splitlines()[0][:300],
        "delivery_address": ship_to,
        "purpose": text(payload.get("purpose")) or f"Purchase order to {vendor.name}",
        "remarks": text(payload.get("remarks")),
        "items": pr_lines,
    }, current_user, db, commit=False)

    quotation = quotations.create({
        "requisition_id": pr.id,
        "vendor_id": vendor.id,
        "vendor_reference": text(payload.get("vendor_reference"), 100),
        "quotation_date": today().isoformat(),
        "payment_terms": text(payload.get("payment_terms_note"), 300),
        "delivery_terms": text(payload.get("delivery_terms"), 300),
        "freight_terms": text(payload.get("freight_terms"), 300),
        "warranty_terms": text(payload.get("warranty_terms"), 300),
        "attachments": payload.get("attachments") or [],
        "items": [{**line, "requisition_item_id": item.id} for item, line in zip(pr.items, priced)],
    }, current_user, db, commit=False, require_document=False)

    return _finish_direct(payload, pr, quotation, [item.id for item in pr.items], expected, ship_to, current_user, db)


def _finish_direct(payload: dict, pr: PurchaseRequisition, quotation: VendorQuotation, item_ids: list[int],
                   expected: date, ship_to: str, current_user: dict, db: Session,
                   added: tuple[PurchaseOrderItem, ...] | list[PurchaseOrderItem] = (), *,
                   into: PurchaseOrder | None = None, extra: dict | None = None,
                   before: dict | None = None) -> PurchaseOrder:
    """The PO from the quotation, with the form's addresses, terms and
    delivery date, and any products ``added`` beyond the requisition, all
    committed together."""

    terms = payload.get("terms")
    po = create({
        "quotation_id": quotation.id,
        "requisition_item_ids": item_ids,
        "payment_term_type": payload.get("payment_term_type"),
        "advance_percent": payload.get("advance_percent"),
        "credit_days": payload.get("credit_days"),
        "payment_mode": payload.get("payment_mode"),
        "bill_to": payload.get("bill_to"),
        "ship_to": ship_to,
        "terms": terms if isinstance(terms, list) and any(str(t).strip() for t in terms) else None,
        "remarks": payload.get("remarks"),
        **(extra or {}),
    }, current_user, db, commit=False, into=into)
    for key, value in _direct_contact(payload).items():
        setattr(po, key, value)
    # What the buyer typed wins over the quotation's own wording.
    for key in ("delivery_terms", "freight_terms", "warranty_terms"):
        value = text(payload.get(key), 300)
        if value:
            setattr(po, key, value)
    for line in added:
        po.items.append(line)
        po.subtotal = money(po.subtotal + line.quantity * line.unit_rate)
        po.taxable_total = money(po.taxable_total + line.taxable_amount)
        po.gst_total = money(po.gst_total + line.gst_amount)
        po.grand_total = money(po.grand_total + line.total)
    # The date the buyer agreed with the vendor, and the schedule from it.
    po.expected_delivery = expected
    _rebuild_schedule(po, db)

    named = {"po": po.po_number, "requisition": pr.pr_number, "quotation": quotation.quotation_number,
             **({"added_products": [line.product_name for line in added], "total": po.grand_total} if added else {})}
    log(db, current_user, entity_type="purchase_order", entity_id=po.id, requisition_id=pr.id,
        action="Purchase Order Raised Directly" if into is None else "Purchase Order Updated",
        previous=before,
        new=named if into is None else {**named, **_told(po)})
    db.commit()
    db.refresh(po)
    return po


#: Desk statuses a requisition can still take a PO in.
_OPEN_FOR_PO_BLOCKED = (ProcurementStatus.CANCELLED, ProcurementStatus.ON_HOLD, ProcurementStatus.COMPLETED)


def _my_requisition(pr_id, current_user: dict, db: Session, *, lock: bool = False) -> PurchaseRequisition:
    """An approved desk requisition of one of the caller's companies, still
    open for a PO. Anything else is not found, or refused with the reason."""

    try:
        pr_id = int(pr_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Choose a requisition from the list.")
    pr = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == pr_id)
    pr = (pr.with_for_update() if lock else pr).first()
    mine = {c["id"] for c in masters.company_options(current_user, db)}
    # No company, no warehouse to receive into: not offered.
    if pr is None or not pr.company_id or str(pr.company_id) not in mine:
        raise HTTPException(status_code=404, detail="Requisition not found.")
    if pr.status != PRStatus.APPROVED:
        raise HTTPException(status_code=409, detail=f"{pr.pr_number} is not approved yet.")
    if pr.procurement_status in _OPEN_FOR_PO_BLOCKED:
        raise HTTPException(status_code=409, detail=f"{pr.pr_number} is {pr.procurement_status.replace('_', ' ').lower()}.")
    requisitions.assert_purchase_approved(pr)
    return pr


def _latest_quotation(pr_id: int, vendor_id: int, db: Session) -> VendorQuotation | None:
    return (
        db.query(VendorQuotation)
        .filter(VendorQuotation.requisition_id == pr_id, VendorQuotation.vendor_id == vendor_id,
                VendorQuotation.is_latest.is_(True), VendorQuotation.status != QuotationStatus.REJECTED)
        .first()
    )


def _still_to_order(pr: PurchaseRequisition, db: Session, *, excluding_po: int | None = None) -> list[tuple]:
    """(line, quantity) for what neither a live PO nor the stores cover."""

    ordered = ordered_quantities(pr.id, db, excluding_po=excluding_po)
    issued = issued_quantities(pr.id, db)
    open_items = ((i, round(needed(i) - ordered.get(i.id, 0.0) - issued.get(i.id, 0.0), 3)) for i in pr.items)
    return [(item, quantity) for item, quantity in open_items if quantity > 0]


def requisition_options(current_user: dict, db: Session) -> list[dict]:
    """Approved desk requisitions of the caller's companies with lines not yet
    on a live PO, newest first, for the form's Requisition picker. One whose
    purchase requisition still waits for approval is not offered: it would be
    refused."""

    require(current_user, "purchase_order.manage", db)
    require(current_user, "procurement.manage", db)
    mine = [c["id"] for c in masters.company_options(current_user, db)]
    rows = (
        db.query(PurchaseRequisition)
        .filter(PurchaseRequisition.status == PRStatus.APPROVED,
                PurchaseRequisition.procurement_status.notin_(_OPEN_FOR_PO_BLOCKED),
                or_(PurchaseRequisition.purchase_number.is_(None),
                    PurchaseRequisition.purchase_status == PurchaseStatus.APPROVED),
                PurchaseRequisition.company_id.in_(mine or ["00000000-0000-0000-0000-000000000000"]))
        .order_by(PurchaseRequisition.id.desc())
        .limit(200)
        .all()
    )
    result = []
    for pr in rows:
        taken = ordered_items(pr.id, db)
        open_lines = [i for i in pr.items if i.id not in taken]
        if open_lines:
            result.append({
                "id": pr.id, "pr_number": pr.pr_number, "purchase_number": pr.purchase_number, "purpose": pr.purpose,
                "company_name": pr.company_name, "requester_name": pr.requester_name,
                "required_by": iso(pr.required_by), "open_lines": len(open_lines),
            })
    return result


def requisition_prefill(pr_id, current_user: dict, db: Session) -> dict:
    """What the form fills in from a chosen requisition: its company,
    department, type, date, delivery place and open lines, and each
    vendor's latest quotation on it."""

    require(current_user, "purchase_order.manage", db)
    require(current_user, "procurement.manage", db)
    pr = _my_requisition(pr_id, current_user, db)
    return _prefill(pr, _still_to_order(pr, db), db)


def _prefill(pr: PurchaseRequisition, open_items: list[tuple], db: Session) -> dict:
    """A requisition's details, these lines of it and the vendors' quotations,
    as the order form reads them."""

    from app.services.sales_order_service import _hsn_for_sku

    # A purchase requisition gives each line its delivery address.
    places = {(i.delivery_location, i.delivery_address) for i, _ in open_items if i.delivery_address}
    location, address = pr.delivery_location, pr.delivery_address
    fields = None
    if not address and len(places) == 1:
        location, address = next(iter(places))
        rows = [requisitions.serialize_item(i) for i, _ in open_items if i.delivery_address]
        requisitions._lay_out_warehouses(rows, db)
        fields = rows[0]["delivery_fields"]
    quotations = (
        db.query(VendorQuotation)
        .filter(VendorQuotation.requisition_id == pr.id, VendorQuotation.is_latest.is_(True),
                VendorQuotation.status.notin_((QuotationStatus.REJECTED, QuotationStatus.DRAFT)))
        .all()
    )
    return {
        "id": pr.id,
        "pr_number": pr.pr_number,
        "company_id": str(pr.company_id) if pr.company_id else None,
        "department_id": pr.department_id,
        "purchase_type": pr.purchase_type,
        "required_by": iso(pr.required_by),
        "delivery_location": location,
        "delivery_address": address,
        "delivery_fields": fields,
        "purchase_type_other": pr.purchase_type_other,
        "purpose": pr.purpose,
        "preferred_vendor_id": pr.preferred_vendor_id,
        "request": request_info(pr, db),
        "items": [
            {
                "id": i.id, "product_name": i.product_name, "sku": i.sku,
                "hsn": _hsn_for_sku(i.sku) if i.sku else None, "uom": i.uom or "Nos",
                "quantity": quantity,
                "est_unit_price": i.est_unit_price, "tax_percent": i.tax_percent,
                "specification": i.specification, "category": i.category,
            }
            for i, quantity in open_items
        ],
        "quotations": [
            {
                "id": q.id, "quotation_number": q.quotation_number, "version_label": q.version_label,
                "vendor_id": q.vendor_id, "vendor_name": q.vendor_name,
                "valid_until": iso(q.valid_until), "expired": bool(q.valid_until and q.valid_until < today()),
                "lines": {
                    str(line.requisition_item_id): {
                        "quantity": line.quantity, "unit_rate": line.unit_rate, "gst_rate": line.gst_rate,
                        "discount_amount": line.discount_amount, "total": line.total,
                    }
                    for line in q.items if line.requisition_item_id
                },
            }
            for q in quotations
        ],
    }


def _told(po: PurchaseOrder) -> dict:
    """What an edit of a draft can change, for its history."""

    return {"vendor": po.vendor_name, "total": po.grand_total, "ship_to": po.ship_to,
            "expected_delivery": iso(po.expected_delivery), "payment_terms": po.payment_terms}


#: The remark on a quotation the order form recorded itself.
FORM_QUOTE_REMARK = "Prices agreed on New Purchase Order."


def _made_by_the_form(quotation: VendorQuotation, po: PurchaseOrder, db: Session) -> bool:
    """A quotation the order form recorded for this order's own prices, as
    against one the vendor sent: the buyer may correct it with the order."""

    if quotation.remarks != FORM_QUOTE_REMARK:
        return False
    return db.query(PurchaseOrder.id).filter(
        PurchaseOrder.quotation_id == quotation.id, PurchaseOrder.id != po.id).first() is None


def _direct_against_requisition(payload: dict, raw_lines: list, company_id: str, vendor_id: int, expected: date,
                                ship_to: str, current_user: dict, db: Session,
                                into: PurchaseOrder | None = None) -> PurchaseOrder:
    """The PO for lines of a chosen desk requisition. A vendor who has
    already quoted on it is held to that quotation, as on the desk's
    comparison; otherwise the form's prices are recorded as their quote.

    A line sent without a ``requisition_item_id`` is a product added on the
    order; at least one line must still be the requisition's.

    ``into`` is a draft being edited: its lines come off first, so they count
    as open again, and everything is rebuilt by the same rules."""

    from app.services.procurement import quotations

    pr = _my_requisition(payload.get("requisition_id"), current_user, db, lock=True)
    if str(pr.company_id) != company_id:
        raise HTTPException(status_code=400, detail=f"{pr.pr_number} is for another company.")
    vendor = vendor_service.get(vendor_id, db)
    vendor_service.assert_usable(vendor)

    before, kept, previous_quotation = None, {}, None
    if into is not None:
        before = _told(into)
        previous_quotation = into.quotation_id
        # A line still held to the same quotation keeps this order's share of it.
        kept = {line.requisition_item_id: line.quantity for line in into.items if line.requisition_item_id}
        into.items = []
        db.flush()
        _release_quotation(previous_quotation, into.id, db)

    items = {i.id: i for i in pr.items}
    taken = ordered_items(pr.id, db)
    open_quantities = {item.id: quantity for item, quantity in _still_to_order(pr, db)}
    chosen, priced, added = [], [], []
    for number, raw in enumerate(raw_lines, start=1):
        if raw.get("requisition_item_id") in (None, ""):
            added.append(_added_line(number, raw, company_id))
            continue
        try:
            item = items.get(int(raw.get("requisition_item_id")))
        except (TypeError, ValueError):
            item = None
        if item is None:
            raise HTTPException(status_code=400, detail=f"Line {number} is not a line of {pr.pr_number}.")
        if item.id in taken:
            raise HTTPException(status_code=409, detail=f"{item.product_name} is already on another PO.")
        if item.id in chosen:
            raise HTTPException(status_code=400, detail=f"{item.product_name} is on the form twice.")
        chosen.append(item.id)
        priced.append((number, item, raw))
    if not chosen:
        raise HTTPException(status_code=400, detail=f"Keep at least one line of {pr.pr_number} on the order.")

    quotation = _latest_quotation(pr.id, vendor.id, db)
    # An expired quotation cannot become a PO: the form's prices are taken as
    # the vendor's revised offer, recorded as a revision of it.
    expired = quotation if quotation is not None and quotation.valid_until and quotation.valid_until < today() else None
    ours = quotation is not None and into is not None and _made_by_the_form(quotation, into, db)
    if quotation is None or expired is not None or ours:
        lines = []
        for number, item, raw in priced:
            limit = open_quantities.get(item.id, 0.0)
            try:
                quantity = float(raw.get("quantity"))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail=f"Line {number} needs a quantity.")
            if quantity > limit + 1e-9:
                raise HTTPException(
                    status_code=400,
                    detail=f"Line {number}: {pr.pr_number} has {limit:g} {item.uom or ''} still to order, not {quantity:g}.")
            if raw.get("unit_rate") in (None, ""):
                raise HTTPException(status_code=400, detail=f"Line {number} needs a rate.")
            gst = _gst_rate(number, raw)
            lines.append({"requisition_item_id": item.id, "quantity": quantity, "unit_rate": raw.get("unit_rate"),
                          "gst_rate": gst, "discount_type": "PERCENT", "discount_value": raw.get("discount_percent") or 0,
                          "hsn": text(raw.get("hsn"), 20), "uom": item.uom})
        offer = {
            "requisition_id": pr.id,
            "vendor_id": vendor.id,
            "vendor_reference": text(payload.get("vendor_reference"), 100),
            "quotation_date": today().isoformat(),
            "delivery_terms": text(payload.get("delivery_terms"), 300),
            "freight_terms": text(payload.get("freight_terms"), 300),
            "warranty_terms": text(payload.get("warranty_terms"), 300),
            "attachments": payload.get("attachments") or [],
            "remarks": FORM_QUOTE_REMARK,
            "items": lines,
        }
        if ours:
            quotations.restate(quotation, pr, offer, db)
        else:
            quotation = (
                quotations.revise(expired.id, offer, current_user, db, commit=False, require_document=False)
                if expired is not None
                else quotations.create(offer, current_user, db, commit=False, require_document=False)
            )
        kept = {}
    else:
        # Held to the quotation: files added with the order join it, and
        # none of the vendor's are taken off.
        on_record = {file.get("key") for file in quotation.attachments or []}
        added_files = [file for file in attachments(payload.get("attachments")) if file["key"] not in on_record]
        if added_files:
            quotation.attachments = [*(quotation.attachments or []), *added_files]

    extra = None
    if into is not None:
        # The order's share belongs to the quotation it was taken from: another
        # vendor's brings its own quantities, as the form shows them.
        if quotation.id != previous_quotation:
            kept = {}
        extra = {
            "quantities": {str(item_id): kept[item_id] for item_id in chosen if item_id in kept},
            # The form has no transport choice: keep what the order had.
            "transport_included": into.transport_included,
            "transport_charge": into.transport_charge,
        }
    return _finish_direct(payload, pr, quotation, chosen, expected, ship_to, current_user, db, added,
                          into=into, extra=extra, before=before)


def _editable(po_id: int, current_user: dict, db: Session, *, lock: bool = False) -> PurchaseOrder:
    """A draft the caller may rewrite on the order form: it sets prices, so
    it asks what raising one does."""

    require(current_user, "purchase_order.manage", db)
    require(current_user, "procurement.manage", db)
    po = get(po_id, db, lock=lock)
    if po.status != POStatus.DRAFT:
        raise HTTPException(status_code=409, detail="Only a draft PO can be changed.")
    return po


def update_direct(po_id: int, payload: dict, current_user: dict, db: Session) -> PurchaseOrder:
    """A draft saved again from the order form, by the rules of a new one. Its
    number, requisition, creator and history stay; nothing is saved unless
    all of it passes."""

    po = _editable(po_id, current_user, db, lock=True)
    company_id, vendor_id, expected, ship_to, raw_lines = _checked_form(payload, current_user, db)
    return _direct_against_requisition({**payload, "requisition_id": po.requisition_id}, raw_lines, company_id,
                                       vendor_id, expected, ship_to, current_user, db, into=po)


def edit_form(po_id: int, current_user: dict, db: Session) -> dict:
    """A draft and its requisition, to fill the order form for editing it."""

    po = _editable(po_id, current_user, db)
    pr = _my_requisition(po.requisition_id, current_user, db)
    prefill = _prefill(pr, _still_to_order(pr, db, excluding_po=po.id), db)

    own = next((q for q in prefill["quotations"] if q["id"] == po.quotation_id), None)
    if own is not None:
        quotation = db.query(VendorQuotation).filter(VendorQuotation.id == po.quotation_id).first()
        if _made_by_the_form(quotation, po, db):
            # The buyer's own prices: not held to them.
            prefill["quotations"] = [q for q in prefill["quotations"] if q is not own]
        else:
            # This order's share of the quotation, which may be part of it.
            for line in po.items:
                if str(line.requisition_item_id) in own["lines"]:
                    own["lines"][str(line.requisition_item_id)] = {
                        "quantity": line.quantity, "unit_rate": line.unit_rate, "gst_rate": line.gst_rate,
                        "discount_amount": line.discount_amount, "total": line.total,
                    }

    return {"prefill": prefill, "order": serialize(po, db, current_user=current_user)}


#: Approved onward and not cancelled: money the business has committed.
COMMITTED = PAYABLE
TO_RECEIVE = (POStatus.APPROVED, POStatus.SENT, POStatus.ACKNOWLEDGED, POStatus.PARTIALLY_RECEIVED)
RECEIVED = (POStatus.FULLY_RECEIVED, POStatus.CLOSED)


def summary(db: Session) -> dict:
    """The KPI row over Purchase Orders, across every PO (not the page or
    tab on screen): what is committed, waiting, still to come in, paid."""

    from sqlalchemy import func

    def total(statuses) -> tuple[int, float]:
        count, value = (
            db.query(func.count(PurchaseOrder.id), func.coalesce(func.sum(PurchaseOrder.grand_total), 0))
            .filter(PurchaseOrder.status.in_(statuses))
            .one()
        )
        return int(count), float(value)

    committed = total(COMMITTED)
    drafts = total((POStatus.DRAFT,))
    # Every order that is not cancelled.
    open_statuses = tuple(s for name in ("draft", "pending", "confirmed", "completed") for s in STAGES[name])
    every = total(open_statuses)
    month = today().replace(day=1)
    before = (month - timedelta(days=1)).replace(day=1)

    def raised(*conditions) -> int:
        return int(db.query(func.count(PurchaseOrder.id)).filter(PurchaseOrder.status.in_(open_statuses), *conditions).scalar())
    pending = total((POStatus.PENDING_APPROVAL,))
    to_receive = total(TO_RECEIVE)
    received = total(RECEIVED)
    paid = float(
        db.query(func.coalesce(func.sum(PurchaseOrderPayment.amount), 0))
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderPayment.purchase_order_id)
        .filter(PurchaseOrder.status.in_(COMMITTED), PurchaseOrderPayment.status == "PAID")
        .scalar()
    )
    overdue = (
        db.query(func.count(PurchaseOrderPayment.id), func.coalesce(func.sum(PurchaseOrderPayment.amount), 0))
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderPayment.purchase_order_id)
        .filter(PurchaseOrder.status.in_(COMMITTED), PurchaseOrderPayment.status != "PAID",
                PurchaseOrderPayment.due_date < today())
        .one()
    )
    return {
        "committed": {"count": committed[0], "value": committed[1]},
        "drafts": {"count": drafts[0], "value": drafts[1]},
        "total": {"count": every[0], "value": every[1], "this_month": raised(PurchaseOrder.po_date >= month),
                  "last_month": raised(PurchaseOrder.po_date >= before, PurchaseOrder.po_date < month)},
        "pending_approval": {"count": pending[0], "value": pending[1]},
        "to_receive": {"count": to_receive[0], "value": to_receive[1]},
        "received": {"count": received[0], "value": received[1]},
        "paid": {"value": paid, "outstanding": max(0.0, committed[1] - paid)},
        "overdue_payments": {"count": int(overdue[0]), "value": float(overdue[1])},
    }


# ----------------------------------------------------------------------
# The PDF
# ----------------------------------------------------------------------
def filename(po: PurchaseOrder) -> str:
    return f"Purchase_Order_{po.po_number}.pdf"


def render_pdf(po: PurchaseOrder, db: Session) -> bytes:
    """The PO in the company's Tally format: Invoice To, Consignee and
    Supplier down the left, voucher details on the right, the items with
    their input GST and round-off, the amount in words and the signatory.
    The same file wherever a PO is downloaded or attached.

    Only an approved PO has one: before approval (or once cancelled) it is
    not an order, so nobody, Accounts included, can download it."""
    if po.status not in PAYABLE:
        raise HTTPException(status_code=409,
                            detail="The PO's PDF can be downloaded once the PO is approved.")

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle

    from app.models.company import Company
    from app.models.procurement import Vendor
    from app.services.quotation_pdf_service import _words
    from app.services.sales_order_pdf_service import _p, _style

    from reportlab.lib.enums import TA_CENTER

    BLACK = "#000000"
    line_w = 0.6

    def centred(style):
        style.alignment = TA_CENTER
        return style

    def amount(value) -> str:
        """1,22,577.00 - Indian grouping, two decimals, no symbol."""
        value = round(float(value or 0), 2)
        whole, frac = f"{abs(value):.2f}".split(".")
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        text = ",".join(groups + [tail]) if groups else tail
        return f"{'-' if value < 0 else ''}{text}.{frac}"

    def qty(value) -> str:
        return f"{float(value or 0):g}"

    small = _style("t_small", 7.5, BLACK)
    label = _style("t_label", 7.5, "#333333")
    norm = _style("t_norm", 8.5, BLACK)
    bold = _style("t_bold", 8.5, BLACK, bold=True)
    big_bold = _style("t_bbold", 9.5, BLACK, bold=True)
    right = _style("t_right", 8.5, BLACK, align="right")
    right_bold = _style("t_rbold", 9, BLACK, bold=True, align="right")
    center = centred(_style("t_center", 8, BLACK))
    italic = _style("t_italic", 8, BLACK)
    italic.fontName = "Helvetica-Oblique"
    italic.leftIndent = 10
    tax_label = _style("t_tax", 8.5, BLACK, bold=True, align="right")
    tax_label.fontName = "Helvetica-BoldOblique"

    # Who buys: the PO's company (its requisition's), else the profile.
    pr = db.query(PurchaseRequisition).filter(PurchaseRequisition.id == po.requisition_id).first()
    buyer = db.query(Company).filter(Company.id == pr.company_id).first() if pr and pr.company_id else None
    profile = _company(db)
    buyer_name = (buyer.company_name if buyer else None) or profile.get("name") or ""
    buyer_gstin = (buyer.gst_number if buyer else None) or profile.get("gstin")
    buyer_state = (buyer.state if buyer else None) or ""
    buyer_email = (buyer.email if buyer else None) or profile.get("email")
    vendor = db.query(Vendor).filter(Vendor.id == po.vendor_id).first()
    vendor_gstin = po.vendor_gstin or (vendor.gstin if vendor else None)
    vendor_state = (vendor.state if vendor else None) or ""

    def state_line(state: str, gstin: str | None) -> str:
        code = gstin[:2] if gstin and gstin[:2].isdigit() else None
        return f"{state}{', Code : ' + code if code else ''}" if state or code else ""

    def same_state() -> bool:
        if buyer_gstin and vendor_gstin:
            return buyer_gstin[:2] == vendor_gstin[:2]
        return bool(buyer_state) and buyer_state.strip().lower() == vendor_state.strip().lower()

    def keyed(rows):
        """GSTIN/UIN : value rows, as Tally sets them."""
        table = Table([[_p(k, small), _p(":", small), _p(v, small)] for k, v in rows if v],
                      colWidths=[22 * mm, 3 * mm, 60 * mm])
        table.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                   ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
        return table

    bill_lines = [ln for ln in (po.bill_to or "").split("\n") if ln.strip() and not ln.strip().upper().startswith("GSTIN")]
    invoice_to = [
        _p("Invoice To", label),
        _p(buyer_name.upper(), bold),
        _p("\n".join(bill_lines[1:] if bill_lines and bill_lines[0].strip().lower() == buyer_name.strip().lower() else bill_lines), small),
        keyed([("GSTIN/UIN", buyer_gstin), ("State Name", state_line(buyer_state, buyer_gstin)), ("E-Mail", buyer_email)]),
    ]
    ship_lines = [ln for ln in (po.ship_to or "").split("\n") if ln.strip()]
    consignee = [
        _p("Consignee (Ship to)", label),
        _p(buyer_name.upper(), bold),
        _p("\n".join(ship_lines), small),
        keyed([("GSTIN/UIN", buyer_gstin), ("State Name", state_line(buyer_state, buyer_gstin))]),
    ]
    supplier = [
        _p("Supplier (Bill from)", label),
        _p((po.vendor_name or "").upper(), bold),
        _p(po.vendor_address or "", small),
        keyed([("GSTIN/UIN", vendor_gstin), ("PAN/IT No", vendor.pan if vendor else None),
               ("State Name", state_line(vendor_state, vendor_gstin))]),
    ]

    quote = db.query(VendorQuotation).filter(VendorQuotation.id == po.quotation_id).first() if po.quotation_id else None
    reference = po.vendor_reference or (quote.quotation_number if quote else None)
    if reference and quote and quote.quotation_date:
        reference += f" dt. {quote.quotation_date.strftime('%d-%b-%y')}"
    other_refs = ", ".join(x for x in (pr.pr_number if pr else None, pr.sales_order_number if pr else None) if x)
    destination = ship_lines[0] if ship_lines else ""
    delivery = [
        x for x in (
            po.delivery_terms,
            f"Expected delivery: {po.expected_delivery.strftime('%d-%b-%y')}" if po.expected_delivery else None,
            f"Freight: {po.freight_terms}" if po.freight_terms else None,
            f"Warranty: {po.warranty_terms}" if po.warranty_terms else None,
        ) if x
    ]

    def cell(title, value):
        return [_p(title, label), _p(value or "", bold)]

    dated = (po.po_date or po.created_at)
    width = A4[0] - 24 * mm
    left_w, right_w = width * 0.5, width * 0.5
    voucher = Table([
        [cell("Voucher No.", po.po_number), cell("Dated", dated.strftime("%-d-%b-%y") if dated else "")],
        [cell("", ""), cell("Mode/Terms of Payment", po.payment_terms)],
        [cell("Reference No. & Date.", reference or "N/A"), cell("Other References", other_refs)],
        [cell("Dispatched through", ""), cell("Destination", destination)],
        [[_p("Terms of Delivery", label)] + [_p(x, small) for x in delivery], ""],
    ], colWidths=[right_w / 2, right_w / 2])
    voucher.setStyle(TableStyle([
        ("SPAN", (0, 4), (1, 4)), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("INNERGRID", (0, 0), (-1, -1), line_w, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    parties = Table([[invoice_to], [consignee], [supplier]], colWidths=[left_w])
    parties.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -2), line_w, colors.black), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    top = Table([[parties, voucher]], colWidths=[left_w, right_w])
    top.setStyle(TableStyle([
        ("LINEAFTER", (0, 0), (0, 0), line_w, colors.black), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    # --- Items, then input GST, other charges and round off --------------
    col = [9 * mm, 70 * mm, 17 * mm, 19 * mm, 19 * mm, 11 * mm, 12 * mm]
    col.append(width - sum(col))
    head = [_p(h, center) for h in ("Sl\nNo.", "Description of\nGoods / Services", "HSN/SAC", "Quantity", "Rate", "per", "Disc. %", "Amount")]
    rows = [head]
    total_qty = 0.0
    uoms = set()
    for number, item in enumerate(po.items, start=1):
        gross = float(item.quantity or 0) * float(item.unit_rate or 0)
        disc = (float(item.discount_amount or 0) / gross * 100) if gross and item.discount_amount else 0
        extra = [x for x in (item.description, item.sku and f"SKU: {item.sku}") if x]
        total_qty += float(item.quantity or 0)
        uoms.add((item.uom or "").strip())
        rows.append([
            _p(str(number), _style("sl", 8.5, BLACK, align="right")),
            [_p(item.product_name or "-", bold)] + [_p(x, italic) for x in extra],
            _p(item.hsn or "", norm),
            _p(f"{qty(item.quantity)} {item.uom or ''}".strip(), _style("q", 8.5, BLACK, bold=True, align="right")),
            _p(amount(item.unit_rate), right),
            _p(item.uom or "", norm),
            _p(f"{disc:g}" if disc else "", right),
            _p(amount(item.taxable_amount), right_bold),
        ])

    gst = float(po.gst_total or 0)
    tax_rows = []
    if gst:
        if same_state():
            half = round(gst / 2, 2)
            tax_rows += [("INPUT CGST", half), ("INPUT SGST", round(gst - half, 2))]
        else:
            tax_rows.append(("INPUT IGST", gst))
    if po.charges_total:
        tax_rows.append(("Freight & Other Charges", float(po.charges_total)))
    exact = float(po.grand_total or 0)
    rounded = float(round(exact))
    if round(rounded - exact, 2):
        tax_rows.append(("Round Off", round(rounded - exact, 2)))
    for name, value in tax_rows:
        rows.append(["", _p(name, tax_label), "", "", "", "", "", _p(amount(value), right)])
    # Blank space down to the total, as the printed voucher leaves.
    filler_at = len(rows)
    rows.append(["", "", "", "", "", "", "", ""])
    unit = next(iter(uoms)) if len(uoms) == 1 else ""
    rows.append(["", _p("Total", right), "", _p(f"{qty(total_qty)} {unit}".strip(), _style("tq", 9, BLACK, bold=True, align="right")),
                 "", "", "", _p(f"Rs. {amount(rounded)}", _style("tt", 9.5, BLACK, bold=True, align="right"))])
    filler = max(20 * mm, 120 * mm - 9 * mm * (len(rows) - 2))
    items = Table(rows, colWidths=col, rowHeights=[None] * filler_at + [filler, None], repeatRows=1)
    items.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, 0), line_w, colors.black),
        ("LINEABOVE", (0, -1), (-1, -1), line_w, colors.black),
        *[("LINEAFTER", (i, 0), (i, -1), line_w, colors.black) for i in range(len(col) - 1)],
        ("VALIGN", (0, 0), (-1, 0), "MIDDLE"), ("VALIGN", (0, 1), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 1), (-1, -1), 3),
    ]))

    words = _words(rounded).replace("Rupees", "INR", 1)
    in_words = Table([[_p("Amount Chargeable (in words)", label), _p("E. & O.E", _style("eoe", 8, BLACK, align="right"))],
                      [_p(words, bold), ""]], colWidths=[width * 0.75, width * 0.25])
    in_words.setStyle(TableStyle([("SPAN", (0, 1), (1, 1)), ("LEFTPADDING", (0, 0), (-1, -1), 3),
                                  ("TOPPADDING", (0, 0), (-1, -1), 1)]))

    terms_rows = [[_p("Terms & Conditions", label)]] + [[_p(f"{n}. {t}", small)] for n, t in enumerate(po.terms or [], start=1)]
    terms = Table(terms_rows, colWidths=[width * 0.55 - 6])
    terms.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 1),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    sign = Table([[_p(f"for {buyer_name.upper()}", _style("for", 8.5, BLACK, bold=True, align="right"))],
                  [Spacer(1, 16 * mm)],
                  [_p("Authorised Signatory", _style("auth", 8.5, BLACK, align="right"))]],
                 colWidths=[width * 0.45])
    sign.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), line_w, colors.black), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
    foot = Table([[terms, sign]], colWidths=[width * 0.55, width * 0.45])
    foot.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "BOTTOM"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))

    # One outer box around the whole voucher.
    voucher_box = Table([[top], [items], [in_words], [foot]], colWidths=[width])
    voucher_box.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), line_w, colors.black),
        ("LINEBELOW", (0, 0), (-1, 1), line_w, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm,
                            bottomMargin=12 * mm, title=f"Purchase Order {po.po_number}")
    story: list = [_p("Purchase Order", centred(_style("doc_title", 13, BLACK, bold=True))), Spacer(1, 3 * mm), voucher_box,
                   Spacer(1, 2 * mm), _p("This is a Computer Generated Document", centred(_style("cgd", 8, BLACK)))]
    doc.build(story)
    return buffer.getvalue()


def list_waiting(current_user: dict, db: Session) -> list[dict]:
    """POs waiting on this person's decision now (all pending steps for a
    super admin, who stands in for anyone) - never their own POs."""

    from sqlalchemy import String, cast

    from app.services.procurement.common import as_uuid

    me = str(current_user.get("user_id") or "")
    steps = db.query(PurchaseOrderApproval.purchase_order_id).join(
        PurchaseOrder,
        (PurchaseOrder.id == PurchaseOrderApproval.purchase_order_id)
        & (PurchaseOrder.approval_round == PurchaseOrderApproval.round),
    ).filter(
        PurchaseOrder.status == POStatus.PENDING_APPROVAL,
        PurchaseOrderApproval.decision == "PENDING",
        or_(PurchaseOrder.created_by.is_(None), PurchaseOrder.created_by != as_uuid(me)),
    )
    if not is_super_admin(current_user):
        steps = steps.filter(cast(PurchaseOrderApproval.approver_ids, String).like(f'%"{me}"%'))

    ids = [row[0] for row in steps.distinct().all()]
    return serialize_many(
        db.query(PurchaseOrder).filter(PurchaseOrder.id.in_(ids or [-1])).order_by(PurchaseOrder.submitted_at).all(),
        db, current_user,
    )


def payment_detail(po_id: int, payment_id: int, current_user: dict, db: Session) -> dict:
    """One instalment for its detail page: the payment, its PO in brief, the
    PO's whole schedule, and this instalment's own history."""

    from app.services.procurement.payment_calendar import STAGES, assert_can_see

    assert_can_see(current_user, db)
    po = get(po_id, db)
    row = _payment(po, payment_id, db)
    schedule = payments(po, db)
    mine = next(p for p in schedule if p["id"] == row.id)
    history = [
        entry for entry in activity_rows(db, entity_type="purchase_order", entity_id=po.id)
        if any((value or {}).get("instalment") == row.label
               for value in (entry["new_value"], entry["previous_value"]) if isinstance(value, dict))
    ]
    pr = db.query(PurchaseRequisition.pr_number).filter(PurchaseRequisition.id == po.requisition_id).first()
    return {
        **mine,
        "stage": STAGES.get(row.status, row.status),
        "overdue": row.status != "PAID" and row.due_date is not None and row.due_date < today(),
        "purchase_order": {
            "id": po.id, "po_number": po.po_number, "status": po.status, "vendor_name": po.vendor_name,
            "vendor_gstin": po.vendor_gstin, "vendor_address": po.vendor_address,
            "grand_total": po.grand_total, "payment_terms": po.payment_terms,
            "pr_number": pr[0] if pr else None, "created_by_name": po.created_by_name,
            "paid": sum(p["amount"] for p in schedule if p["status"] == "PAID"),
        },
        "schedule": schedule,
        "history": history,
        "can_submit": has_permission(current_user, DETAILS_PERMISSION, db),
        "can_approve": has_permission(current_user, ACCOUNTS_PERMISSION, db),
    }
