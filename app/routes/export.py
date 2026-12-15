"""Export Data: the whole of a sales list as an Excel file.

Each list has its own permission, given on Roles & Access. It is checked
exactly (require_granted), so reading a list never implies downloading it.
What goes into the file is decided by the same rules as the list itself.
"""

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.timezone import now_ist
from app.database.dependencies import get_db
from app.middleware.permission_middleware import require_granted
from app.services import export_service

router = APIRouter(prefix="/exports", tags=["Exports"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _file(name: str, content: bytes) -> Response:
    filename = f"{name}-{now_ist():%Y-%m-%d}.xlsx"
    return Response(content, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/leads")
def export_leads(db: Session = Depends(get_db), current_user=Depends(require_granted("lead.export"))):
    return _file("leads", export_service.leads(current_user, db))


@router.get("/opportunities")
def export_opportunities(db: Session = Depends(get_db), current_user=Depends(require_granted("opportunity.export"))):
    return _file("opportunities", export_service.opportunities(current_user, db))


@router.get("/proposals")
def export_proposals(db: Session = Depends(get_db), current_user=Depends(require_granted("quotation.export"))):
    return _file("proposals", export_service.proposals(current_user, db))


@router.get("/sales-orders")
def export_sales_orders(db: Session = Depends(get_db), current_user=Depends(require_granted("order.export"))):
    return _file("sales-orders", export_service.sales_orders(current_user, db))


@router.get("/pre-requisitions")
def export_pre_requisitions(db: Session = Depends(get_db), current_user=Depends(require_granted("requisition.export"))):
    return _file("pre-requisitions", export_service.pre_requisitions(current_user, db))


@router.get("/vendors")
def export_vendors(db: Session = Depends(get_db), current_user=Depends(require_granted("vendor.export"))):
    return _file("vendors", export_service.vendors(db))


@router.get("/purchase-orders")
def export_purchase_orders(db: Session = Depends(get_db), current_user=Depends(require_granted("purchase_order.export"))):
    return _file("purchase-orders", export_service.purchase_orders(current_user, db))
