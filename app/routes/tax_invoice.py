"""Tax invoices and their e-way bills.

Accounts raise them; logistics and the order's sales line may read and
download them. Every rule is checked in the services."""

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.middleware.auth_middleware import get_current_user
from app.models.tax_invoice import TaxInvoice
from app.services import eway_bill_service, tax_invoice_service
from app.services.eway_bill_pdf_service import EwayBillPDFService
from app.services.tax_invoice_pdf_service import TaxInvoicePDFService

router = APIRouter(prefix="/tax-invoices", tags=["Tax Invoices"])
Body = dict[str, Any]


def _ok(data, message: str | None = None) -> dict:
    return {"success": True, "message": message, "data": data}


def _invoice(invoice_id: int, current_user: dict, db: Session) -> TaxInvoice:
    invoice = db.query(TaxInvoice).filter(TaxInvoice.id == invoice_id).first()
    if invoice is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Tax invoice not found.")
    tax_invoice_service.assert_can_see(tax_invoice_service._order(invoice.sales_order_id, db), current_user, db)
    return invoice


@router.get("/eway-settings")
def eway_settings(current_user=Depends(get_current_user)):
    """Whether e-way bills can be generated from here, and the transport modes."""
    return _ok(eway_bill_service.settings())


@router.get("/orders/{order_id}/form")
def invoice_form(order_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """The tax invoice form, filled from the latest proforma invoice; or the invoice once raised."""
    return _ok(tax_invoice_service.prefill(order_id, current_user, db))


@router.post("/orders/{order_id}")
def generate_invoice(order_id: int, payload: Body, db: Session = Depends(get_db),
                     current_user=Depends(get_current_user)):
    invoice = tax_invoice_service.generate(order_id, payload, current_user, db)
    return _ok(tax_invoice_service.serialize(invoice), f"Tax invoice {invoice.invoice_number} generated.")


@router.get("/orders/{order_id}")
def order_invoice(order_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    return _ok(tax_invoice_service.serialize(tax_invoice_service.for_order(order_id, current_user, db)))


@router.get("/{invoice_id}/pdf")
def invoice_pdf(invoice_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    invoice = _invoice(invoice_id, current_user, db)
    return Response(
        content=TaxInvoicePDFService.render(invoice, db), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{TaxInvoicePDFService.filename(invoice)}"'},
    )


@router.post("/{invoice_id}/eway-bill")
def generate_eway_bill(invoice_id: int, payload: Body, db: Session = Depends(get_db),
                       current_user=Depends(get_current_user)):
    """Generate the e-way bill through the official API."""
    invoice = eway_bill_service.generate(invoice_id, payload, current_user, db)
    return _ok(tax_invoice_service.serialize(invoice), f"E-way bill {invoice.eway_bill_no} generated.")


@router.put("/{invoice_id}/eway-bill")
def record_eway_bill(invoice_id: int, payload: Body, db: Session = Depends(get_db),
                     current_user=Depends(get_current_user)):
    """An e-way bill made on the portal, entered here."""
    invoice = eway_bill_service.record_manual(invoice_id, payload, current_user, db)
    return _ok(tax_invoice_service.serialize(invoice), f"E-way bill {invoice.eway_bill_no} recorded.")


@router.get("/{invoice_id}/eway-bill/pdf")
def eway_bill_pdf(invoice_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    invoice = _invoice(invoice_id, current_user, db)
    if not invoice.eway_bill_no:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"{invoice.invoice_number} has no e-way bill yet.")
    return Response(
        content=EwayBillPDFService.render(invoice, db), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{EwayBillPDFService.filename(invoice)}"'},
    )
