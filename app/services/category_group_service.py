from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.category_group import CategoryGroup
from app.schemas.category_group import (
    CreateCategoryGroupRequest,
    UpdateCategoryGroupRequest,
)


class CategoryGroupService:
    @staticmethod
    def create(request: CreateCategoryGroupRequest, db: Session) -> CategoryGroup:
        code_upper = request.code.upper().strip()
        
        # Check duplicate code
        exists = db.query(CategoryGroup).filter(CategoryGroup.code == code_upper).first()
        if exists:
            raise HTTPException(status_code=400, detail=f"Category group code '{request.code}' already exists.")

        # Check duplicate name. A product type names its group by name, and
        # the Inventory form's "serial/ECP not needed" ticks are found that
        # way, so two groups with one name would give a type whichever
        # group's tick was read last. Case and stray spaces do not make a
        # different name.
        name = request.name.strip()
        same_name = (
            db.query(CategoryGroup)
            .filter(func.lower(func.trim(CategoryGroup.name)) == name.lower())
            .first()
        )
        if same_name:
            raise HTTPException(
                status_code=400,
                detail=f"A category group named '{same_name.name}' already exists.",
            )

        cg = CategoryGroup(
            name=name,
            code=code_upper,
            serial_not_required=bool(request.serial_not_required),
            ecp_not_required=bool(request.ecp_not_required),
        )
        db.add(cg)
        db.commit()
        db.refresh(cg)
        return cg

    @staticmethod
    def update_flags(cg_id: str, request: UpdateCategoryGroupRequest, db: Session) -> CategoryGroup:
        """Set the two ticks on a group. Nothing else about a group is editable."""

        try:
            uuid_obj = UUID(cg_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Category Group UUID format.")

        cg = db.query(CategoryGroup).filter(CategoryGroup.id == uuid_obj).first()
        if not cg:
            raise HTTPException(status_code=404, detail="Category Group not found.")

        cg.serial_not_required = request.serial_not_required
        cg.ecp_not_required = request.ecp_not_required
        db.commit()
        db.refresh(cg)
        return cg

    @staticmethod
    def seed_default_category_groups(db: Session):
        if db.query(CategoryGroup).count() > 0:
            return
        defaults = [
            {"name": "Hardware Solutions", "code": "HARDWARE"},
            {"name": "Consumer Electronics", "code": "ELECTRONICS"},
            {"name": "Software & Licenses", "code": "SOFTWARE"},
            {"name": "Office Infrastructure", "code": "INFRASTRUCTURE"},
            {"name": "General", "code": "GENERAL"},
        ]
        for d in defaults:
            db.add(CategoryGroup(name=d["name"], code=d["code"]))
        db.commit()

    @staticmethod
    def get_all(db: Session) -> list[CategoryGroup]:
        CategoryGroupService.seed_default_category_groups(db)
        return db.query(CategoryGroup).order_by(CategoryGroup.created_at.desc()).all()

    @staticmethod
    def delete(cg_id: str, db: Session) -> None:
        try:
            uuid_obj = UUID(cg_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Category Group UUID format.")

        cg = db.query(CategoryGroup).filter(CategoryGroup.id == uuid_obj).first()
        if not cg:
            raise HTTPException(status_code=404, detail="Category Group not found.")
        
        db.delete(cg)
        db.commit()
