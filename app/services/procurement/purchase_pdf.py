"""The purchase requisition as a PDF: what is to be bought, what it is
estimated at, where it goes and who has approved it. An internal paper;
nothing here goes to a vendor."""

from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy.orm import Session

from app.core.timezone import to_ist
from app.models.procurement import PurchaseRequisition
from app.services.procurement import requisitions
from app.services.quotation_service import format_inr
from app.services.sales_order_pdf_service import _p, _style

STAGES = {"DRAFT": "Draft", "PENDING": "Approval Pending", "APPROVED": "Approved",
          "COMPLETED": "Completed", "CANCELLED": "Cancelled"}


def _amount(value) -> str:
    """Rs 1,09,740.00: the Indian grouping the screens use, with paise."""

    rupees, paise = divmod(round(float(value or 0) * 100), 100)
    return f"{format_inr(rupees)}.{paise:02d}"


def filename(pr: PurchaseRequisition) -> str:
    return f"{pr.purchase_number}.pdf"


def render(pr: PurchaseRequisition, db: Session) -> bytes:
    data = requisitions.serialize(pr, db)
    items = {item["id"]: item for item in data["items"]}
    buying = [item for item in items.values() if item["to_procure"] > 0]

    title = _style("pr_title", 15, bold=True)
    small = _style("pr_small", 8, "#555555")
    norm = _style("pr_norm", 8.5)
    bold = _style("pr_bold", 8.5, bold=True)
    right = _style("pr_right", 8.5, align="right")

    def day(value) -> str:
        if not value:
            return "-"
        # A plain date stays as it is; a moment is shown on India's day.
        return value.strftime("%d/%m/%Y") if not hasattr(value, "hour") else to_ist(value).strftime("%d/%m/%Y")

    def table(rows, widths, *, head: bool = False):
        built = Table(rows, colWidths=[w * mm for w in widths], repeatRows=1 if head else 0)
        style = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d1d1"))]
        if head:
            style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f3f3")))
        built.setStyle(TableStyle(style))
        return built

    facts = [
        ("PR ID", pr.purchase_number, "Raised Date", day(pr.purchase_raised_at)),
        ("Pre-Requisition ID", "-" if data["direct"] else pr.pr_number, "Required by", day(pr.required_by)),
        ("Requested by", pr.requester_name, "Department", pr.department_name or "-"),
        ("Company", pr.company_name or "-", "Requisition Type", data["purchase_type_label"] or "-"),
    ]
    if data["project"]:
        facts.append(("Project", f"{data['project']['project_code']} {data['project']['name']}", "Status",
                      STAGES.get(data["purchase_stage"], "-")))
    else:
        facts.append(("Status", STAGES.get(data["purchase_stage"], "-"), "", ""))

    lines = [[_p(h, bold) for h in ("S.No", "Product", "Specification", "Qty", "Tax %", "Price",
                                     "Amount", "Delivery Address")]]
    for number, item in enumerate(buying, start=1):
        lines.append([
            _p(number, norm),
            _p(item["product_name"], norm),
            _p(item["specification"] or "-", small),
            _p(f"{item['to_procure']:g} {item['uom'] or ''}", norm),
            _p(f"{item['tax_percent'] or 0:g}", norm),
            _p(_amount(item["est_unit_price"]), right),
            _p(_amount(item["est_total"]), right),
            _p("\n".join(p for p in (item["delivery_location"], item["delivery_address"]) if p) or "-", small),
        ])
    lines.append(["", _p("Estimated Total", bold), "", "", "", "", _p(_amount(pr.estimated_total), right), ""])

    story = [
        _p("Purchase Requisition", title),
        Spacer(1, 3 * mm),
        table([[_p(a, small), _p(b, norm), _p(c, small), _p(d, norm)] for a, b, c, d in facts], (35, 100, 35, 99)),
        Spacer(1, 5 * mm),
        table(lines, (13, 48, 52, 20, 13, 26, 28, 69), head=True),
    ]

    steps = [s for s in data["approvals"] if s["stage"] == "PURCHASE" and s["round"] == pr.approval_round]
    if steps:
        rows = [[_p(h, bold) for h in ("Approval Step", "Approver", "Decision", "Remarks")]]
        rows += [[_p(s["step_label"], norm), _p(s["decided_by_name"] or s["approver_label"], norm),
                  _p(s["decision"].title(), norm), _p(s["remarks"] or "-", small)] for s in steps]
        story += [Spacer(1, 5 * mm), table(rows, (55, 70, 30, 114), head=True)]

    out = BytesIO()
    SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=14 * mm, rightMargin=14 * mm,
                      topMargin=12 * mm, bottomMargin=12 * mm, title=pr.purchase_number).build(story)
    return out.getvalue()
