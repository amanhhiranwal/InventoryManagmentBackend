"""What anyone may fetch under /uploads, without signing in.

Profile photos and company logos are shown as plain images, and an image
request carries no sign-in, so those two folders are open. Nothing else
under uploads/ is served here - above all not attachments (Aadhaar, PAN,
cheques, purchase orders), which are read through /api/v1/attachments/{key},
where the reader is signed in and checked against the record.

The list is of what is open, not of what is closed, so a folder added later
stays private until somebody adds it here.
"""

import os

from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

PUBLIC_FOLDERS = ("avatars", "company_logos")


class PublicUploads(StaticFiles):
    """The /uploads mount of every app that has one."""

    async def get_response(self, path, scope):
        # ``path`` has its "." and ".." resolved already, so this sees the
        # folder that would really be read.
        if path.split(os.sep)[0] not in PUBLIC_FOLDERS:
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)
