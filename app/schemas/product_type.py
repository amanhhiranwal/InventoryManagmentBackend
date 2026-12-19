from typing import List, Optional

from pydantic import BaseModel


class CreateProductTypeRequest(BaseModel):
    name: str
    code: str
    category: str
    description: Optional[str] = None
    #: The companies this type is for. Left out on an edit: kept as is.
    company_ids: Optional[List[str]] = None
    #: Products of this type can be added without a serial number / an ECP
    #: rate. Left out on an edit: kept as is; left out on create: required.
    serial_not_required: Optional[bool] = None
    ecp_not_required: Optional[bool] = None
