from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.category_group import CategoryGroup
from app.models.company import Company
from app.models.product_type import ProductType, ProductTypeCompany
from app.schemas.product_type import CreateProductTypeRequest


class ProductTypeService:
    @staticmethod
    def create(request: CreateProductTypeRequest, db: Session) -> ProductType:
        code_upper = request.code.upper().strip()
        
        # Check duplicate code
        exists = db.query(ProductType).filter(ProductType.code == code_upper).first()
        if exists:
            raise HTTPException(status_code=400, detail=f"Product type code '{request.code}' already exists.")

        pt = ProductType(
            name=request.name.strip(),
            code=code_upper,
            category=request.category.strip(),
            description=request.description.strip() if request.description else None,
            serial_not_required=bool(request.serial_not_required),
            ecp_not_required=bool(request.ecp_not_required),
        )
        db.add(pt)
        db.flush()
        ProductTypeService._set_companies(pt, request.company_ids, db)
        db.commit()
        db.refresh(pt)
        return pt

    @staticmethod
    def _set_companies(pt: ProductType, company_ids: list[str] | None, db: Session) -> None:
        """Give the type exactly these companies; None leaves them as they are."""

        if company_ids is None:
            return
        wanted = set()
        for raw in company_ids:
            try:
                wanted.add(UUID(str(raw)))
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid company.")
        if wanted:
            found = {cid for (cid,) in db.query(Company.id).filter(Company.id.in_(wanted)).all()}
            if found != wanted:
                raise HTTPException(status_code=404, detail="Company not found.")
        current = {
            link.company_id: link
            for link in db.query(ProductTypeCompany).filter(ProductTypeCompany.product_type_id == pt.id).all()
        }
        for cid, link in current.items():
            if cid not in wanted:
                db.delete(link)
        for cid in wanted - set(current):
            db.add(ProductTypeCompany(product_type_id=pt.id, company_id=cid))

    @staticmethod
    def flags_of(types: list, db: Session) -> dict:
        """{type id: the ticks, as the screens need them}.

        ``serial_not_required`` and ``ecp_not_required`` are the type's own
        ticks, for the Masters form. ``serial_optional`` and ``ecp_optional``
        are what the Inventory form acts on: the type's tick, or its
        category group's (matched by name, which is how a type names its
        group). NULL - a row from before the ticks - reads as not ticked.
        """

        groups = {
            str(g.name or "").strip().lower(): g
            for g in db.query(CategoryGroup).all()
        }

        out = {}
        for pt in types:
            group = groups.get(str(pt.category or "").strip().lower())
            out[pt.id] = {
                "serial_not_required": bool(pt.serial_not_required),
                "ecp_not_required": bool(pt.ecp_not_required),
                "serial_optional": bool(pt.serial_not_required) or bool(group and group.serial_not_required),
                "ecp_optional": bool(pt.ecp_not_required) or bool(group and group.ecp_not_required),
            }
        return out

    @staticmethod
    def companies_of(type_ids: list, db: Session) -> dict:
        """{type id: [(company id, name), ...]} for the list screen."""

        rows = (
            db.query(ProductTypeCompany.product_type_id, Company.id, Company.company_name)
            .join(Company, Company.id == ProductTypeCompany.company_id)
            .filter(ProductTypeCompany.product_type_id.in_(type_ids or [None]))
            .order_by(Company.company_name)
            .all()
        )
        out: dict = {}
        for type_id, cid, name in rows:
            out.setdefault(type_id, []).append((str(cid), name))
        return out

    @staticmethod
    def get_all(db: Session) -> list[ProductType]:
        return db.query(ProductType).order_by(ProductType.created_at.desc()).all()

    @staticmethod
    def update(pt_id: str, request: CreateProductTypeRequest, db: Session) -> ProductType:
        try:
            uuid_obj = UUID(pt_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Product Type UUID format.")

        pt = db.query(ProductType).filter(ProductType.id == uuid_obj).first()
        if not pt:
            raise HTTPException(status_code=404, detail="Product Type not found.")

        code_upper = request.code.upper().strip()
        
        # Check duplicate code excluding this product type
        exists = db.query(ProductType).filter(ProductType.code == code_upper, ProductType.id != uuid_obj).first()
        if exists:
            raise HTTPException(status_code=400, detail=f"Product type code '{request.code}' already exists.")

        pt.name = request.name.strip()
        pt.code = code_upper
        pt.category = request.category.strip()
        pt.description = request.description.strip() if request.description else None
        # Left out of the request: the ticks stay as they are.
        if request.serial_not_required is not None:
            pt.serial_not_required = request.serial_not_required
        if request.ecp_not_required is not None:
            pt.ecp_not_required = request.ecp_not_required
        ProductTypeService._set_companies(pt, request.company_ids, db)

        db.commit()
        db.refresh(pt)
        return pt

    @staticmethod
    def delete(pt_id: str, db: Session) -> None:
        try:
            uuid_obj = UUID(pt_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Product Type UUID format.")

        pt = db.query(ProductType).filter(ProductType.id == uuid_obj).first()
        if not pt:
            raise HTTPException(status_code=404, detail="Product Type not found.")
        
        db.delete(pt)
        db.commit()
