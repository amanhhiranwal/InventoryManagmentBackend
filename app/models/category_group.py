import uuid

from sqlalchemy import Boolean, Column, DateTime, String, func
from sqlalchemy.dialects.postgresql import UUID

from app.database.base import Base


class CategoryGroup(Base):
    __tablename__ = "category_groups"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(100), nullable=False)
    code = Column(String(50), unique=True, nullable=False, index=True)
    #: Ticks on the Masters screen. When set, a product added under any
    #: type in this group can be saved without a serial number, or without
    #: an ECP rate. Unset (NULL, as an added column starts) means required,
    #: which is how every group behaved before these existed.
    serial_not_required = Column(Boolean, nullable=True, default=False)
    ecp_not_required = Column(Boolean, nullable=True, default=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
