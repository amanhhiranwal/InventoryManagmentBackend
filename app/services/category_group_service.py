from uuid import UUID

from fastapi import HTTPException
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

        cg = CategoryGroup(
            name=request.name.strip(),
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
