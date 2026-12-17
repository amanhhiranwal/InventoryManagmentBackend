"""The vendor master, kept by the procurement team.

Vendors never sign in, register or receive anything from the system: the
team records who they deal with, verifies the documents, and approves a
vendor before quotations are recorded against it or orders placed with it.
"""

import re
from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.core.field_checks import (
    check_aadhaar,
    check_email,
    check_gstin,
    check_mobile,
    check_pan,
    check_pin,
    check_pin_for,
)
from app.core.procurement import VENDOR_TYPES, VendorStatus
from app.core.timezone import iso
from app.models.procurement import PurchaseOrder, Vendor, VendorQuotation
from app.models.user import User
from app.services.procurement.common import (
    activity_rows,
    actor,
    attachments,
    full_name,
    log,
    money,
    next_reference,
    text,
    today,
    user_row,
)

IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
MICR = re.compile(r"^\d{9}$")
#: What a vendor's bank account can be: current, cash credit or overdraft.
ACCOUNT_TYPES = ("Current", "CC", "OD")
CONSTITUTIONS = ("Proprietorship", "Partnership", "LLP", "Pvt Ltd", "Public Ltd")
REGISTRATION_TYPES = ("Registered", "Un-registered")
UNREGISTERED = "Un-registered"
#: The tax identity each registration is created with.
TAX_REQUIRED = {
    "Registered": (("gstin", "GSTIN"), ("pan", "PAN")),
    UNREGISTERED: (("aadhaar", "Aadhaar"), ("pan", "PAN")),
}
#: What the design marks as required, asked for when a new vendor is created
#: (sent for verification). A draft needs only the name.
REQUIRED_TO_CREATE = (
    ("vendor_type", "vendor type"), ("constitution", "constitution"), ("established_on", "year of establishment"),
    ("registration_type", "registration"), ("address", "street address"), ("state", "state"), ("city", "city"),
    ("country", "country"), ("pin_code", "PIN code"), ("contact_person", "contact's full name"),
    ("designation", "designation"), ("mobile", "mobile number"), ("email", "email address"),
    ("account_holder", "beneficiary account name"), ("bank_name", "bank name"), ("branch", "branch name"),
    ("account_number", "account number"), ("account_type", "account type"), ("ifsc", "IFSC code"),
    ("bank_pin", "bank PIN code"), ("cheque_number", "cancelled cheque number"),
)
#: The columns the vendor list can be sorted on.
SORTS = {"code": Vendor.vendor_code, "name": Vendor.name, "contact": Vendor.contact_person,
         "status": Vendor.status, "created": Vendor.created_at}


def get(vendor_id: int, db: Session) -> Vendor:
    vendor = db.query(Vendor).filter(Vendor.id == vendor_id).first()
    if vendor is None:
        raise HTTPException(status_code=404, detail="Vendor not found.")
    return vendor


def _documents(value) -> dict:
    docs = value if isinstance(value, dict) else {}
    kept = {}
    for slot in ("gst", "pan", "aadhaar", "bank", "msme"):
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


def _mobile(payload: dict) -> str | None:
    """The contact's mobile. An Indian number is checked and kept as typed; one
    from another country code is kept as "+code digits"."""

    number = text(payload.get("mobile"), 30)
    code = text(payload.get("mobile_dial_code"), 6) or "+91"
    if code == "+91" or not number:
        return check_mobile(number) or None
    typed = re.sub(r"\D", "", number)
    if not re.fullmatch(r"\+\d{1,4}", code) or not 6 <= len(typed) <= 15:
        raise HTTPException(status_code=400, detail="Enter the mobile number and choose its country code.")
    return f"{code} {typed}"


def _established(value) -> date | None:
    if value in (None, ""):
        return None
    try:
        day = date.fromisoformat(str(value)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="The year of establishment is not a date.")
    if day > today() or day.year < 1800:
        raise HTTPException(status_code=400, detail="The year of establishment cannot be in the future or before 1800.")
    return day


def _one_of(payload: dict, field: str, choices: tuple, label: str) -> str | None:
    value = text(payload.get(field), 30)
    if value and value not in choices:
        raise HTTPException(status_code=400, detail=f"{label} is one of: {', '.join(choices)}.")
    return value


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
    vendor.mobile = _mobile(payload)
    vendor.email = check_email(payload.get("email")) or None
    vendor.address = text(payload.get("address"), 500)
    vendor.city = text(payload.get("city"), 100)
    vendor.state = text(payload.get("state"), 100)
    vendor.country = text(payload.get("country"), 100)
    pin_code = check_pin_for(vendor.country, payload.get("pin_code"))
    if len(pin_code) > 10:
        raise HTTPException(status_code=400, detail="The ZIP code is longer than 10 characters.")
    vendor.pin_code = pin_code or None
    vendor.vendor_type_other = text(payload.get("vendor_type_other"), 100) if vendor_type == "Other" else None
    vendor.constitution = _one_of(payload, "constitution", CONSTITUTIONS, "Constitution")
    vendor.registration_type = _one_of(payload, "registration_type", REGISTRATION_TYPES, "Registration")
    vendor.trade_name = text(payload.get("trade_name"), 200)
    vendor.established_on = _established(payload.get("established_on"))
    cheque = (text(payload.get("cheque_number"), 30) or "").replace(" ", "") or None
    if cheque and not (cheque.isdigit() and len(cheque) <= 20):
        raise HTTPException(status_code=400, detail="The cheque number is digits only.")
    vendor.cheque_number = cheque
    gstin = check_gstin(payload.get("gstin")) or None
    unregistered = vendor.registration_type == UNREGISTERED
    if unregistered and gstin:
        raise HTTPException(status_code=400,
                            detail="An un-registered vendor has no GSTIN. Remove it, or set Registration to Registered.")
    vendor.gstin = gstin
    # A blank box on an edit keeps the number on record: the whole number is
    # never sent back to the screen to be sent in again.
    vendor.aadhaar = (check_aadhaar(payload.get("aadhaar")) or vendor.aadhaar) if unregistered else None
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
    documents = _documents(payload.get("documents"))
    documents.pop("gst" if unregistered else "aadhaar", None)
    vendor.documents = documents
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
    if vendor.status == VendorStatus.PENDING_VERIFICATION:
        required = REQUIRED_TO_CREATE + TAX_REQUIRED.get(vendor.registration_type, ())
        missing = [label for field, label in required if not getattr(vendor, field)]
        if vendor.vendor_type == "Other" and not vendor.vendor_type_other:
            missing.insert(0, "vendor type you mean by Others")
        if missing:
            raise HTTPException(status_code=400,
                                detail=f"Enter the {', '.join(missing)} to create the vendor, or save it as a draft.")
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

    aadhaar_before = vendor.aadhaar
    _apply(vendor, payload)

    if vendor.gstin:
        duplicate = db.query(Vendor).filter(Vendor.gstin == vendor.gstin, Vendor.id != vendor.id).first()
        if duplicate:
            raise HTTPException(status_code=409, detail=f"{duplicate.name} ({duplicate.vendor_code}) already has that GSTIN.")

    after = {"name": vendor.name, "gstin": vendor.gstin, "account_number": vendor.account_number, "ifsc": vendor.ifsc}
    _recheck_if_changed(vendor, {**before, "aadhaar": aadhaar_before}, {**after, "aadhaar": vendor.aadhaar})

    log(db, current_user, entity_type="vendor", entity_id=vendor.id, action="Vendor Updated",
        previous=before, new=after)
    db.commit()
    db.refresh(vendor)
    return vendor


def _recheck_if_changed(vendor: Vendor, before: dict, after: dict) -> None:
    """A changed GSTIN, Aadhaar, account number or IFSC has to be checked
    again: the account number and IFSC together are where the money goes."""

    if vendor.documents_verified and any(before.get(key) != after.get(key) for key in ("gstin", "aadhaar", "account_number", "ifsc")):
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


#: The words the Vendor list uses for each stored status.
STATUS_WORDS = {status: status.replace("_", " ").title() for status in VendorStatus.ALL}

#: Rows accepted in one upload; larger sheets should be split.
MAX_IMPORT_ROWS = 500
#: What the sheet may call a value, as it is stored.
_SYNONYMS = {"others": "Other", "unregistered": "Un-registered", "un registered": "Un-registered",
             "cash credit": "CC", "overdraft": "OD", "cc (cash credit)": "CC", "od (overdraft)": "OD",
             "pvt. ltd.": "Pvt Ltd", "private limited": "Pvt Ltd", "public limited": "Public Ltd"}
#: The sheet's columns, as the vendor form's fields.
IMPORT_FIELDS = (
    "name", "vendor_type", "constitution", "trade_name", "established_on", "registration_type", "website",
    "contact_person", "designation", "mobile", "email", "address", "city", "state", "country", "pin_code",
    "gstin", "pan", "account_holder", "bank_name", "branch", "account_number", "account_type", "ifsc",
    "bank_pin", "cheque_number",
)


def _as_choice(value, choices: tuple) -> str:
    """A sheet's word for a choice, matched ignoring case; one that matches
    nothing is left as typed, for the usual check to refuse."""

    word = str(value or "").strip()
    wanted = _SYNONYMS.get(word.lower(), word)
    return next((c for c in choices if c.lower() == wanted.lower()), wanted)


def _sheet_date(value) -> str | None:
    """A year of establishment as the sheet may write it: 2014, 2014-04-01 or
    01/04/2014 (day first, as it is read in India)."""

    word = str(value or "").strip()
    if not word:
        return None
    if re.fullmatch(r"\d{4}", word):
        return f"{word}-01-01"
    day = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", word)
    if day:
        return f"{day.group(3)}-{int(day.group(2)):02d}-{int(day.group(1)):02d}"
    return word


def import_many(rows, current_user: dict, db: Session) -> dict:
    """Vendors from an uploaded sheet, each saved as a draft.

    Every row is checked on its own, by the same rules as the form: good rows
    are created, and each rejected one comes back with its sheet row number
    and the reason, so just those can be fixed and uploaded again. A name or
    GSTIN already on record, or repeated in the file, is skipped, so
    uploading a file twice adds nothing the second time.
    """

    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=400, detail="The file has no vendor rows.")
    if len(rows) > MAX_IMPORT_ROWS:
        raise HTTPException(status_code=400,
                            detail=f"Upload at most {MAX_IMPORT_ROWS} vendors at a time; this file has {len(rows)}.")

    names = {n.lower() for (n,) in db.query(Vendor.name).all() if n}
    gstins = {g for (g,) in db.query(Vendor.gstin).filter(Vendor.gstin.isnot(None)).all()}
    who, _ = actor(current_user, db)
    created, skipped = 0, []

    for index, raw in enumerate(rows):
        # Row 1 of the sheet is the header, so data starts on row 2.
        number = index + 2
        raw = raw if isinstance(raw, dict) else {}
        row = {key: str(raw.get(key) or "").strip() for key in IMPORT_FIELDS}
        label = row["name"] or "-"

        def skip(reason: str):
            skipped.append({"row": number, "name": label, "reason": reason})

        if not row["name"]:
            skip("The vendor's name is missing.")
            continue
        if row["name"].lower() in names:
            skip("A vendor with this name already exists, or is listed twice in this file.")
            continue
        if re.search(r"\d[eE]\+\d", row["account_number"]):
            skip("The account number has been turned into a power of ten by Excel. Format the column as text.")
            continue

        row["vendor_type"] = _as_choice(row["vendor_type"], VENDOR_TYPES)
        row["constitution"] = _as_choice(row["constitution"], CONSTITUTIONS)
        row["registration_type"] = _as_choice(row["registration_type"], REGISTRATION_TYPES)
        row["account_type"] = _as_choice(row["account_type"], ACCOUNT_TYPES)
        row["established_on"] = _sheet_date(row["established_on"])
        row["gstin"] = row["gstin"].upper()
        if row["gstin"] in gstins:
            skip("A vendor with this GSTIN already exists, or is listed twice in this file.")
            continue

        try:
            # A row that fails leaves nothing behind, and no number taken.
            with db.begin_nested():
                vendor = Vendor()
                _apply(vendor, row)
                vendor.vendor_code = next_reference(db, Vendor, "vendor_code", "VEN", yearly=False)
                vendor.status = VendorStatus.DRAFT
                vendor.created_by = who
                db.add(vendor)
                db.flush()
        except HTTPException as refusal:
            skip(str(refusal.detail))
            continue

        names.add(vendor.name.lower())
        if vendor.gstin:
            gstins.add(vendor.gstin)
        log(db, current_user, entity_type="vendor", entity_id=vendor.id, action="Vendor Created",
            new={"vendor_code": vendor.vendor_code, "name": vendor.name, "status": vendor.status, "source": "excel"})
        created += 1

    db.commit()
    return {"created": created, "total": len(rows), "skipped": skipped}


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
        identity = ("aadhaar", "Aadhaar card") if vendor.registration_type == UNREGISTERED else ("gst", "GST certificate")
        missing = [label for slot, label in (identity, ("pan", "PAN"), ("bank", "bank proof")) if not docs.get(slot)]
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


def serialize(vendor: Vendor, db: Session, *, full: bool = False, names: dict | None = None) -> dict:
    """``names`` ({user id: full name}) spares a list one query per row."""

    if names is None:
        names = {vendor.created_by: full_name(user_row(vendor.created_by, db))} if vendor.created_by else {}
    data = {
        "id": vendor.id,
        "vendor_code": vendor.vendor_code,
        "name": vendor.name,
        "vendor_type": vendor.vendor_type,
        "vendor_type_other": vendor.vendor_type_other,
        "constitution": vendor.constitution,
        "trade_name": vendor.trade_name,
        "established_on": vendor.established_on.isoformat() if vendor.established_on else None,
        "registration_type": vendor.registration_type,
        "country": vendor.country,
        "cheque_number": vendor.cheque_number,
        "created_by_name": names.get(vendor.created_by) or None,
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
        "aadhaar_last4": vendor.aadhaar[-4:] if vendor.aadhaar else None,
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
                 usable: bool = False, category: str | None = None, page: int = 1, size: int = 20,
                 sort: str | None = None, direction: str | None = None) -> dict:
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
            Vendor.contact_person.ilike(like), Vendor.city.ilike(like), Vendor.trade_name.ilike(like),
        ))

    column = SORTS.get(sort or "")
    order = [] if column is None else [(column.desc() if direction == "desc" else column.asc()).nulls_last()]
    rows = query.order_by(*order, Vendor.name).all()
    if category:
        wanted = category.strip().lower()
        rows = [v for v in rows if any(wanted == str(c).lower() for c in v.product_categories or [])]

    total = len(rows)
    size = min(max(size, 1), 500)
    start = max(0, (page - 1) * size)

    shown = rows[start:start + size]
    ids = {v.created_by for v in shown if v.created_by}
    names = {u.id: full_name(u) for u in db.query(User).filter(User.id.in_(ids)).all()} if ids else {}

    return {
        "data": [serialize(v, db, names=names) for v in shown],
        "total": total,
        "counts": counts,
        "summary": summary(db),
    }


def summary(db: Session) -> dict:
    """The KPI row over Vendors, across every vendor (not the page on screen):
    how many there are and how many have had their documents verified. How
    many are new or waiting come from the status counts."""

    total, verified = db.query(
        func.count(Vendor.id),
        func.coalesce(func.sum(case((Vendor.documents_verified.is_(True), 1), else_=0)), 0),
    ).one()
    return {"total": int(total), "verified": int(verified)}
