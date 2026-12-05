"""Stock Out: goods that left a warehouse other than to an order.

Two views, read from the stock documents that move the goods:

  returned    Vendor returns: rejected, damaged or accepted goods sent
              back to the supplier against their GRN.
  written_off Stock adjustments out: damage, loss, theft, expiry and the
              like, each with its reason code.
  to_departments  Issues to a department: requisitioned goods given
              from stock instead of being bought.

Each row is one document line. "out" lists what has been posted (the goods
have gone); "pending" lists what is waiting for approval. The figures across
the top cover every row the caller may see, not just the page.

Read-only. The documents are drafted and approved on the Stock page, under
their own permissions; this is the record of what left.
"""

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.stock import ADJUSTMENT_OUT, DEPARTMENT_ISSUE_DOC, POSTED, SUBMITTED, VENDOR_RETURN_DOC
from app.models.goods_receipt import GoodsReceipt
from app.models.stock import StockDocument, StockDocumentLine
from app.services.stock.queries import lookups, scope

KINDS = {"returned": VENDOR_RETURN_DOC, "written_off": ADJUSTMENT_OUT, "to_departments": DEPARTMENT_ISSUE_DOC}
STAGES = {"out": POSTED, "pending": SUBMITTED}


def _value(quantity, unit_cost) -> Decimal | None:
    return None if unit_cost is None else Decimal(quantity) * Decimal(unit_cost)


def report(kind: str, current_user: dict, db: Session, *, stage: str = "out", search: str | None = None,
           page: int = 1, size: int = 20) -> dict:
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of: {', '.join(KINDS)}.")
    if stage not in STAGES:
        raise HTTPException(status_code=400, detail=f"stage must be one of: {', '.join(STAGES)}.")

    conditions = scope(StockDocument, current_user, db, None, None)
    if conditions is None:
        return {"rows": [], "total": 0, "summary": EMPTY_SUMMARY}

    filters = (*conditions, StockDocument.doc_type == KINDS[kind])
    base = (
        db.query(StockDocumentLine, StockDocument)
        .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
        .filter(*filters)
    )

    query = base.filter(StockDocument.status == STAGES[stage])
    if search and search.strip():
        term = f"%{search.strip()}%"
        query = query.filter(or_(StockDocument.doc_number.ilike(term), StockDocumentLine.sku.ilike(term),
                                 StockDocumentLine.product_name.ilike(term), StockDocument.reason.ilike(term)))
    total = query.count()
    page_rows = (
        query.order_by(func.coalesce(StockDocument.posted_at, StockDocument.submitted_at).desc(), StockDocument.id.desc(),
                       StockDocumentLine.line_no)
        .offset((max(page, 1) - 1) * size)
        .limit(size)
        .all()
    )

    grn_ids = {doc.grn_id for _, doc in page_rows if doc.grn_id}
    grns = {
        g.id: g
        for g in (db.query(GoodsReceipt).filter(GoodsReceipt.id.in_(grn_ids)).all() if grn_ids else [])
    }
    pr_ids = {doc.requisition_id for _, doc in page_rows if doc.requisition_id}
    prs = {}
    if pr_ids:
        from app.models.procurement import PurchaseRequisition

        prs = {p.id: p for p in db.query(PurchaseRequisition).filter(PurchaseRequisition.id.in_(pr_ids)).all()}
    _companies, warehouses, _bins = lookups(db)

    rows = []
    for line, doc in page_rows:
        grn = grns.get(doc.grn_id)
        pr = prs.get(doc.requisition_id)
        value = _value(line.quantity, line.unit_cost)
        rows.append({
            "document_id": doc.id,
            "doc_number": doc.doc_number,
            "status": doc.status,
            "line_id": line.id,
            "sku": line.sku,
            "product_name": line.product_name,
            "quantity": float(line.quantity),
            "unit_cost": float(line.unit_cost) if line.unit_cost is not None else None,
            "value": float(value) if value is not None else None,
            "serials": line.serials or [],
            "stock_status": line.stock_status,
            "warehouse_name": warehouses.get(str(doc.warehouse_id), (None, None))[0],
            "movement_date": doc.movement_date.isoformat() if doc.movement_date else None,
            "reason_code": doc.reason_code,
            "reason": doc.reason,
            "grn_id": doc.grn_id,
            "grn_number": grn.grn_number if grn else None,
            "supplier_name": grn.supplier_name if grn else None,
            "requisition_id": doc.requisition_id,
            "pr_number": pr.pr_number if pr else None,
            "requester_name": pr.requester_name if pr else None,
            "department_name": pr.department_name if pr else None,
            "created_by_name": doc.created_by_name,
            "approved_by_name": doc.approved_by_name,
            "posted_at": doc.posted_at.isoformat() if doc.posted_at else None,
            "submitted_at": doc.submitted_at.isoformat() if doc.submitted_at else None,
        })
    return {"rows": rows, "total": total, "summary": _summary(kind, filters, db)}


EMPTY_SUMMARY = {"units": 0.0, "value": 0.0, "documents": 0, "lines": 0, "unpriced_lines": 0,
                 "pending_documents": 0, "pending_lines": 0, "pending_units": 0.0, "top_reason": None}


def _summary(kind: str, filters: tuple, db: Session) -> dict:
    """The figures across the top, totalled in the database over every line
    in scope (before search), so they do not grow with the history."""

    def totals(status: str):
        return (
            db.query(
                func.coalesce(func.sum(StockDocumentLine.quantity), 0),
                func.coalesce(func.sum(StockDocumentLine.quantity * StockDocumentLine.unit_cost), 0),
                func.count(func.distinct(StockDocument.id)),
                func.count(StockDocumentLine.id),
                func.count(StockDocumentLine.id).filter(StockDocumentLine.unit_cost.is_(None)),
            )
            .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
            .filter(*filters, StockDocument.status == status)
            .one()
        )

    units, value, documents, lines, unpriced = totals(POSTED)
    pending_units, _, pending_documents, pending_lines, _ = totals(SUBMITTED)

    # Returns are grouped by what went back (rejected, damaged, good stock);
    # write-offs by their reason code.
    group = (func.coalesce(StockDocumentLine.stock_status, "UNRESTRICTED") if kind == "returned"
             else func.coalesce(StockDocumentLine.product_name, StockDocumentLine.sku) if kind == "to_departments"
             else func.coalesce(StockDocument.reason_code, "OTHER"))
    top = (
        db.query(group, func.sum(StockDocumentLine.quantity).label("qty"))
        .join(StockDocument, StockDocument.id == StockDocumentLine.document_id)
        .filter(*filters, StockDocument.status == POSTED)
        .group_by(group)
        .order_by(func.sum(StockDocumentLine.quantity).desc())
        .first()
    )

    return {
        "units": float(units),
        "value": round(float(value), 2),
        "documents": documents,
        "lines": lines,
        "unpriced_lines": unpriced,
        "pending_documents": pending_documents,
        "pending_lines": pending_lines,
        "pending_units": float(pending_units),
        "top_reason": {"code": str(top[0]) if kind == "to_departments" else str(top[0]).upper(),
                       "units": float(top[1])} if top else None,
    }
