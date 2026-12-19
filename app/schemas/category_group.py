from pydantic import BaseModel


class CreateCategoryGroupRequest(BaseModel):
    name: str
    code: str
    #: Products under this group's types need no serial number / no ECP rate.
    serial_not_required: bool = False
    ecp_not_required: bool = False


class UpdateCategoryGroupRequest(BaseModel):
    """The two ticks, which are all there is to edit on a group."""

    serial_not_required: bool
    ecp_not_required: bool
