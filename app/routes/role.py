from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.controllers.rbac_controller import RBACController
from app.controllers.role_controller import RoleController
from app.database.dependencies import get_db
from app.middleware.permission_middleware import require_permission, require_super_admin
from app.schemas.role import CreateRoleRequest

router = APIRouter(
    prefix="/roles",
    tags=["Roles"],
)


@router.post("/")
def create_role(
    request: CreateRoleRequest,
    db: Session = Depends(get_db),
    # Who may create a role is Roles & Access's own rule (POST /rbac/roles): the
    # super admin. "role.create" also lets a read-only holder through, through
    # ALIAS_MAP, which is not what creating a role should be.
    current_user=Depends(require_super_admin),
):

    return RoleController.create(
        request,
        db,
    )


@router.get("/")
def get_roles(
    db: Session = Depends(get_db),
    current_user=Depends(require_permission("role.read")),
):
    """The roles this person may see: every role for a super admin, otherwise
    only the roles below their own - the same answer as GET /rbac/roles, so the
    sales menu alias on role.read does not hand out every role and its id."""

    return {
        "success": True,
        "data": RBACController.get_roles(db, current_user),
    }
