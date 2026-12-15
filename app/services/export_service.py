"""Excel downloads of the sales lists, with every record the caller may see.

Each one reads the same query its list screen reads - the reporting line
and the company picked at the top - without the search, the filters or the
paging. Who may download at all is a permission of its own for each list
(Roles & Access), checked on the route.
"""

import json
from io import BytesIO

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session, joinedload

from app.core.timezone import to_ist
from app.models.company import Company
from app.models.lead import Lead
from app.models.opportunity import Opportunity
from app.models.quotation import Quotation
from app.models.sales_order import SalesOrder
from app.services.lead_service import LeadService
from app.services.opportunity_service import OpportunityService
from app.services.quotation_service import QuotationService
from app.services.sales_order_service import SalesOrderService
from app.utils.user_names import get_user_names_helper

#: The words the screens use for each stored status.
OPPORTUNITY_STAGES = {
    "QUALIFICATION": "Qualified", "REQUIREMENT": "Requirement", "DEMO": "Demo Scheduled",
    "PROPOSAL": "Proposal Sent", "NEGOTIATION": "Negotiation", "WON": "Closed Won", "LOST": "Dead",
}
PROPOSAL_STATUSES = {
    "DRAFT": "Draft", "PENDING_APPROVAL": "Pending Approval", "SENT": "Sent",
    "ACCEPTED": "Accepted", "REJECTED": "Rejected", "EXPIRED": "Expired",
}
ORDER_STATUSES = {
    "DRAFT": "Draft", "PENDING_APPROVAL": "Pending Approval", "CONFIRMED": "Approved",
    "ADVANCE_ACCEPTED": "Advance Accepted", "ORDER_PROCESSED": "With Accounts",
    "PAYMENT_VERIFIED": "Payment Verified", "PROCUREMENT": "In Production", "READY": "Ready To Dispatch",
    "DISPATCHED": "Dispatched", "OUT_FOR_DELIVERY": "Out For Delivery", "DELIVERED": "Delivered",
    "INSTALLED": "Installed", "ON_HOLD": "On Hold", "RELEASED": "Released", "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
}

#: Excel's own limit on the text of one cell.
CELL_LIMIT = 32767


class Money(float):
    """An amount, shown with two decimals."""


def _money(value) -> Money:
    return Money(value or 0)


def _date(value):
    """A stored time as the date on an Indian calendar."""

    if value is None:
        return None
    return to_ist(value).date() if hasattr(value, "hour") else value


def _cell(sheet, value):
    # An old record can hold anything in its saved details; a list or object
    # is written as text rather than failing the whole file.
    if value is not None and not isinstance(value, (str, int, float)) and not hasattr(value, "year"):
        value = str(value)
    if isinstance(value, str):
        cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value)[:CELL_LIMIT])
        # Always text, whatever the record says: a name or remark beginning
        # with "=" must never run as a formula in whoever opens the file.
        cell.data_type = "s"
        return cell
    if value is None:
        return None
    if isinstance(value, Money):
        cell = WriteOnlyCell(sheet, value=float(value))
        cell.number_format = "#,##0.00"
        return cell
    if hasattr(value, "year"):
        cell = WriteOnlyCell(sheet, value=value)
        cell.number_format = "dd-mmm-yyyy"
        return cell
    return value


def workbook(title: str, headers: list[str], rows: list[list]) -> bytes:
    book = Workbook(write_only=True)
    sheet = book.create_sheet(title)
    sheet.freeze_panes = "A2"
    for index, header in enumerate(headers, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = max(14, min(len(header) + 4, 40))

    bold = Font(bold=True)
    head = []
    for header in headers:
        cell = WriteOnlyCell(sheet, value=header)
        cell.font = bold
        head.append(cell)
    sheet.append(head)
    for row in rows:
        sheet.append([_cell(sheet, value) for value in row])

    out = BytesIO()
    book.save(out)
    return out.getvalue()


def _people(db: Session, *ids) -> dict[str, str]:
    return get_user_names_helper(list({str(i) for i in ids if i}), db)


def _companies(db: Session) -> dict:
    return dict(db.query(Company.id, Company.company_name).all())


# ----------------------------------------------------------------------
# Leads
# ----------------------------------------------------------------------
def _lead_meta(description: str | None) -> dict:
    """Details older leads kept inside their description, as the Leads
    screen still reads them (parseLeadDescription)."""

    if not description:
        return {}
    if description.startswith("CRM_META:"):
        try:
            data = json.loads(description[len("CRM_META:"):])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass  # not JSON after all: read it as the older "Key: value" text

    meta: dict = {}
    labels = {"Contact Name:": "contactName", "Email:": "email", "Organization:": "organizationName",
              "Type:": "customerType", "GST:": "gstNumber", "PAN:": "panNumber", "COI:": "coiNumber",
              "Lead Source:": "leadSource"}
    for part in description.split("|"):
        value = part.strip()
        for label, key in labels.items():
            if value.startswith(label):
                meta[key] = value[len(label):].strip()
        if value.startswith("Address:"):
            pieces = [p.strip() for p in value[len("Address:"):].split(",")]
            meta.update(zip(("address", "city", "state"), pieces))
            pin = next((w for w in " ".join(pieces[3:]).split() if w.isdigit() and len(w) in (5, 6)), None)
            if pin:
                meta["zipCode"] = pin
    return meta


def leads(current_user: dict, db: Session) -> bytes:
    rows = (
        LeadService.visible_query(current_user["user_id"], current_user.get("is_super_admin", False), db)
        .options(joinedload(Lead.customer_type), joinedload(Lead.state), joinedload(Lead.lead_source))
        .order_by(Lead.created_at.desc())
        .all()
    )
    names = _people(db, *[r.creator_id for r in rows], *[r.assigned_to_id for r in rows])
    companies = _companies(db)

    headers = ["Lead ID", "Organization Name", "Contact Person", "Assigned To", "Status", "Created At",
               "Customer Type", "Website", "Email", "Mobile", "Address", "City", "State", "PIN / ZIP", "Country",
               "GST", "PAN", "COI", "Designation", "Lead Source", "Title", "Requirements", "Remarks",
               "Created By", "Stage", "Product Category", "Company"]
    out = []
    for lead in rows:
        meta = _lead_meta(lead.description)

        def of(value, key, otherwise=""):
            return value or meta.get(key) or otherwise

        out.append([
            f"#LD-{lead.id}",
            of(lead.organization_name, "organizationName"),
            of(lead.contact_name, "contactName"),
            names.get(str(lead.assigned_to_id), ""),
            (lead.status or "").replace("_", " ").title(),
            _date(lead.created_at),
            of(lead.customer_type.name if lead.customer_type else None, "customerType"),
            of(lead.website, "website"),
            of(lead.email, "email"),
            of(lead.mobile_number, "mobileNumber"),
            of(lead.office_address, "address"),
            of(lead.city, "city"),
            of(lead.state.name if lead.state else None, "state"),
            of(lead.zip_code, "zipCode"),
            of(lead.country, "country", "India"),
            of(lead.gst_number, "gstNumber"),
            of(lead.pan_number, "panNumber"),
            of(lead.coi_number, "coiNumber"),
            of(lead.designation, "designation"),
            of(lead.lead_source.name if lead.lead_source else None, "leadSource"),
            lead.title or "",
            lead.requirements or "",
            of(lead.remarks, "remarks"),
            names.get(str(lead.creator_id), ""),
            (lead.stage or "").replace("_", " ").title(),
            lead.product_category or "",
            companies.get(lead.company_id, ""),
        ])
    return workbook("Leads", headers, out)


# ----------------------------------------------------------------------
# Opportunities
# ----------------------------------------------------------------------
def _opportunity_name(opportunity: Opportunity) -> str:
    """As the list shows it: a title saved as "Contact (Organisation)"
    reads as the organisation."""

    title = opportunity.title or opportunity.organization_name or ""
    if title.endswith(")") and "(" in title:
        inner = title[title.index("(") + 1:-1].strip()
        if inner:
            return inner
    return title


def opportunities(current_user: dict, db: Session) -> bytes:
    rows = (
        OpportunityService.visible_query(current_user, db)
        .options(joinedload(Opportunity.customer_type), joinedload(Opportunity.state))
        .all()
    )
    names = _people(db, *[r.creator_id for r in rows], *[r.assigned_to_id for r in rows])
    companies = _companies(db)

    headers = ["Lead ID", "Opportunity Name", "Organization Name", "Contact Person", "Est. Deal Value",
               "Assigned To", "Status", "Priority", "Email", "Phone", "City", "State", "Customer Type",
               "Expected Closing Date", "Created At", "Created By", "Products Total", "Requirements", "Remarks",
               "Company"]
    out = [[
        f"#LD-{o.lead_id}" if o.lead_id else "",
        _opportunity_name(o),
        o.organization_name or "",
        o.contact_name or "",
        _money(o.deal_value),
        names.get(str(o.assigned_to_id)) or names.get(str(o.creator_id), ""),
        OPPORTUNITY_STAGES.get(o.status, o.status or ""),
        o.priority or "",
        o.email or "",
        o.mobile_number or "",
        o.city or "",
        o.state.name if o.state else "",
        o.customer_type.name if o.customer_type else "",
        _date(o.expected_closing_date),
        _date(o.created_at),
        names.get(str(o.creator_id), ""),
        _money(o.products_total),
        o.requirements or "",
        o.remarks or "",
        companies.get(o.company_id, ""),
    ] for o in rows]
    return workbook("Opportunities", headers, out)


# ----------------------------------------------------------------------
# Proposals
# ----------------------------------------------------------------------
def proposals(current_user: dict, db: Session) -> bytes:
    rows = QuotationService.visible_query(current_user, db).order_by(None).order_by(Quotation.id.desc()).all()
    names = _people(db, *[r.assigned_to_id for r in rows])
    companies = _companies(db)

    headers = ["Proposal ID", "Contact Person", "Organization", "Email", "Mobile", "Opportunity", "Subtotal",
               "Order Value", "Assigned To", "Date", "Valid Until", "Status", "Customer Type", "Company"]
    out = [[
        q.quote_number or "",
        q.contact_name or "",
        q.organization_name or "",
        q.email or "",
        q.mobile_number or "",
        q.opportunity_name or "",
        _money(q.subtotal),
        _money(q.total_payable),
        names.get(str(q.assigned_to_id), "Unassigned"),
        _date(q.quotation_date or q.created_at),
        _date(q.validation_date),
        PROPOSAL_STATUSES.get(q.status, q.status or "Draft"),
        q.customer_type or "",
        companies.get(q.company_id, ""),
    ] for q in rows]
    return workbook("Proposals", headers, out)


# ----------------------------------------------------------------------
# Sales orders
# ----------------------------------------------------------------------
def sales_orders(current_user: dict, db: Session) -> bytes:
    rows = SalesOrderService.visible_query(current_user, db).order_by(None).order_by(SalesOrder.id.desc()).all()
    companies = _companies(db)

    headers = ["Order ID", "Customer Name", "Organization", "Order Value", "Assigned To", "Order Date", "Status",
               "Customer Type", "State", "Contact Email", "Contact Phone", "PO Number", "PO Date",
               "Advance Received", "Created By", "Company"]
    out = []
    for order in rows:
        contact = (order.customer_information or {}).get("primary_contact") or {}
        out.append([
            order.order_number or str(order.id),
            order.customer_name or "",
            order.company_name or "",
            _money(order.grand_total),
            order.assigned_to or "Unassigned",
            _date(order.order_date or order.created_at),
            ORDER_STATUSES.get(order.status, order.status or "Draft"),
            order.customer_type or "",
            order.state or "",
            str(contact.get("email") or ""),
            str(contact.get("phone") or ""),
            order.po_number or "",
            _date(order.po_date),
            _money(order.advance_received),
            order.creator_name or "",
            companies.get(order.company_id, ""),
        ])
    return workbook("Sales Orders", headers, out)


#: The words the Pre-Requisition list uses for each stage.
REQUISITION_STAGES = {
    "NEW": "New", "DRAFT": "Draft", "PENDING": "Pending", "APPROVED": "Approved",
    "COMPLETED": "Completed", "REJECTED": "Rejected", "CANCELLED": "Cancelled",
}


def pre_requisitions(current_user: dict, db: Session) -> bytes:
    """Every pre-requisition on the reader's own list: the same rows the page
    shows them, so the file never says more than the screen."""

    from app.models.procurement import PurchaseRequisition
    from app.services.procurement import requisitions

    headers = ["RE Number", "PR Number", "Requested Date", "Requestor", "Requestor Email", "Location",
               "Department", "Company", "Requisition Type", "Priority", "Required By", "Items",
               "Assigned To", "Status"]
    scope, seen = requisitions.visible(current_user, db)
    # As on screen: "New" is procurement's word, others see it approved.
    stages = {**REQUISITION_STAGES, "NEW": "Approved"} if scope == "mine" else REQUISITION_STAGES
    query = db.query(PurchaseRequisition).filter(*seen).order_by(*requisitions.list_order(None, None))
    out = []
    # In pages of 500: the lookups for a page are read once, not per row.
    for start in range(0, query.count(), 500):
        page = query.offset(start).limit(500).all()
        for pr, row in zip(page, requisitions.serialize_many(page, db)):
            out.append([
                row["pr_number"],
                row["purchase_number"] or "",
                _date(pr.pr_date),
                row["requester_name"] or "",
                row["requester_email"] or "",
                row["requester_location"] or "",
                row["department_name"] or "",
                row["company_name"] or "",
                row["purchase_type_label"] or "",
                row["priority_label"] or "",
                _date(pr.required_by),
                row["item_count"],
                # As on screen: whoever it waits on, otherwise who has it.
                (row["waiting_on"] or {}).get("approver_label") or row["assigned_name"] or "",
                stages.get(row["stage"], row["stage"]),
            ])
    return workbook("Pre-Requisitions", headers, out)


#: The words the Purchase Order list uses for each stored status.
PO_STATUSES = {
    "DRAFT": "Draft", "PENDING_APPROVAL": "Pending Approval", "APPROVED": "Approved", "SENT": "Sent",
    "ACKNOWLEDGED": "Acknowledged", "PARTIALLY_RECEIVED": "Part Received", "FULLY_RECEIVED": "Fully Received",
    "CLOSED": "Closed", "CANCELLED": "Cancelled",
}


def purchase_orders(current_user: dict, db: Session) -> bytes:
    """Every purchase order, as the Purchase Order list reads them: that list
    shows all of them to whoever may open it, so the file does too."""

    from app.models.procurement import PurchaseOrder, PurchaseRequisition
    from app.services.procurement import purchase_orders as orders

    headers = ["PO Number", "PO Date", "Vendor Name", "Vendor Email", "Vendor Location", "Requisition", "Purpose",
               "Order Value", "Assigned To", "PR Date", "Expected Delivery", "Payment Terms", "Status", "Created By"]
    out = []
    query = db.query(PurchaseOrder).order_by(PurchaseOrder.id.desc())
    # In pages of 500: the lookups for a page are read once, not per row.
    for start in range(0, query.count(), 500):
        page = query.offset(start).limit(500).all()
        shown = {row["id"]: row for row in orders.serialize_many(page, db)}
        requests = {pr.id: pr for pr in db.query(PurchaseRequisition).filter(
            PurchaseRequisition.id.in_({po.requisition_id for po in page})).all()}
        for po in page:
            row = shown[po.id]
            request = requests.get(po.requisition_id)
            out.append([
                po.po_number,
                _date(po.po_date),
                row["vendor_name"] or "",
                row["vendor_email"] or "",
                row["vendor_location"] or "",
                row["pr_number"] or "",
                row["purpose"] or "",
                _money(po.grand_total),
                row["assigned_name"] or "",
                _date(request.created_at) if request else None,
                po.expected_delivery,
                po.payment_terms or "",
                PO_STATUSES.get(po.status, po.status or ""),
                po.created_by_name or "",
            ])
    return workbook("Purchase Orders", headers, out)


def vendors(db: Session) -> bytes:
    """Every vendor, as the Vendor list reads them: that list shows all of
    them to whoever may open it, so the file does too. No bank details."""

    from app.models.procurement import Vendor
    from app.services.procurement.common import full_name, user_row
    from app.services.procurement.vendors import STATUS_WORDS

    headers = ["Vendor ID", "Vendor Name", "Vendor Type", "Trade Name", "Constitution", "City", "State", "Country",
               "Contact Person", "Contact Email", "Contact Mobile", "GSTIN", "PAN", "Added By", "Created On",
               "Documents", "Status"]
    out = []
    names: dict = {}
    query = db.query(Vendor).order_by(Vendor.name)
    # In pages of 500, each page's names looked up once.
    for start in range(0, query.count(), 500):
        for vendor in query.offset(start).limit(500).all():
            if vendor.created_by and vendor.created_by not in names:
                names[vendor.created_by] = full_name(user_row(vendor.created_by, db))
            out.append([
                vendor.vendor_code,
                vendor.name,
                (vendor.vendor_type_other or "Others") if vendor.vendor_type == "Other" else vendor.vendor_type or "",
                vendor.trade_name or "",
                vendor.constitution or "",
                vendor.city or "",
                vendor.state or "",
                vendor.country or "",
                vendor.contact_person or "",
                vendor.email or "",
                vendor.mobile or "",
                vendor.gstin or "",
                vendor.pan or "",
                names.get(vendor.created_by, ""),
                _date(vendor.created_at),
                "Verified" if vendor.documents_verified else "Not verified",
                STATUS_WORDS.get(vendor.status, vendor.status or ""),
            ])
    return workbook("Vendors", headers, out)
