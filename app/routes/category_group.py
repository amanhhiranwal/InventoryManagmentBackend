from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database.dependencies import get_db
from app.middleware.permission_middleware import require_permission, require_super_admin
from app.schemas.category_group import CreateCategoryGroupRequest, UpdateCategoryGroupRequest
from app.services.category_group_service import CategoryGroupService

# Masters are maintained by the super admin; reads stay open to the
# permissions below because the sales forms use them for their dropdowns.
router = APIRouter(
    prefix="/category-groups",
    tags=["Category Groups"],
)


def _payload(cg) -> dict:
    return {
        "id": str(cg.id),
        "name": cg.name,
        "code": cg.code,
        # NULL (a group from before the ticks existed) reads as not ticked.
        "serial_not_required": bool(cg.serial_not_required),
        "ecp_not_required": bool(cg.ecp_not_required),
    }


@router.post("/")
def create_category_group(
    request: CreateCategoryGroupRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    cg = CategoryGroupService.create(request, db)
    return {
        "success": True,
        "message": "Category Group created successfully.",
        "data": _payload(cg),
    }

@router.get("/")
def get_category_groups(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("category_group.read"))
):
    cgs = CategoryGroupService.get_all(db)
    return {
        "success": True,
        "data": [_payload(cg) for cg in cgs],
    }

@router.put("/{cg_id}")
def update_category_group(
    cg_id: str,
    request: UpdateCategoryGroupRequest,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    cg = CategoryGroupService.update_flags(cg_id, request, db)
    return {
        "success": True,
        "message": "Category Group updated successfully.",
        "data": _payload(cg),
    }

@router.delete("/{cg_id}")
def delete_category_group(
    cg_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(require_super_admin)
):
    CategoryGroupService.delete(cg_id, db)
    return {
        "success": True,
        "message": "Category Group deleted successfully."
    }
