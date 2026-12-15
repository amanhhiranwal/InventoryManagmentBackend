"""Projects and Vendors have ticks of their own on Roles & Access.

  * Projects: project.read opens the page (and keeps it in the sidebar),
    project.manage adds, edits and removes. Holding procurement_masters.manage
    - the tick Departments, Product Categories and the PR matrix still share -
    no longer lets anyone change a project.
  * Vendors: vendor.bulk_upload is needed for Add From Excel, on top of
    vendor.manage; vendor.export for the whole list as Excel.
  * The release step (apply_release_setup.master_access) makes the four
    permissions and gives them, once, to roles that already held the tick they
    came out of, so nobody loses a page or an action; run again it does nothing.

A throwaway role, user and project are made and removed.

    docker exec -w /app -e SMTP_HOST= backend_app python /tmp/run_nomail.py test_master_ticks.py
"""

import sys
import uuid

from sqlalchemy import text

from app.database.postgres import SessionLocal
from seed_sales_team import api, login, rows

ADMIN = ("superadmin@mailinator.com", "password123")
PASSWORD = "Synergy@123"
TAG = uuid.uuid4().hex[:6]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def sidebar(token):
    tree = rows(api("get", "/menus/sidebar", token))
    return {child["title"] for item in tree for child in (item.get("children") or [])}


role_id, user_id, project_ids = None, None, []
try:
    admin = login(*ADMIN)

    # A role that holds the two old ticks, before the release step has run.
    perms = {p["permission_name"]: p["id"] for p in rows(api("get", "/rbac/permissions", admin, params={"size": 2000}))}
    r = api("post", "/rbac/roles", admin, json={"role_name": f"Master Ticks {TAG}", "description": "test role"})
    role_id = r.json().get("data", r.json())["id"]

    def give(name):
        r = api("post", f"/rbac/roles/{role_id}/permissions/{perms[name]}", admin)
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:120]}"

    def take(name):
        r = api("delete", f"/rbac/roles/{role_id}/permissions/{perms[name]}", admin)
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:120]}"

    for name in ("vendor.read", "vendor.manage", "procurement_masters.manage", "masters.menu"):
        give(name)

    company = rows(api("get", "/companies/", admin, params={"size": 5}))[0]["id"]
    email = f"mt.{TAG}@mailinator.com"
    r = api("post", "/users/", admin, json={
        "first_name": "Ticks", "last_name": TAG, "email": email, "password": PASSWORD, "phone_number": "9000000004",
        "employee_id": f"EMP-MT-{TAG}", "role_ids": [role_id], "company_ids": [company],
    })
    user_id = r.json().get("data", r.json())["id"]
    with SessionLocal() as db:
        db.execute(text("update users set must_change_password = false where id = :i"), {"i": user_id})
        db.commit()

    # ------------------------------------------------------------------
    print("\nThe release step")
    import apply_release_setup as release

    with SessionLocal() as db:
        db.execute(text("delete from app_setting where key = 'master_access_granted'"))
        db.commit()
        first = release.master_access(db)
        check("it adds the permissions and gives them out", "grant(s) made" in first, first)
        second = release.master_access(db)
        check("run again it does nothing", second == "already set up", second)
        release.menus(db)

    perms = {p["permission_name"]: p["id"] for p in rows(api("get", "/rbac/permissions", admin, params={"size": 2000}))}
    check("all four permissions exist", all(k in perms for k in ("project.read", "project.manage", "vendor.bulk_upload", "vendor.export")),
          str([k for k in ("project.read", "project.manage", "vendor.bulk_upload", "vendor.export") if k not in perms]))
    held = {(p.get("permission_name") or p.get("name")) for p in rows(api("get", f"/rbac/roles/{role_id}/permissions", admin))}
    check("the role that held the Masters tick was given the project ticks", {"project.read", "project.manage"} <= held, str(sorted(held)))
    check("and the one that could add vendors, the vendor ticks", {"vendor.bulk_upload", "vendor.export"} <= held, str(sorted(held)))

    # ------------------------------------------------------------------
    print("\nProjects")
    me = login(email, PASSWORD)
    check("Projects is in their sidebar", "Projects" in sidebar(me), str(sorted(sidebar(me))))
    r = api("post", "/projects", me, json={"name": f"Ticks Project {TAG}", "budget": 1000})
    check("with project.manage they add a project", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    pid = r.json()["data"]["id"] if r.status_code == 200 else None
    if pid:
        project_ids.append(pid)
    check("and change it", api("put", f"/projects/{pid}", me, json={"name": f"Ticks Project {TAG} 2", "budget": 2000}).status_code == 200)

    take("project.manage")
    me = login(email, PASSWORD)
    check("without it they cannot add one, though they still hold procurement_masters.manage",
          api("post", "/projects", me, json={"name": f"Ticks Project {TAG} B"}).status_code == 403)
    check("nor change one", api("put", f"/projects/{pid}", me, json={"name": "x"}).status_code == 403)
    check("nor remove one", api("delete", f"/projects/{pid}", me).status_code == 403)
    check("the list is still read for the forms that pick a project", api("get", "/projects", me).status_code == 200)
    check("and the page is still in the sidebar", "Projects" in sidebar(me))

    take("project.read")
    me = login(email, PASSWORD)
    check("without project.read Projects leaves the sidebar", "Projects" not in sidebar(me), str(sorted(sidebar(me))))
    check("while the other procurement masters stay", "Departments" in sidebar(me), str(sorted(sidebar(me))))
    check("a super admin is never stopped", api("put", f"/projects/{pid}", admin, json={"name": f"Ticks Project {TAG} 3"}).status_code == 200)

    # ------------------------------------------------------------------
    print("\nVendors")
    sheet = {"vendors": [{"name": f"Ticks Vendor {TAG}", "city": "Noida"}]}
    r = api("post", "/vendors/bulk", me, json=sheet)
    check("with vendor.bulk_upload they add from a sheet", r.status_code == 200 and r.json()["data"]["created"] == 1, f"{r.status_code} {r.text[:160]}")
    if r.status_code == 200:
        with SessionLocal() as db:
            ids = [row[0] for row in db.execute(text("select id from vendor where name = :n"), {"n": f"Ticks Vendor {TAG}"})]
            db.execute(text("delete from procurement_activity where entity_type = 'vendor' and entity_id = any(:i)"), {"i": ids or [-1]})
            db.execute(text("delete from vendor where id = any(:i)"), {"i": ids or [-1]})
            db.commit()
    r = api("get", "/exports/vendors", me)
    check("with vendor.export they download the list as Excel", r.status_code == 200 and r.headers.get("content-type") == XLSX, f"{r.status_code} {r.headers.get('content-type')}")
    check("and it holds the vendors", r.status_code == 200 and len(r.content) > 1000, str(len(r.content)))

    take("vendor.bulk_upload")
    take("vendor.export")
    me = login(email, PASSWORD)
    check("without vendor.bulk_upload a sheet is refused, though they hold vendor.manage",
          api("post", "/vendors/bulk", me, json=sheet).status_code == 403)
    check("without vendor.export the file is refused", api("get", "/exports/vendors", me).status_code == 403)
    check("they still add one vendor by hand", api("post", "/vendors", me, json={"name": f"Ticks Hand {TAG}"}).status_code == 200)
    with SessionLocal() as db:
        ids = [row[0] for row in db.execute(text("select id from vendor where name = :n"), {"n": f"Ticks Hand {TAG}"})]
        db.execute(text("delete from procurement_activity where entity_type = 'vendor' and entity_id = any(:i)"), {"i": ids or [-1]})
        db.execute(text("delete from vendor where id = any(:i)"), {"i": ids or [-1]})
        db.commit()
    check("and the vendor list still opens", api("get", "/vendors", me).status_code == 200)

    # ------------------------------------------------------------------
    print("\nThe old ticks are untouched")
    left = {(p.get("permission_name") or p.get("name")) for p in rows(api("get", f"/rbac/roles/{role_id}/permissions", admin))}
    check("unticked, the role holds none of the four, and keeps its old ticks",
          not ({"project.read", "project.manage", "vendor.bulk_upload", "vendor.export"} & left)
          and {"vendor.manage", "procurement_masters.manage"} <= left, str(sorted(left)))
except Exception as exc:  # noqa: BLE001 - reported, then cleaned up
    check("the run completes", False, repr(exc)[:300])
finally:
    print("\nClearing up")
    try:
        with SessionLocal() as db:
            db.execute(text("delete from project where id = any(:p)"), {"p": project_ids or [-1]})
            if user_id:
                for sql in (
                    "delete from user_roles where user_id = cast(:i as uuid)",
                    "delete from user_companies where user_id = cast(:i as uuid)",
                    "delete from users where id = cast(:i as uuid)",
                ):
                    db.execute(text(sql), {"i": user_id})
            db.commit()
        if role_id:
            admin = login(*ADMIN)
            print("   role removed:", api("delete", f"/rbac/roles/{role_id}", admin).status_code)
    except Exception as exc:  # noqa: BLE001
        print("   cleanup problem:", exc)
        failed.append("cleanup")

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
