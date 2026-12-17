"""What /uploads hands out to somebody who has not signed in.

Attachments carry Aadhaar and PAN cards, cancelled cheques and purchase
orders, and were reachable at /uploads/attachments/{key} with no sign-in at
all. This checks, on both apps that mount /uploads, that:

  * an attachment is not served there, however the path is written;
  * profile photos and company logos still are - pages show them as images;
  * nothing else under uploads/ is;
  * the attachment route still refuses an unsigned request, and still hands
    the file to somebody signed in who may read it.

It needs no database: each app is started on a spare port, and the signed-in
reader is a super admin put in place of the sign-in check. Who may read which
file is test_attachments.py.

    docker exec -w /app backend_app python test_public_uploads.py
"""

import http.client
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import uvicorn

from app.main import app as backend
from app.middleware.auth_middleware import get_current_user
from app.services.attachment_store import ATTACHMENT_DIR
from services.auth_service.main import app as auth_service

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def serve(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server, server.servers[0].sockets[0].getsockname()[1]
        time.sleep(0.1)
    raise RuntimeError("the app did not start")


def get(port, path):
    """The path goes as written: nothing tidies its ".." on the way."""

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request("GET", path)
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response.status, body


UPLOADS = ATTACHMENT_DIR.parent
TAG = uuid.uuid4().hex[:8]
KEY = f"{uuid.uuid4().hex}.pdf"
CONTENT = f"%PDF-1.4 private {TAG}".encode()

attachment = ATTACHMENT_DIR / KEY
photo = UPLOADS / "avatars" / f"test-{TAG}.png"
logo = UPLOADS / "company_logos" / f"test-{TAG}.png"
loose = UPLOADS / f"test-{TAG}.txt"
other = UPLOADS / f"test-{TAG}" / "file.txt"
servers = []

try:
    for path, content in ((attachment, CONTENT), (photo, b"photo"), (logo, b"logo"), (loose, b"loose"), (other, b"other")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    for label, app in (("backend", backend), ("auth service", auth_service)):
        print(f"\nThe {label}, not signed in")
        server, port = serve(app)
        servers.append(server)

        for how, path in [
            ("asked for plainly", f"/uploads/attachments/{KEY}"),
            ("through the photos folder", f"/uploads/avatars/../attachments/{KEY}"),
            ("with the dots encoded", f"/uploads/avatars/%2e%2e/attachments/{KEY}"),
            ("with the slash encoded", f"/uploads/company_logos/..%2Fattachments/{KEY}"),
            ("with a doubled slash", f"/uploads//attachments/{KEY}"),
            ("with capitals", f"/uploads/Attachments/{KEY}"),
        ]:
            status, body = get(port, path)
            check(f"{label}: an attachment is not served, {how}", status == 404 and CONTENT not in body, f"{status}")

        for what, file in (("a profile photo", photo), ("a company logo", logo)):
            status, body = get(port, f"/uploads/{file.parent.name}/{file.name}")
            check(f"{label}: {what} still is", status == 200 and body == file.read_bytes(), f"{status}")

        for what, path in (("a loose file", f"/uploads/{loose.name}"), ("another folder", f"/uploads/{other.parent.name}/{other.name}")):
            status, _ = get(port, path)
            check(f"{label}: {what} is not", status == 404, f"{status}")

    print("\nThe attachment route")
    port = servers[0].servers[0].sockets[0].getsockname()[1]
    status, body = get(port, f"/api/v1/attachments/{KEY}")
    check("unsigned, it is refused", status in (401, 403) and CONTENT not in body, f"{status}")

    backend.dependency_overrides[get_current_user] = lambda: {"is_super_admin": True, "user_id": None}
    status, body = get(port, f"/api/v1/attachments/{KEY}")
    check("signed in and allowed, the file comes back", status == 200 and body == CONTENT, f"{status}")
finally:
    backend.dependency_overrides.pop(get_current_user, None)
    for server in servers:
        server.should_exit = True
    for path in (attachment, photo, logo, loose):
        path.unlink(missing_ok=True)
    shutil.rmtree(other.parent, ignore_errors=True)

print(f"\n{len(passed)} passed, {len(failed)} failed")
for name in failed:
    print("  failed:", name)
sys.exit(1 if failed else 0)
