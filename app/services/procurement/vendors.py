"""The vendor master, kept by the procurement team.

Vendors never sign in, register or receive anything from the system: the
team records who they deal with, verifies the documents, and approves a
vendor before quotations are recorded against it or orders placed with it.
"""

import re
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.field_checks import check_email, check_gstin, check_mobile, check_pan, check_pin
from app.core.procurement import VENDOR_TYPES, VendorStatus
from app.core.timezone import iso
from app.models.procurement import PurchaseOrder, Vendor, VendorQuotation
from app.services.procurement.common import (
    activity_rows,
    actor,
    attachments,
    log,
    money,
    next_reference,
    text,
)

IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
MICR = re.compile(r"^\d{9}$")
#: What a vendor's bank account can be: current, cash credit or overdraft.
ACCOUNT_TYPES = ("Current", "CC", "OD")


def get(vendor_id: int, db: Session) -> Vendor:
    vendor = db.query(Vendor).filter(Vendor.id == vendor_id).first()
    if vendor is None:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    return vendor


def _documents(value) -> dict:
    docs = value if isinstance(value, dict) else {}
    kept = {}
    for slot in ("gst", "pan", "bank", "msme"):
        files = attachments(docs.get(slot) if isinstance(docs.get(slot), list) else [docs.get(slot)] if docs.get(slot) else [])
        if files:
            kept[slot] = files[0]
    others = attachments(docs.get("other"))
    if others:
        kept["other"] = others
    return kept


def _list_of(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip() for v in value or [] if str(v).strip()]


def _apply(vendor: Vendor, payload: dict) -> None:
    name = text(payload.get("name"), 200)
    if not name:
        raise HTTPException(status_code=400, detail="A vendor needs a name.")

    vendor_type = text(payload.get("vendor_type"), 50)
    if vendor_type and vendor_type not in VENDOR_TYPES:
        raise HTTPException(status_code=400, detail=f"Vendor type is one of: {', '.join(VENDOR_TYPES)}.")

    ifsc = (text(payload.get("ifsc"), 15) or "").upper() or None
    if ifsc and not IFSC.match(ifsc):
        raise HTTPException(status_code=400, detail=f"{ifsc} is not an IFSC - four letters, 0, then six characters.")

    micr = (text(payload.get("micr"), 20) or "").replace(" ", "") or None
    if micr and not MICR.match(micr):
        raise HTTPException(status_code=400, detail=f"{micr} is not a MICR code - it is nine digits.")

    account_type = text(payload.get("account_type"), 10)
    if account_type and account_type not in ACCOUNT_TYPES:
        raise HTTPException(status_code=400, detail=f"Account type is one of: {', '.join(ACCOUNT_TYPES)}.")

    def whole(value, field):
        if value in (None, ""):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{field} must be a whole number of days.")
        if number < 0:
            raise HTTPException(status_code=400, detail=f"{field} cannot be negative.")
        return number

    vendor.name = name
    vendor.vendor_type = vendor_type
    vendor.contact_person = text(payload.get("contact_person"), 150)
    vendor.designation = text(payload.get("designation"), 100)
    vendor.mobile = check_mobile(payload.get("mobile")) or None
    vendor.email = check_email(payload.get("email")) or None
    vendor.address = text(payload.get("address"), 500)
    vendor.city = text(payload.get("city"), 100)
    vendor.state = text(payload.get("state"), 100)
    vendor.pin_code = check_pin(payload.get("pin_code")) or None
    vendor.gstin = check_gstin(payload.get("gstin")) or None
    vendor.pan = check_pan(payload.get("pan")) or None
    vendor.bank_name = text(payload.get("bank_name"), 150)
    vendor.account_holder = text(payload.get("account_holder"), 150)
    vendor.account_number = text(payload.get("account_number"), 40)
    vendor.ifsc = ifsc
    vendor.branch = text(payload.get("branch"), 150)
    vendor.bank_address = text(payload.get("bank_address"), 500)
    vendor.account_type = account_type
    vendor.micr = micr
    vendor.bank_pin = check_pin(payload.get("bank_pin"), field="Bank PIN code") or None
    vendor.website = text(payload.get("website"), 255)
    vendor.coi_number = text(payload.get("coi_number"), 60)
    vendor.registration_no = text(payload.get("registration_no"), 60)
    vendor.product_categories = _list_of(payload.get("product_categories"))
    vendor.brands = _list_of(payload.get("brands"))
    if payload.get("payment_term_type"):
        # Chosen as on a PO: checked the same way, with the same wording.
        from app.services.procurement.purchase_orders import _payment_terms

        terms = _payment_terms(payload)
        vendor.payment_term_type = terms["payment_term_type"]
        vendor.advance_percent = terms["advance_percent"]
        vendor.credit_days = terms["credit_days"]
        vendor.payment_mode = terms["payment_mode"]
        vendor.payment_terms = terms["payment_terms"]
    else:
        vendor.payment_term_type = vendor.advance_percent = vendor.payment_mode = None
        vendor.payment_terms = text(payload.get("payment_terms"), 300)
        vendor.credit_days = whole(payload.get("credit_days"), "Credit days")
    vendor.freight_terms = text(payload.get("freight_terms"), 300)
    vendor.lead_time_days = whole(payload.get("lead_time_days"), "Delivery lead time")
    vendor.warranty_terms = text(payload.get("warranty_terms"), 300)
    vendor.documents = _documents(payload.get("documents"))
    vendor.remarks = text(payload.get("remarks"))


def create(payload: dict, current_user: dict, db: Session) -> Vendor:
    vendor = Vendor(vendor_code=next_reference(db, Vendor, "vendor_code", "VEN", yearly=False))
    _apply(vendor, payload)

    duplicate = None
    if vendor.gstin:
        duplicate = db.query(Vendor).filter(Vendor.gstin == vendor.gstin).first()
    if duplicate:
        raise HTTPException(status_code=409, detail=f"{duplicate.name} ({duplicate.vendor_code}) already has that GSTIN.")

    vendor.status = (
        VendorStatus.PENDING_VERIFICATION
        if str(payload.get("status") or "").upper() == VendorStatus.PENDING_VERIFICATION
        else VendorStatus.DRAFT
    )
    vendor.created_by, _ = actor(current_user, db)
    db.add(vendor)
    db.flush()

    log(db, current_user, entity_type="vendor", entity_id=vendor.id, action="Vendor Created",
        new={"vendor_code": vendor.vendor_code, "name": vendor.name, "status": vendor.status})
    db.commit()
    db.refresh(vendor)
    return vendor


def update(vendor_id: int, payload: dict, current_user: dict, db: Session) -> Vendor:
    vendor = get(vendor_id, db)
    before = {"name": vendor.name, "gstin": vendor.gstin, "account_number": vendor.account_number, "ifsc": vendor.ifsc}

    _apply(vendor, payload)

    if vendor.gstin:
        duplicate = db.query(Vendor).filter(Vendor.gstin == vendor.gstin, Vendor.id != vendor.id).first()
        if duplicate:
            raise HTTPException(status_code=409, detail=f"{duplicate.name} ({duplicate.vendor_code}) already has that GSTIN.")

    after = {"name": vendor.name, "gstin": vendor.gstin, "account_number": vendor.account_number, "ifsc": vendor.ifsc}
    _recheck_if_changed(vendor, before, after)

    log(db, current_user, entity_type="vendor", entity_id=vendor.id, action="Vendor Updated",
        previous=before, new=after)
    db.commit()
    db.refresh(vendor)
    return vendor


def _recheck_if_changed(vendor: Vendor, before: dict, after: dict) -> None:
    """A changed GSTIN, account number or IFSC has to be checked again: the
    account number and IFSC together are where the money goes."""

    if vendor.documents_verified and any(before.get(key) != after.get(key) for key in ("gstin", "account_number", "ifsc")):
        vendor.documents_verified = False
        vendor.verified_by = None
        vendor.verified_at = None


#: What the Purchase Order's Banking Details edits, with each field's length.
BANK_FIELDS = {"account_holder": 150, "bank_name": 150, "branch": 150, "account_number": 40}


def update_bank(vendor_id: int, payload: dict, current_user: dict, db: Session) -> Vendor:
    """The bank details alone, as they are corrected from a purchase order.
    Nothing else about the vendor is touched."""

    vendor = get(vendor_id, db)
    before = {"account_number": vendor.account_number, "ifsc": vendor.ifsc}

    ifsc = (text(payload.get("ifsc"), 15) or "").upper() or None
    if ifsc and not IFSC.match(ifsc):
        raise HTTPException(status_code=400, detail=f"{ifsc} is not an IFSC - four letters, 0, then six characters.")
    bank_pin = check_pin(payload.get("bank_pin"), field="Bank PIN code") or None

    for field, limit in BANK_FIELDS.items():
        setattr(vendor, field, text(payload.get(field), limit))
    vendor.ifsc, vendor.bank_pin = ifsc, bank_pin

    after = {"account_number": vendor.account_number, "ifsc": vendor.ifsc}
    _recheck_if_changed(vendor, before, after)
    log(db, current_user, entity_type="vendor", entity_id=vendor.id, action="Vendor Bank Details Updated",
        previous=before, new=after)
    db.commit()
    db.refresh(vendor)
    return vendor


#: action -> (status it sets, who may - "manage" or "approve")
ACTIONS = {
    "SUBMIT": (VendorStatus.PENDING_VERIFICATION, "manage"),
    "VERIFY": (None, "approve"),
    "APPROVE": (VendorStatus.APPROVED, "approve"),
    "ACTIVATE": (VendorStatus.ACTIVE, "approve"),
    "HOLD": (VendorStatus.ON_HOLD, "approve"),
    "BLOCK": (VendorStatus.BLOCKED, "approve"),
    "DEACTIVATE": (VendorStatus.INACTIVE, "approve"),
}


def act(vendor_id: int, action: str, remarks: str | None, current_user: dict, db: Session) -> Vendor:
    from app.services.procurement.common import require

    action = (action or "").upper()
    if action not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown vendor action {action}.")

    status, needs = ACTIONS[action]
    require(current_user, f"vendor.{needs}", db)

    vendor = get(vendor_id, db)
    previous = {"status": vendor.status, "documents_verified": vendor.documents_verified}
    remarks = text(remarks, 2000)
    who, _ = actor(current_user, db)

    if action == "VERIFY":
        docs = vendor.documents or {}
        missing = [label for slot, label in (("gst", "GST certificate"), ("pan", "PAN"), ("bank", "bank proof")) if not docs.get(slot)]
        if missing:
            raise HTTPException(status_code=400, detail=f"Upload the {', '.join(missing)} before verifying.")
        vendor.documents_verified = True
        vendor.verified_by = who
        vendor.verified_at = datetime.utcnow()
        if vendor.status in (VendorStatus.DRAFT, VendorStatus.PENDING_VERIFICATION):
            vendor.status = VendorStatus.PENDING_VERIFICATION
    elif action in ("APPROVE", "ACTIVATE"):
        if not vendor.documents_verified:
            raise HTTPException(status_code=409, detail="Verify the vendor's documents before approving it.")
        if action == "APPROVE" and vendor.status not in (VendorStatus.DRAFT, VendorStatus.PENDING_VERIFICATION, VendorStatus.ON_HOLD):
            raise HTTPException(status_code=409, detail=f"A vendor that is {vendor.status.replace('_', ' ').lower()} cannot be approved.")
        vendor.status = status
        if action == "APPROVE" or not vendor.approved_by:
            vendor.approved_by = who
            vendor.approved_at = datetime.utcnow()
    else:
        if action in ("HOLD", "BLOCK", "DEACTIVATE") and not remarks:
            raise HTTPException(status_code=400, detail="Say why - putting a vendor on hold, blocking or deactivating needs remarks.")
        vendor.status = status

    log(db, current_user, entity_type="vendor", entity_id=vendor.id, action=f"Vendor {action.title()}",
        previous=previous, new={"status": vendor.status, "documents_verified": vendor.documents_verified},
        remarks=remarks)
    db.commit()
    db.refresh(vendor)
    return vendor


def assert_usable(vendor: Vendor) -> None:
    if vendor.status not in VendorStatus.USABLE:
        raise HTTPException(
            status_code=409,
            detail=f"{vendor.name} is {vendor.status.replace('_', ' ').lower()}. "
                   "Only approved and active vendors can quote or be ordered from.",
        )


# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------
def performance(vendor: Vendor, db: Session) -> dict:
    """What the record says about how this vendor has done.

    Delivery and quality need goods receipts, which this module does not
    record, so those are reported as not yet measured rather than as zero.
    """

    quotes = db.query(func.count(VendorQuotation.id)).filter(
        VendorQuotation.vendor_id == vendor.id, VendorQuotation.is_latest.is_(True)
    ).scalar() or 0
    selected = db.query(func.count(VendorQuotation.id)).filter(
        VendorQuotation.vendor_id == vendor.id, VendorQuotation.status == "SELECTED"
    ).scalar() or 0
    orders = db.query(PurchaseOrder).filter(
        PurchaseOrder.vendor_id == vendor.id, PurchaseOrder.status != "CANCELLED"
    ).all()
    return {
        "quotations": quotes,
        "selected": selected,
        "win_rate": round(selected / quotes * 100, 1) if quotes else None,
        "purchase_orders": len(orders),
        "po_value": money(sum(o.grand_total or 0 for o in orders)),
        "on_time_delivery": None,
        "quality_acceptance": None,
        "note": "Delivery and quality are measured from goods receipts, which are not recorded yet.",
    }


def serialize(vendor: Vendor, db: Session, *, full: bool = False) -> dict:
    data = {
        "id": vendor.id,
        "vendor_code": vendor.vendor_code,
        "name": vendor.name,
        "vendor_type": vendor.vendor_type,
        "contact_person": vendor.contact_person,
        "designation": vendor.designation,
        "mobile": vendor.mobile,
        "email": vendor.email,
        "address": vendor.address,
        "city": vendor.city,
        "state": vendor.state,
        "pin_code": vendor.pin_code,
        "gstin": vendor.gstin,
        "pan": vendor.pan,
        "bank_name": vendor.bank_name,
        "account_holder": vendor.account_holder,
        "account_number": vendor.account_number,
        "ifsc": vendor.ifsc,
        "branch": vendor.branch,
        "bank_address": vendor.bank_address,
        "account_type": vendor.account_type,
        "micr": vendor.micr,
        "bank_pin": vendor.bank_pin,
        "website": vendor.website,
        "coi_number": vendor.coi_number,
        "registration_no": vendor.registration_no,
        "product_categories": vendor.product_categories or [],
        "brands": vendor.brands or [],
        "payment_terms": vendor.payment_terms,
        "credit_days": vendor.credit_days,
        "payment_term_type": vendor.payment_term_type,
        "advance_percent": vendor.advance_percent,
        "payment_mode": vendor.payment_mode,
        "freight_terms": vendor.freight_terms,
        "lead_time_days": vendor.lead_time_days,
        "warranty_terms": vendor.warranty_terms,
        "documents": vendor.documents or {},
        "status": vendor.status,
        "usable": vendor.status in VendorStatus.USABLE,
        "documents_verified": vendor.documents_verified,
        "verified_at": iso(vendor.verified_at),
        "approved_at": iso(vendor.approved_at),
        "remarks": vendor.remarks,
        "created_at": iso(vendor.created_at),
    }

    if full:
        from app.services.procurement import purchase_orders, quotations

        data["performance"] = performance(vendor, db)
        data["quotations"] = [
            quotations.serialize(q, db, full=False)
            for q in db.query(VendorQuotation)
            .filter(VendorQuotation.vendor_id == vendor.id)
            .order_by(VendorQuotation.id.desc()).limit(100).all()
        ]
        data["purchase_orders"] = [
            purchase_orders.serialize(po, db, full=False)
            for po in db.query(PurchaseOrder)
            .filter(PurchaseOrder.vendor_id == vendor.id)
            .order_by(PurchaseOrder.id.desc()).limit(100).all()
        ]
        data["activity"] = activity_rows(db, entity_type="vendor", entity_id=vendor.id)

    return data


def list_vendors(db: Session, *, search: str | None = None, status: str | None = None,
                 usable: bool = False, category: str | None = None, page: int = 1, size: int = 20) -> dict:
    query = db.query(Vendor)

    counts = dict(db.query(Vendor.status, func.count(Vendor.id)).group_by(Vendor.status).all())

    if usable:
        query = query.filter(Vendor.status.in_(VendorStatus.USABLE))
    elif status:
        query = query.filter(Vendor.status == status.upper())

    if search:
        like = f"%{search.strip()}%"
        query = query.filter(or_(
            Vendor.name.ilike(like), Vendor.vendor_code.ilike(like), Vendor.gstin.ilike(like),
            Vendor.contact_person.ilike(like), Vendor.city.ilike(like),
        ))

    rows = query.order_by(Vendor.name).all()
    if category:
        wanted = category.strip().lower()
        rows = [v for v in rows if any(wanted == str(c).lower() for c in v.product_categories or [])]

    total = len(rows)
    size = min(max(size, 1), 500)
    start = max(0, (page - 1) * size)

    return {
        "data": [serialize(v, db) for v in rows[start:start + size]],
        "total": total,
        "counts": counts,
        "summary": summary(db),
    }


def summary(db: Session) -> dict:
    """The KPI row over Vendors, across every vendor (not the page on
    screen): how many can be bought from, what waits on verification, what
    is stopped, whose papers are missing, and what is being bought."""

    from app.core.procurement import POStatus
    from app.models.procurement import PurchaseOrder

    vendors = db.query(Vendor.status, Vendor.documents).all()
    usable = sum(1 for status, _ in vendors if status in VendorStatus.USABLE)
    waiting = sum(1 for status, _ in vendors if status in (VendorStatus.DRAFT, VendorStatus.PENDING_VERIFICATION))
    stopped = sum(1 for status, _ in vendors if status in (VendorStatus.ON_HOLD, VendorStatus.BLOCKED))
    # GST, PAN and bank proof are what verification needs.
    missing = sum(1 for _, docs in vendors if not all((docs or {}).get(k) for k in ("gst", "pan", "bank")))
    live = (POStatus.APPROVED, POStatus.SENT, POStatus.ACKNOWLEDGED, POStatus.PARTIALLY_RECEIVED,
            POStatus.FULLY_RECEIVED, POStatus.CLOSED)
    spend, buying_from = (
        db.query(func.coalesce(func.sum(PurchaseOrder.grand_total), 0), func.count(func.distinct(PurchaseOrder.vendor_id)))
        .filter(PurchaseOrder.status.in_(live))
        .one()
    )
    return {
        "total": len(vendors),
        "usable": usable,
        "waiting": waiting,
        "stopped": stopped,
        "documents_missing": missing,
        "spend": float(spend),
        "buying_from": int(buying_from),
    }
