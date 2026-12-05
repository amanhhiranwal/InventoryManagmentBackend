"""The tax invoice PDF, in the proforma invoice's Tally layout.

Same page, same goods table, same tax summary and bank details: drawn by
the PI's renderer, with the voucher grid of a tax invoice (e-way bill,
reference, dispatched through, motor vehicle number), the serials
production issued under each line, and no proposal terms.
"""

from io import BytesIO

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.services.proforma_invoice_pdf_service import BOLD, CELL_H, LEFT_W, M, _Document, _Page, _short_date


class _TaxInvoice(_Document):
    TITLE = "Tax Invoice"

    def __init__(self, page: _Page, invoice, profile: dict):
        super().__init__(page, invoice.data or {}, profile)
        self.invoice = invoice
        self.reference = invoice.invoice_number

    def eway_bill_no(self) -> str:
        return self.invoice.eway_bill_no or ""

    def _cells(self, ship: dict):
        inv = self.invoice
        return [
            (None, None),
            ("Dated", _short_date(inv.invoice_date.isoformat() if inv.invoice_date else None)),
            ("Delivery Note", ""),
            ("Mode/Terms of Payment", inv.mode_of_payment or ""),
            ("Reference No. & Date.", inv.reference or ""),
            ("Other References", inv.other_references or ""),
            ("Buyer's Order No.", inv.buyer_order_no or ""),
            ("Dated", _short_date(inv.buyer_order_date.isoformat() if inv.buyer_order_date else None)),
            ("Dispatch Doc No.", ""),
            ("Delivery Note Date", ""),
            ("Dispatched through", inv.dispatched_through or ""),
            ("Destination", inv.destination or ship.get("city") or ""),
            ("Bill of Lading/LR-RR No.", ""),
            ("Motor Vehicle No.", inv.vehicle_number or ""),
        ]

    def _head(self, top: float) -> float:
        bottom = super()._head(top)
        if self.invoice.terms_of_delivery:
            grid_h = (len(self._cells({})) // 2) * CELL_H
            self.page.text(M + LEFT_W + 1, top + grid_h + 7.2, self.invoice.terms_of_delivery[:90], 10.5, BOLD)
        return bottom

    def _item_extra(self, item: dict) -> list[str]:
        serials = [s for s in item.get("serials") or [] if s]
        return ["Serial No-", *serials] if serials else []

    def _terms(self) -> list[str]:
        # A tax invoice carries the declaration only, not the proposal terms.
        return []


class TaxInvoicePDFService:
    @staticmethod
    def filename(invoice) -> str:
        return f"Tax_Invoice_{invoice.invoice_number.replace('/', '-')}.pdf"

    @staticmethod
    def render(invoice, db=None) -> bytes:
        from app.services.proforma_invoice_service import ProformaInvoiceService

        buffer = BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        c.setTitle(TaxInvoicePDFService.filename(invoice)[:-4])
        _TaxInvoice(_Page(c), invoice, ProformaInvoiceService.company_profile(db)).draw()
        c.save()
        return buffer.getvalue()

