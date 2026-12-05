import os
import sys

# Add app to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from uuid import uuid4

from app.database.base import Base
from app.database.postgres import SessionLocal, engine
from app.models.category_group import CategoryGroup
from app.models.company import Company
from app.models.customer_type import CustomerType
from app.models.lead import Lead
from app.models.location import Location
from app.models.password_reset_token import PasswordResetToken
from app.models.permission import Permission
from app.models.product_type import ProductType
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.user import User
from app.models.user_company import UserCompany
from app.models.user_role import UserRole
from app.models.workflow import Workflow
from app.services.password_service import PasswordService


def sync_db_and_seed():
    print("--- 1. Syncing Database Schemas (create_all) ---")
    try:
        Base.metadata.create_all(bind=engine)
        print("Successfully synchronized all PostgreSQL table schemas.")
    except Exception as e:
        print("Database schema sync error:", e)
        return

    db = SessionLocal()
    try:
        print("\n--- 2. Checking / Creating Super Admin User ---")
        super_admin = (
            db.query(User)
            .filter(
                (User.email == "superadmin@mailinator.com")
                | (User.employee_id == "EMP-SUPERADMIN")
            )
            .first()
        )
        if not super_admin:
            print("Creating superadmin@mailinator.com...")
            role = db.query(Role).filter(Role.role_name == "Super Admin").first()
            if not role:
                role = Role(role_name="Super Admin", description="Super Administrator")
                db.add(role)
                db.commit()
                db.refresh(role)

            # The first password, for a database that has no super admin
            # at all. Set SUPERADMIN_PASSWORD in the environment on any
            # machine that is not a developer's own, or this is a
            # published credential on a reachable system.
            first_password = os.getenv("SUPERADMIN_PASSWORD", "password123")

            if first_password == "password123":
                print(
                    "  WARNING: creating the super admin with the default "
                    "password. Set SUPERADMIN_PASSWORD and change it."
                )

            hashed_pw = PasswordService.hash_password(first_password)
            super_admin = User(
                first_name="Super",
                last_name="Admin",
                email="superadmin@mailinator.com",
                password=hashed_pw,
                employee_id="EMP-SUPERADMIN",
                is_super_admin=True,
                is_active=True,
            )
            super_admin.roles = [role]
            db.add(super_admin)
            db.commit()
            db.refresh(super_admin)
            print("Super admin created successfully.")
        else:
            # The password is NOT reset here, and this is the whole point.
            #
            # This script runs on every deploy. It used to set the super
            # admin's password back to "password123" each time - a
            # credential committed to this repository - so changing it
            # did not survive the next release, and neither did switching
            # the account off. On anything reachable from outside that is
            # a permanent way in that nobody can close.
            #
            # The account is left exactly as it is. Only the super admin
            # flag is reasserted, so an upgrade cannot leave the system
            # with nobody able to administer it.
            if not super_admin.is_super_admin:
                super_admin.is_super_admin = True
                db.commit()
                print("Super admin flag restored.")
            else:
                print("Super admin already present - left as it is.")

        print("\n--- 3. Seeding Default Master Roles & Permissions ---")
        # The sales hierarchy, top to bottom. Super Admin sits outside it and
        # is seeded above.
        default_roles = ["CEO", "AVP", "Zonal Head", "Area Manager"]

        # "Area Head" was the old name for Area Manager - rename it in place
        # so the role keeps its permissions and the users holding it.
        old_area = db.query(Role).filter(Role.role_name == "Area Head").first()
        if old_area and not db.query(Role).filter(Role.role_name == "Area Manager").first():
            old_area.role_name = "Area Manager"
            old_area.description = "Area Manager role"
            db.commit()

        for r_name in default_roles:
            r_obj = db.query(Role).filter(Role.role_name == r_name).first()
            if not r_obj:
                r_obj = Role(role_name=r_name, description=f"{r_name} role")
                db.add(r_obj)
        db.commit()

        default_perms = [
            "dashboard.read",
            "customer.read",
            "customer.create",
            "customer.update",
            "customer.delete",
            "sales.menu",
            "lead.read",
            "lead.create",
            "lead.update",
            "lead.delete",
            "opportunity.read",
            "order.read",
            "quotation.read",
            "inventory.menu",
            "inventory.read",
            "inventory.create",
            "inventory.bulk_upload",
            "masters.menu",
            "company.read",
            "company.create",
            "company.update",
            "company.delete",
            "location.read",
            "location.create",
            "location.update",
            "location.delete",
            "customer_type.read",
            "product_type.read",
            "category_group.read",
            "unit.read",
            "role.read",
            "user.read",
            "user.create",
            "user.update",
            "user.delete",
            "workflow.read",
        ]
        for p_key in default_perms:
            p_obj = (
                db.query(Permission).filter(Permission.permission_name == p_key).first()
            )
            if not p_obj:
                p_obj = Permission(
                    permission_name=p_key,
                    module=p_key.split(".")[0],
                    description=f"Permission for {p_key}",
                )
                db.add(p_obj)
        db.commit()

        # Procurement's own permissions, granted to no role: a super admin
        # has them all and Roles & Access hands them out.
        from app.core.procurement import PERMISSIONS as PROCUREMENT_PERMISSIONS

        for p_key, description in PROCUREMENT_PERMISSIONS.items():
            p_obj = db.query(Permission).filter(Permission.permission_name == p_key).first()
            if not p_obj:
                db.add(Permission(permission_name=p_key, module="Procurement", description=description))

        # Stock permissions, granted to no role, the same way.
        from app.core.stock import PERMISSIONS as STOCK_PERMISSIONS

        for p_key, description in STOCK_PERMISSIONS.items():
            p_obj = db.query(Permission).filter(Permission.permission_name == p_key).first()
            if not p_obj:
                db.add(Permission(permission_name=p_key, module="Stock", description=description))

        # Fulfilment permissions (changing a tax invoice's ship-to), granted
        # to no role: Roles & Access hands them out.
        from app.core.fulfilment import FIRST_GRANTS
        from app.core.fulfilment import PERMISSIONS as FULFILMENT_PERMISSIONS

        for p_key, description in FULFILMENT_PERMISSIONS.items():
            p_obj = db.query(Permission).filter(Permission.permission_name == p_key).first()
            if not p_obj:
                p_obj = Permission(permission_name=p_key, module="Fulfilment", description=description)
                db.add(p_obj)
                db.flush()
                # Only when first created: a later untick in Roles & Access sticks.
                for role in db.query(Role).filter(Role.role_name.in_(FIRST_GRANTS.get(p_key, ()))).all():
                    db.add(RolePermission(role_id=role.id, permission_id=p_obj.id))

        # The roles the requisition approval matrix names above the
        # reporting manager and department head. Created empty; whoever is
        # given one decides that step.
        for r_name, description in (
            ("Finance", "Approves purchase requisitions at the Finance step"),
            ("Director", "Approves purchase requisitions at the Director / CFO step"),
        ):
            if not db.query(Role).filter(Role.role_name == r_name).first():
                db.add(Role(role_name=r_name, description=description))
        db.commit()

        print("All default master roles and permissions seeded successfully.")

        from app.services.customer_type_service import CustomerTypeService
        CustomerTypeService.seed_default_customer_types(db)
        print("Default sales_customer_type seeded successfully.")

        from app.services.state_service import StateService
        StateService.seed_default_states(db)
        print("Default sales_state seeded successfully.")

        print("\n--- 4. Seeding The Sales Hierarchy Chart ---")
        seed_sales_hierarchy(db)
    except Exception as e:
        print("Error during seeding:", e)
        db.rollback()
    finally:
        db.close()


def seed_sales_hierarchy(db):
    """Draw the Sales chart CEO -> AVP -> Zonal Head -> Area Manager.

    It is the chart a super admin would draw on the Workflows page, and it
    is what decides whose records each role can see (see
    app/services/hierarchy_service). Seeded only when no chart exists at
    all, so an edited hierarchy is never overwritten.
    """

    if db.query(Workflow).first():
        print("A hierarchy chart already exists - left as it is.")
        return

    chain = ["CEO", "AVP", "Zonal Head", "Area Manager"]
    roles = {
        r.role_name: r
        for r in db.query(Role).filter(Role.role_name.in_(chain)).all()
    }

    missing = [name for name in chain if name not in roles]
    if missing:
        print("Cannot seed the hierarchy, missing roles:", ", ".join(missing))
        return

    # Same shape the Workflows canvas saves: a flat x/y per node.
    nodes = [
        {
            "id": f"node-{index + 1}",
            "x": 240,
            "y": 80 + index * 130,
            "data": {"label": name, "role_id": str(roles[name].id)},
        }
        for index, name in enumerate(chain)
    ]

    edges = [
        {
            "id": f"edge-{index + 1}",
            "source": f"node-{index + 1}",
            "target": f"node-{index + 2}",
        }
        for index in range(len(chain) - 1)
    ]

    db.add(
        Workflow(
            name="Sales",
            description="CEO -> AVP -> Zonal Head -> Area Manager",
            nodes=nodes,
            edges=edges,
        )
    )
    db.commit()
    print("Sales hierarchy seeded: " + " -> ".join(chain))


if __name__ == "__main__":
    sync_db_and_seed()