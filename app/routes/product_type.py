from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.middleware.permission_middleware import require_permission, require_super_admin
from app.schemas.product_type import CreateProductTypeRequest
from app.services.product_type_service import ProductTypeService

# Masters are maintained by the super admin; reads stay open to the
# permissions below because the sales forms use them for their dropdowns.
router = APIRouter(
    prefix="/product-types",
    tags=["Product Types"],
)

def _companies(pt, db) -> dict:
    """The companies a product type is for, as the screen shows them."""

    links = ProductTypeService.companies_of([pt.id], db).get(pt.id, [])
    return {"company_ids": [cid for cid, _ in links], "company_names": [name for _, name in links]}


def _flags(pt, db) -> dict:
    """The type's own ticks and what the Inventory form acts on."""

    return ProductTypeService.flags_of([pt], db)[pt.id]


@router.post("/")
def create_product_type(
    request: CreateProductTypeRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    pt = ProductTypeService.create(request, db)
    return {
        "success": True,
        "message": "Product Type created successfully.",
        "data": {
            "id": str(pt.id),
            "name": pt.name,
            "code": pt.code,
            "category": pt.category,
            "description": pt.description,
            **_companies(pt, db),
            **_flags(pt, db),
        }
    }

@router.get("/")
def get_product_types(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("product_type.read"))
):
    pts = ProductTypeService.get_all(db)
    companies = ProductTypeService.companies_of([pt.id for pt in pts], db)
    flags = ProductTypeService.flags_of(pts, db)
    return {
        "success": True,
        "data": [
            {
                "id": str(pt.id),
                "name": pt.name,
                "code": pt.code,
                "category": pt.category,
                "description": pt.description,
                "company_ids": [cid for cid, _ in companies.get(pt.id, [])],
                "company_names": [name for _, name in companies.get(pt.id, [])],
                **flags[pt.id],
            }
            for pt in pts
        ]
    }

@router.put("/{pt_id}")
def update_product_type(
    pt_id: str,
    request: CreateProductTypeRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    pt = ProductTypeService.update(pt_id, request, db)
    return {
        "success": True,
        "message": "Product Type updated successfully.",
        "data": {
            "id": str(pt.id),
            "name": pt.name,
            "code": pt.code,
            "category": pt.category,
            "description": pt.description,
            **_companies(pt, db),
            **_flags(pt, db),
        }
    }

@router.delete("/{pt_id}")
def delete_product_type(
    pt_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    ProductTypeService.delete(pt_id, db)
    return {
        "success": True,
        "message": "Product Type deleted successfully."
    }
