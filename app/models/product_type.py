import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID

from app.database.base import Base


class ProductType(Base):
    __tablename__ = "product_types"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    code = Column(String(50), unique=True, nullable=False, index=True)
    category = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class ProductTypeCompany(Base):
    """Which companies a product type is for (Masters > Product Type): one,
    several or none. The New Lead categories of a company are the types
    given to it here, plus the types its products already are."""

    __tablename__ = "product_type_companies"
    __table_args__ = (UniqueConstraint("product_type_id", "company_id", name="uq_product_type_company"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_type_id = Column(
        UUID(as_uuid=True), ForeignKey("product_types.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_id = Column(UUID(as_uuid=True), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
