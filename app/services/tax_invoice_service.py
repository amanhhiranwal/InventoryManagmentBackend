"""Tax invoices: raised by Accounts once production marks an order ready.

Everything comes from the order's latest proforma invoice: the seller, the
PI number and date as the reference, its Mode/Terms of Payment, the
addresses, the goods, rates, taxes and terms, frozen at that moment, with
the serials production issued printed under each line. Accounts add only
the buyer's order and the motor vehicle number. Numbered TI/<n>/<yy-yy>
per selling company, from 1 each April. Raising one needs the
tax_invoice.create tick in Roles & Access.

At or above Rs 50,000 the e-way bill comes next (eway_bill_service); the
order goes on to logistics only once it has one.
"""

from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.fulfilment import ACCOUNTS, EDIT_SHIP_TO, EWAY_BILL_THRESHOLD, LOGISTICS, RAISE_TAX_INVOICE
from app.core.timezone import now_ist
from app.core.workflow_status import SalesOrderStatus
from app.models.company import Company
from app.models.sales_order import SalesOrder
from app.models.tax_invoice import TaxInvoice

GENERATED = "GENERATED"
CANCELLED = "CANCELLED"

#: What the invoice cannot go without. All but the vehicle come from the PI.
REQUIRED = {
    "mode_of_payment": "Mode/Terms of Payment",
    "reference": "Reference No. & Date",
    "dispatched_through": "Dispatched through",
    "vehicle_number": "Motor Vehicle No.",
}
LIMITS = {
    "mode_of_payment": 500, "reference": 200, "buyer_order_no": 100, "other_references": 200,
    "dispatched_through": 120, "destination": 120, "terms_of_delivery": 300, "vehicle_number": 30,
}


def financial_year(day: date) -> str:
    """26-27 for any date from April 2026 to March 2027."""

    start = day.year if day.month >= 4 else day.year - 1
    return f"{str(start)[-2:]}-{str(start + 1)[-2:]}"


def live_invoice(order: SalesOrder, db: Session) -> TaxInvoice | None:
    return (
        db.query(TaxInvoice)
        .filter(TaxInvoice.sales_order_id == order.id, TaxInvoice.status == GENERATED)
        .order_by(TaxInvoice.id.desc())
        .first()
    )


def needs_eway_bill(invoice: TaxInvoice) -> bool:
    return float(invoice.grand_total or 0) >= EWAY_BILL_THRESHOLD


def assert_ready_for_logistics(order: SalesOrder, db: Session) -> str:
    """Accounts send the order on only once it is invoiced, with its e-way
    bill when the value needs one. Returns the note for the activity."""

    invoice = live_invoice(order, db)
    if invoice is None:
        raise HTTPException(status_code=400, detail="Generate the tax invoice before sending the order to logistics.")
    if needs_eway_bill(invoice) and not invoice.eway_bill_no:
        raise HTTPException(
            status_code=400,
            detail=f"{invoice.invoice_number} is Rs {invoice.grand_total:,.2f}: generate its e-way bill first.",
        )
    return f"Tax invoice {invoice.invoice_number}" + (f", e-way bill {invoice.eway_bill_no}." if invoice.eway_bill_no else ".")


def _has(current_user: dict, permission: str, db: Session) -> bool:
    from app.services.procurement.common import has_permission

    return bool(current_user.get("is_super_admin")) or has_permission(current_user, permission, db)


def _order(order_id: int, db: Session, *, lock: bool = False) -> SalesOrder:
    query = db.query(SalesOrder).filter(SalesOrder.id == order_id)
    order = (query.with_for_update() if lock else query).first()
    if order is None:
        raise HTTPException(status_code=404, detail="Sales order not found.")
    return order


def assert_can_raise(current_user: dict, db: Session) -> None:
    """Raising a tax invoice or its e-way bill: the Roles & Access tick."""

    if not _has(current_user, RAISE_TAX_INVOICE, db):
        raise HTTPException(
            status_code=403,
            detail="Raising tax invoices is not ticked for your role. Ask for it in Roles & Access.",
        )


def assert_can_see(order: SalesOrder, current_user: dict, db: Session) -> None:
    """Accounts raise it and logistics ship against it; the sales line that
    may see the order may see its invoice too."""

    from app.services.fulfilment_desk_service import FulfilmentDeskService

    for role in (ACCOUNTS, LOGISTICS):
        try:
            FulfilmentDeskService.assert_staffs(role, current_user, db)
            return
        except HTTPException:
            continue
    FulfilmentDeskService.assert_can_view(order, current_user, db)


def _short(day) -> str:
    if not day:
        return ""
    value = day if isinstance(day, (date, datetime)) else datetime.fromisoformat(str(day)[:19])
    return value.strftime("%-d-%b-%y")


def serials_by_line(order: SalesOrder) -> dict[int, list[str]]:
    """The serials production issued for each order line, less any that came back."""

    from app.services.stock_movement_service import IN, OUT, movements_col

    out: dict[int, list[str]] = {}
    back: set[str] = set()
    for move in movements_col.find({"order_id": int(order.id), "by_serial": True}).sort("created_at", 1):
        serial = str(move.get("serial_number") or "").strip()
        if not serial:
            continue
        if move.get("direction") == IN:
            back.add(serial.upper())
        elif move.get("direction") == OUT:
            out.setdefault(int(move.get("line") or 0), []).append(serial)
    return {line: [s for s in serials if s.upper() not in back] for line, serials in out.items()}


def _with_serials(order: SalesOrder, items: list[dict]) -> list[dict]:
    """The PI's lines, each with its serials: by position when the PI lists
    the order's lines in order, else by product name."""

    serials = serials_by_line(order)
    order_lines = order.items or []
    names = {
        str(line.get("product") or line.get("name") or "").strip().lower(): index
        for index, line in enumerate(order_lines)
    }
    same_shape = len(order_lines) == len(items)
    out = []
    for index, item in enumerate(items):
        line = index if same_shape else names.get(str(item.get("product") or item.get("name") or "").strip().lower())
        out.append({**item, "serials": serials.get(line, []) if line is not None else []})
    return out


def _pi_seller(db: Session):
    """The company the PI is issued by: the one whose GSTIN is the seller's
    printed on it (the Company Profile). None if no company carries it."""

    from app.services.proforma_invoice_service import ProformaInvoiceService

    gstin = (ProformaInvoiceService.company_profile(db).get("gstin") or "").strip().upper()
    if not gstin:
        return None
    from sqlalchemy import func

    row = db.query(Company.id).filter(func.upper(func.trim(Company.gst_number)) == gstin).first()
    return row[0] if row else None


def known_company(order: SalesOrder, db: Session | None = None):
    """The company an order is sold from: the PI's seller (the invoice prints
    it, so it numbers it too), else the order's selling company, else the
    one its issued units belong to, else the company the sale was raised
    under (the order's, then its proposal's). None only when nothing
    records it, and only then are Accounts asked."""

    if db is not None:
        seller = _pi_seller(db)
        if seller:
            return seller
    if order.selling_company_id:
        return order.selling_company_id
    from app.services.stock.gate_pass import _rows_from_order

    from_units = _rows_from_order(order)[1]
    if from_units:
        return from_units
    if order.company_id:
        return order.company_id
    if db is not None and order.quotation_id:
        from app.models.quotation import Quotation

        row = db.query(Quotation.company_id).filter(Quotation.quote_number == order.quotation_id).first()
        if row and row[0]:
            return row[0]
    return None


def _addresses(order: SalesOrder, data: dict) -> tuple[dict, dict]:
    """Bill-to and ship-to for the invoice: the PI's, else the order's; a
    ship-to missing on both is the bill-to (goods go where they are billed)."""

    bill = data.get("billing_address") or order.billing_address or {}
    ship = data.get("shipping_address") or order.shipping_address or bill
    return bill, ship


def _selling_company(order: SalesOrder, chosen, current_user: dict, db: Session):
    """The company the invoice is numbered under: the one known for the
    order, else the one Accounts choose from the companies they work in."""

    known = known_company(order, db)
    if known:
        return known
    if not chosen:
        raise HTTPException(status_code=400, detail="Choose the company this invoice is raised from.")
    from app.services.company_scope_service import CompanyScopeService

    CompanyScopeService.assert_company_allowed(current_user, str(chosen), db)
    return chosen


def _latest_pi(order: SalesOrder, db: Session):
    from app.services.fulfilment_desk_service import _latest_invoice

    pi = _latest_invoice(order, db)
    if pi is None:
        raise HTTPException(status_code=400, detail=f"{order.order_number} has no proforma invoice to invoice from.")
    return pi


def _voucher(order: SalesOrder, pi, data: dict, ship: dict) -> dict:
    """The voucher fields as the PI gives them; the vehicle is Accounts'."""

    from app.services.proforma_invoice_pdf_service import mode_of_payment

    return {
        # As the PI prints it under Mode/Terms of Payment.
        "mode_of_payment": mode_of_payment(data),
        "reference": f"{pi.pi_number or ''} dt. {_short(data.get('issue_date'))}".strip(),
        "buyer_order_no": order.po_number or "",
        "buyer_order_date": order.po_date.date().isoformat() if order.po_date else None,
        "other_references": order.order_number or "",
        "dispatched_through": "By Road",
        "destination": ship.get("city") or "",
        "terms_of_delivery": "",
        "vehicle_number": "",
    }


def prefill(order_id: int, current_user: dict, db: Session) -> dict:
    """The form Accounts see: the voucher filled from the latest PI, the
    goods with their serials, and the invoice if it is already raised."""

    order = _order(order_id, db)
    assert_can_see(order, current_user, db)
    existing = live_invoice(order, db)
    if existing is not None:
        return {
            "invoice": serialize(existing),
            "can_edit_ship_to": _has(current_user, EDIT_SHIP_TO, db),
            "can_raise": _has(current_user, RAISE_TAX_INVOICE, db),
        }

    from app.services.proforma_invoice_service import serialize_proforma_invoice

    pi = _latest_pi(order, db)
    data = serialize_proforma_invoice(pi)
    bill, ship = _addresses(order, data)
    from app.services.company_scope_service import CompanyScopeService

    known = known_company(order, db)
    visible = CompanyScopeService.visible_company_ids(current_user, db)
    companies = db.query(Company.id, Company.company_name)
    if visible is not None:
        companies = companies.filter(Company.id.in_(visible or [None]))
    return {
        "invoice": None,
        "can_edit_ship_to": _has(current_user, EDIT_SHIP_TO, db),
        "can_raise": _has(current_user, RAISE_TAX_INVOICE, db),
        "eway_threshold": EWAY_BILL_THRESHOLD,
        # None: the system cannot tell, so Accounts choose from these.
        "company_id": str(known) if known else None,
        "companies": [{"id": str(cid), "name": name} for cid, name in companies.order_by(Company.company_name).all()],
        "draft": {
            "order_id": order.id,
            "order_number": order.order_number,
            "pi_number": pi.pi_number,
            "pi_date": data.get("issue_date"),
            **_voucher(order, pi, data, ship),
            "terms": [str(t).strip() for t in (data.get("commercial_terms") or []) if str(t).strip()],
            "bill_to": bill,
            "ship_to": ship,
            "party": data.get("company_name") or data.get("customer_name"),
            "items": _with_serials(order, data.get("items") or []),
            "grand_total": float(data.get("grand_total") or 0),
            "needs_eway_bill": float(data.get("grand_total") or 0) >= EWAY_BILL_THRESHOLD,
        },
    }


def _text(payload: dict, key: str) -> str:
    value = " ".join(str(payload.get(key) or "").split())
    if len(value) > LIMITS.get(key, 200):
        raise HTTPException(status_code=400, detail=f"{REQUIRED.get(key, key.replace('_', ' ').title())} is too long.")
    return value


def generate(order_id: int, payload: dict, current_user: dict, db: Session) -> TaxInvoice:
    """Raise the order's tax invoice. One per order; the order row is locked
    so two clicks cannot raise two, and the company row so two orders cannot
    take the same number."""

    from app.services.procurement.common import actor
    from app.services.proforma_invoice_service import serialize_proforma_invoice

    assert_can_raise(current_user, db)
    order = _order(order_id, db, lock=True)
    if order.status != SalesOrderStatus.READY:
        raise HTTPException(status_code=409, detail=f"{order.order_number} is not ready for its tax invoice.")
    if live_invoice(order, db) is not None:
        raise HTTPException(status_code=409, detail=f"{order.order_number} already has a tax invoice.")
    company_id = _selling_company(order, payload.get("company_id"), current_user, db)

    pi = _latest_pi(order, db)
    data = serialize_proforma_invoice(pi)
    bill_to, ship_to = _addresses(order, data)
    data["billing_address"], data["shipping_address"] = bill_to, ship_to
    # The PI's values, unless the caller sends its own (the screen sends
    # only the buyer's order and the vehicle).
    defaults = _voucher(order, pi, data, ship_to)
    fields = {key: _text(payload, key) or _text(defaults, key) for key in LIMITS}
    missing = [label for key, label in REQUIRED.items() if not fields[key]]
    if missing:
        raise HTTPException(status_code=400, detail=f"Fill in {', '.join(missing)} to generate the tax invoice.")
    fields["vehicle_number"] = fields["vehicle_number"].replace(" ", "").upper()

    buyer_order_date = None
    if payload.get("buyer_order_date"):
        try:
            buyer_order_date = date.fromisoformat(str(payload["buyer_order_date"])[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="The buyer's order date is not a date.")

    if payload.get("ship_to") is not None and payload.get("ship_to") != ship_to:
        if not _has(current_user, EDIT_SHIP_TO, db):
            raise HTTPException(status_code=403, detail="You may not change the ship-to address. Ask for it in Roles & Access.")
        if not isinstance(payload["ship_to"], dict):
            raise HTTPException(status_code=400, detail="The ship-to address must be an address.")
        ship_to = {k: " ".join(str(v or "").split())[:200] for k, v in payload["ship_to"].items()
                   if k in ("street", "city", "state", "pin", "zipCode", "country")}
        if not ship_to.get("street") or not ship_to.get("city"):
            raise HTTPException(status_code=400, detail="The ship-to address needs at least the street and the city.")
        data["shipping_address"] = ship_to
    data["items"] = _with_serials(order, data.get("items") or [])

    today = now_ist().date()
    year = financial_year(today)
    # Held until commit: the next invoice of this company waits for this one.
    db.query(Company.id).filter(Company.id == company_id).with_for_update().first()
    last = (
        db.query(TaxInvoice.seq)
        .filter(TaxInvoice.company_id == company_id, TaxInvoice.financial_year == year)
        .order_by(TaxInvoice.seq.desc())
        .first()
    )
    seq = (last[0] if last else 0) + 1
    who, name = actor(current_user, db)
    invoice = TaxInvoice(
        company_id=company_id, sales_order_id=order.id, proforma_invoice_id=pi.id,
        financial_year=year, seq=seq, invoice_number=f"TI/{seq}/{year}", invoice_date=today,
        status=GENERATED, data=data, bill_to=data.get("billing_address") or {}, ship_to=ship_to,
        grand_total=float(data.get("grand_total") or 0), buyer_order_date=buyer_order_date,
        eway_status="NONE", created_by=who, created_by_name=name, **fields,
    )
    db.add(invoice)

    from app.services.sales_order_service import SalesOrderService

    SalesOrderService.record_activity(
        db, order, action="Tax Invoice Created",
        description=f"{invoice.invoice_number} for Rs {invoice.grand_total:,.2f}"
        + ("; an e-way bill is needed before dispatch." if needs_eway_bill(invoice) else "."),
        from_status=order.status, to_status=order.status, user_id=current_user.get("user_id"), commit=False,
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def for_order(order_id: int, current_user: dict, db: Session) -> TaxInvoice:
    order = _order(order_id, db)
    assert_can_see(order, current_user, db)
    invoice = live_invoice(order, db)
    if invoice is None:
        raise HTTPException(status_code=404, detail=f"{order.order_number} has no tax invoice yet.")
    return invoice


def serialize(invoice: TaxInvoice) -> dict:
    return {
        "id": invoice.id,
        "sales_order_id": invoice.sales_order_id,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date.isoformat() if invoice.invoice_date else None,
        "status": invoice.status,
        "grand_total": invoice.grand_total,
        "mode_of_payment": invoice.mode_of_payment,
        "reference": invoice.reference,
        "buyer_order_no": invoice.buyer_order_no,
        "buyer_order_date": invoice.buyer_order_date.isoformat() if invoice.buyer_order_date else None,
        "other_references": invoice.other_references,
        "dispatched_through": invoice.dispatched_through,
        "destination": invoice.destination,
        "terms_of_delivery": invoice.terms_of_delivery,
        "vehicle_number": invoice.vehicle_number,
        "bill_to": invoice.bill_to,
        "ship_to": invoice.ship_to,
        "party": (invoice.data or {}).get("company_name") or (invoice.data or {}).get("customer_name"),
        "items": (invoice.data or {}).get("items") or [],
        # The PI's terms & conditions, printed on the invoice too.
        "terms": [str(t).strip() for t in ((invoice.data or {}).get("commercial_terms") or []) if str(t).strip()],
        "needs_eway_bill": needs_eway_bill(invoice),
        "eway_status": invoice.eway_status,
        "eway_bill_no": invoice.eway_bill_no,
        "eway_bill_date": invoice.eway_bill_date.isoformat() if invoice.eway_bill_date else None,
        "eway_valid_upto": invoice.eway_valid_upto.isoformat() if invoice.eway_valid_upto else None,
        "eway_details": invoice.eway_details or {},
        "eway_error": invoice.eway_error,
        "created_by_name": invoice.created_by_name,
        "created_at": invoice.created_at.isoformat() if invoice.created_at else None,
    }
