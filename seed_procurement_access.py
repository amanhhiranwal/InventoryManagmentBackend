"""Set up who may issue from stock and who approves purchase orders.

Run on the server (safe to run again: it only adds what is missing and
prints every change it makes):

    docker exec -w /app backend_app python seed_procurement_access.py
    docker exec -w /app backend_app python seed_procurement_access.py --dry-run

What it sets, as agreed for the procurement flow:

* Procurement and Procurement Head may ask the store to issue a
  requisitioned item from stock (department_issue.create).
* Production (the Production Tech Head role) and Inventory approve those
  issues as the store
  (department_issue.approve), with stock.read so they can open the Stock
  page where the issues wait.
* Everyone holding those four roles gets the stores of the companies they
  belong to, since an issue is raised against a store they can see.
* A PO's approval starts with the reporting manager of the procurement
  person who raised it, then the head of their department: Sanskar Negi
  works in Purchase, headed by Mohd. Kalamuddin Khan; the demo buyer
  reports to the demo procurement head, who reports to the demo founder.

A person or role it cannot find is reported and skipped, never invented.
"""

import sys
import uuid

from sqlalchemy import text

from app.database.postgres import SessionLocal

DRY_RUN = "--dry-run" in sys.argv

ROLE_PERMISSIONS = {
    "Procurement": ["department_issue.create"],
    "Procurement Head": ["department_issue.create"],
    "Production Tech Head": ["department_issue.approve", "stock.read"],
    "Inventory": ["department_issue.approve", "stock.read"],
}

#: Who works in which department, and who heads it (by email).
DEPARTMENTS = {
    "Purchase": {"head": "kalam@synergy-global.io", "members": ["sanskar.negi@mailinator.com"]},
}

#: person -> their reporting manager (by email). Demo only: real people's
#: managers are already set in Users.
REPORTS_TO = {
    "demo.buyer@mailinator.com": "demo.proc.head@mailinator.com",
    "demo.proc.head@mailinator.com": "demo.founder@mailinator.com",
}


def main() -> int:
    session = SessionLocal()
    changes: list[str] = []
    problems: list[str] = []

    def one(sql, **params):
        return session.execute(text(sql), params).first()

    def run(sql, **params):
        session.execute(text(sql), params)

    try:
        # 1. Permissions on the roles.
        for role_name, permissions in ROLE_PERMISSIONS.items():
            role = one("select id from roles where role_name = :n", n=role_name)
            if role is None:
                problems.append(f"No role named {role_name}: its permissions were not set.")
                continue
            for name in permissions:
                permission = one("select id from permissions where permission_name = :p", p=name)
                if permission is None:
                    problems.append(f"No permission {name}: start the backend once so it is registered.")
                    continue
                held = one("select 1 from role_permissions where role_id = :r and permission_id = :p",
                           r=role.id, p=permission.id)
                if held is None:
                    run("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) "
                        "values (:i, :r, :p, now(), now())", i=str(uuid.uuid4()), r=role.id, p=permission.id)
                    changes.append(f"{role_name}: given {name}")

        # 2. Stores of their companies for everyone in those roles.
        people = session.execute(text(
            "select distinct u.id, u.email from users u join user_roles ur on ur.user_id = u.id "
            "join roles r on r.id = ur.role_id where r.role_name = any(:roles) and u.is_active"
        ), {"roles": list(ROLE_PERMISSIONS)}).all()
        for person in people:
            stores = session.execute(text(
                "select l.id, l.location_name from locations l join user_companies uc on uc.company_id = l.company_id "
                "where uc.user_id = :u and l.location_type = 'WAREHOUSE' and coalesce(l.is_active, true)"
            ), {"u": person.id}).all()
            if not stores:
                problems.append(f"{person.email} belongs to no company with a store: no warehouse given.")
            for store in stores:
                if one("select 1 from user_warehouses where user_id = :u and warehouse_id = :w",
                       u=person.id, w=store.id) is None:
                    run("insert into user_warehouses (id, user_id, warehouse_id, created_at, updated_at) "
                        "values (:i, :u, :w, now(), now())", i=str(uuid.uuid4()), u=person.id, w=store.id)
                    changes.append(f"{person.email}: given {store.location_name}")

        # 3. Departments and their heads.
        for department_name, plan in DEPARTMENTS.items():
            department = one("select id, head_user_id from department where name = :n", n=department_name)
            if department is None:
                problems.append(f"No department named {department_name}.")
                continue
            head = one("select id from users where email = :e and is_active", e=plan["head"])
            if head is None:
                problems.append(f"No active user {plan['head']} to head {department_name}.")
            elif str(department.head_user_id or "") != str(head.id):
                run("update department set head_user_id = :h where id = :d", h=head.id, d=department.id)
                changes.append(f"{department_name}: headed by {plan['head']}")
            for email in plan["members"]:
                member = one("select id, department_id from users where email = :e", e=email)
                if member is None:
                    problems.append(f"No user {email} to put in {department_name}.")
                elif member.department_id != department.id:
                    run("update users set department_id = :d where id = :u", d=department.id, u=member.id)
                    changes.append(f"{email}: now in {department_name}")

        # 4. Reporting managers.
        for email, manager_email in REPORTS_TO.items():
            person = one("select id, reports_to_id from users where email = :e", e=email)
            manager = one("select id from users where email = :e and is_active", e=manager_email)
            if person is None or manager is None:
                problems.append(f"Could not set {email} to report to {manager_email}: one of them is missing.")
                continue
            if str(person.reports_to_id or "") != str(manager.id):
                run("update users set reports_to_id = :m where id = :u", m=manager.id, u=person.id)
                changes.append(f"{email}: reports to {manager_email}")

        if DRY_RUN:
            session.rollback()
        else:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    print(("Would change:" if DRY_RUN else "Changed:") if changes else "Nothing to change.")
    for line in changes:
        print(f"  + {line}")
    for line in problems:
        print(f"  ! {line}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
