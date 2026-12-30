"""What a person may do is read from their account on every request.

Before, a login token carried a copy of the person's permissions and their
super admin flag, and the copy was believed until the token ran out - so a tick
taken off a role, or a super admin made ordinary, kept working. Now:

  * RBACRepository.permission_names_for_user reads what the person's roles
    grant today, in one query;
  * get_current_user refreshes the super admin flag from the account, drops
    the token's list of permissions, and refuses a token that names nobody;
  * require_permission and require_granted read the database themselves - and
    a database error is an error, not "no permissions" and not "what the token
    said";
  * has_permission (procurement) reads the same lookup.

Runs on a throwaway in-memory database. The same behaviour over HTTP, with a
real token signed in before a tick was taken away, is in test_access_rules.py
section 4.

Run with:
    docker exec -w /app backend_app python test_permissions_live.py
"""

import sys
from unittest.mock import patch

from fastapi import HTTPException
from types import SimpleNamespace

import app.middleware.auth_middleware as auth
from app.middleware.permission_middleware import require_granted, require_permission, require_super_admin
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.repositories.rbac_repository import RBACRepository
from app.services.procurement.common import has_permission, permissions_of
from test_email_recipients import World

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


class _IdText(str):
    """A user id as the token carries it (text) that the in-memory database,
    stricter than Postgres about UUID columns, will also accept in a query."""

    @property
    def hex(self) -> str:
        return self.replace("-", "")


def give(world: World, role_name: str, *permission_names: str) -> dict[str, Permission]:
    role = world.db.query(Role).filter(Role.role_name == role_name).first()
    out = {}

    for name in permission_names:
        permission = world.db.query(Permission).filter(Permission.permission_name == name).first()

        if permission is None:
            permission = Permission(permission_name=name, module="test", description="x")
            world.db.add(permission)
            world.db.flush()

        world.db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        out[name] = permission

    world.db.commit()
    return out


def take_away(world: World, role_name: str, permission_name: str) -> None:
    role = world.db.query(Role).filter(Role.role_name == role_name).first()
    permission = world.db.query(Permission).filter(Permission.permission_name == permission_name).first()
    world.db.query(RolePermission).filter(
        RolePermission.role_id == role.id, RolePermission.permission_id == permission.id
    ).delete()
    world.db.commit()


def actor(world: World, key: str, **claims) -> dict:
    """What a request carries once the token is unpacked: it may claim anything."""

    return {"user_id": world.id_of(key), "is_super_admin": key == "admin", **claims}


def allowed(dep, world: World, key: str, **claims):
    try:
        return isinstance(dep(current_user=actor(world, key, **claims), db=world.db), dict)
    except HTTPException as refusal:
        return refusal.status_code


def the_lookup() -> None:
    banner("1. permission_names_for_user: what the roles grant today")

    world = World()
    names = RBACRepository.permission_names_for_user
    check("nothing is granted until a role is given something", names(world.db, world.id_of("zonal")) == set())

    give(world, "Zonal Head", "order.write", "report.read")
    check("a role's permissions are the person's", names(world.db, world.id_of("zonal")) == {"order.write", "report.read"})
    check("and only that role's holders have them", names(world.db, world.id_of("am")) == set())

    # A person with two roles gets both.
    zonal = world.users["zonal"]
    accounts_role = world.db.query(Role).filter(Role.role_name == "Accounts").first()
    zonal.roles = [*zonal.roles, accounts_role]
    world.db.commit()
    give(world, "Accounts", "invoice.verify", "order.write")
    check("two roles: the union, each permission once",
          names(world.db, world.id_of("zonal")) == {"order.write", "report.read", "invoice.verify"}, str(names(world.db, world.id_of("zonal"))))

    take_away(world, "Zonal Head", "order.write")
    check("taking a tick off one role does not take it from another role that gives it",
          "order.write" in names(world.db, world.id_of("zonal")))
    take_away(world, "Accounts", "order.write")
    check("taking it from the last role that gives it removes it at once", "order.write" not in names(world.db, world.id_of("zonal")))

    check("somebody with no account holds nothing", names(world.db, _IdText("11111111-1111-1111-1111-111111111111")) == set())
    check("and nobody at all holds nothing", names(world.db, None) == set())


def the_permission_check() -> None:
    banner("2. require_permission and require_granted ignore what the token claims")

    world = World()
    give(world, "Zonal Head", "order.write")
    needs_order = require_permission("order.write")
    needs_report = require_permission("report.read")

    check("granted in the database: allowed", allowed(needs_order, world, "zonal") is True)
    check("not granted, though the token lists it: refused",
          allowed(needs_report, world, "zonal", permissions=["report.read", "order.write"]) == 403)

    take_away(world, "Zonal Head", "order.write")
    check("taken away: refused on the next request, token or not",
          allowed(needs_order, world, "zonal", permissions=["order.write"]) == 403)

    give(world, "Zonal Head", "report.read")
    check("given today: allowed with a token that does not list it", allowed(needs_report, world, "zonal", permissions=[]) is True)

    check("a super admin passes whatever the database holds", allowed(needs_report, world, "admin") is True)
    check("nobody signed in is refused, not waved through", allowed(needs_report, world, "am") == 403)

    # The alias map still lets the sales menu stand in for an ordinary check ...
    give(world, "Area Manager", "sales.menu")
    check("require_permission still accepts the sales menu where the alias map says so", allowed(require_permission("order.read"), world, "am") is True)
    # ... but never for require_granted, which is the exact tick.
    check("require_granted does not", allowed(require_granted("order.read"), world, "am") == 403)
    give(world, "Area Manager", "order.read")
    check("require_granted accepts the exact tick", allowed(require_granted("order.read"), world, "am") is True)
    take_away(world, "Area Manager", "order.read")
    check("and stops the moment it is taken away", allowed(require_granted("order.read"), world, "am") == 403)

    def broken(db, user_id):
        raise RuntimeError("the database is down")

    for label, dep in (("require_permission", needs_report), ("require_granted", require_granted("report.read"))):
        with patch.object(RBACRepository, "permission_names_for_user", staticmethod(broken)):
            try:
                outcome = dep(current_user=actor(world, "zonal"), db=world.db)
            except RuntimeError:
                outcome = "error"
            except HTTPException as refusal:
                outcome = refusal.status_code

        check(f"{label}: a database error is an error - not a refusal, and not 'allowed'", outcome == "error", str(outcome))


def the_token() -> None:
    banner("3. get_current_user: the account, not the token")

    world = World()

    def request():
        return SimpleNamespace(url=SimpleNamespace(path="/orders"))

    def unpack(key_or_payload, **claims):
        payload = key_or_payload if isinstance(key_or_payload, dict) else {"user_id": _IdText(str(world.id_of(key_or_payload))), **claims}

        with patch.object(auth.JWTService, "verify_token", staticmethod(lambda token: dict(payload))):
            try:
                return auth.get_current_user(request=request(), credentials=SimpleNamespace(credentials="t"), db=world.db)
            except HTTPException as refusal:
                return refusal.status_code

    got = unpack("am", is_super_admin=True, permissions=["order.write"])
    check("a token that says super admin is not believed for an account that is not", isinstance(got, dict) and got["is_super_admin"] is False, str(got))
    check("and its list of permissions is not carried on", isinstance(got, dict) and "permissions" not in got, str(got))

    got = unpack("admin", is_super_admin=False)
    check("a token that says it is not, for an account that is: it is", isinstance(got, dict) and got["is_super_admin"] is True, str(got))

    check("a token that names nobody is refused", unpack({"is_super_admin": True, "permissions": ["x"]}) == 401)
    check("a token for an account that does not exist is refused", unpack({"user_id": _IdText("22222222-2222-2222-2222-222222222222")}) == 401)

    world.users["am"].is_active = False
    world.db.commit()
    check("a deactivated account is refused", unpack("am") == 401)

    world.users["zonal"].session_version = 3
    world.db.commit()
    check("a token from before the account's sessions were ended is refused", unpack("zonal", sv=2) == 401)
    check("one from after is not", isinstance(unpack("zonal", sv=3), dict))

    # The "super admin only" routes take the flag get_current_user decided.
    try:
        require_super_admin(current_user={"user_id": "x", "is_super_admin": False})
        refused = False
    except HTTPException as refusal:
        refused = refusal.status_code == 403
    check("an ordinary user is refused by require_super_admin", refused)


def the_procurement_lookup() -> None:
    banner("4. has_permission (procurement) reads the same lookup")

    world = World()
    give(world, "Accounts", "purchase_order.manage")
    user = actor(world, "accounts", permissions=["procurement.manage"])

    check("what the roles grant counts", has_permission(user, "purchase_order.manage", world.db))
    check("what only the token claims does not", not has_permission(user, "procurement.manage", world.db))
    check("a caller the database does not know holds nothing, whatever it says",
          permissions_of({"user_id": _IdText("33333333-3333-3333-3333-333333333333"), "permissions": ["procurement.manage"]}, world.db) == set())

    take_away(world, "Accounts", "purchase_order.manage")
    check("taken away: gone on the next call", not has_permission(user, "purchase_order.manage", world.db))
    check("a super admin has everything", has_permission(actor(world, "admin"), "anything.at.all", world.db))


def main() -> int:
    the_lookup()
    the_permission_check()
    the_token()
    the_procurement_lookup()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All permission checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
