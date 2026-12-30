"""Everything a release needs doing to the data, once, on every deploy.

The pipeline already syncs the schema and seeds the roles. What it did
not do is the handful of one-off data changes a release sometimes needs:
a new role, a changed setting, a menu that has to exist before anybody
can reach the screen that was just shipped.

Those were a list in a document for somebody to remember. This is that
list as a script, so pushing to main is actually enough and nobody has
to recall that the discount bands live in a table rather than in code.

Everything here is idempotent and says what it did. Run it as often as
you like; a second run reports that there was nothing to do.

    docker exec -w /app backend_app python apply_release_setup.py

What it does NOT do, on purpose:

  * Import people. That needs the staffing sheet, which is not in the
    repository, and it generates real passwords that have to be handed
    out. See import_users_from_sheet.py.
  * Drop the old warranty rate columns. That one is destructive and
    carries data across, so it stays a decision somebody makes with a
    dry run in front of them. See migrations/drop_warranty_term_rates.py.
"""

import sys

from app.database.postgres import SessionLocal
from app.models.app_setting import AppSetting


def founder_role(db) -> str:
    """The role, its place above the CEO, and what it is granted."""

    import io
    from contextlib import redirect_stdout

    import seed_founder_role

    said = io.StringIO()

    with redirect_stdout(said):
        role = seed_founder_role.ensure_role(db)
        seed_founder_role.ensure_top_of_chart(db, role)
        seed_founder_role.ensure_permissions(db, role)

    return "; ".join(
        line.strip() for line in said.getvalue().splitlines() if line.strip()
    )


def menus(db) -> str:
    """Seeded on the first request that reads them, but not before.

    Doing it here means the first person to sign in after a deploy does
    not pay for it, and a menu that failed to seed shows up in the
    deploy log rather than as a missing item somebody reports a week
    later.
    """

    from app.models.menu import MenuItem
    from app.services.menu_service import MenuService

    before = db.query(MenuItem).count()
    MenuService.ensure_default_menus(db)
    after = db.query(MenuItem).count()

    return f"{after - before} added ({after} in total)" if after != before else "already there"


def warranty_terms(db) -> str:
    """The lengths every document offers. Their price is per product."""

    from app.models.warranty_term import WarrantyTerm
    from app.services.warranty_term_service import WarrantyTermService

    before = db.query(WarrantyTerm).count()
    WarrantyTermService.seed_defaults(db)
    after = db.query(WarrantyTerm).count()

    return f"{after - before} added ({after} in total)" if after != before else "already there"


def orphan_approvals(db) -> str:
    """Approvals left behind by documents that no longer exist.

    An approval used to survive the deletion of the order it was raised
    on. Ids come from a sequence, so an approval that outlives its order
    sits waiting to be read as the approval of whatever order is handed
    that id next - and a brand new order then comes up already approved,
    with no step for the CEO or the founder in it, which is exactly what
    somebody sending one up for the first time sees.

    Deleting an order takes its approvals with it now. This clears the
    ones that were already orphaned before that was true, on whichever
    database the release lands on, so the fix does not need anybody to
    open a psql prompt against production.

    Only rows whose document is genuinely gone. An approval on a document
    that still exists is a record of a decision and is never touched.
    """

    from sqlalchemy import text

    removed = 0

    # Each document type against the table it points at. A type whose
    # table is missing is skipped rather than guessed at.
    for document_type, table in (
        ("SALES_ORDER", "sales_order"),
        ("QUOTATION", "sales_quotation"),
    ):
        exists = db.execute(
            text("select to_regclass(:name)"), {"name": table}
        ).scalar()

        if not exists:
            continue

        removed += db.execute(
            text(
                f"""
                delete from sales_approval a
                 where a.document_type = :document_type
                   and not exists (
                       select 1 from {table} d where d.id = a.document_id
                   )
                """
            ),
            {"document_type": document_type},
        ).rowcount

    db.commit()

    return f"{removed} cleared" if removed else "none left behind"


def requisition_access(db) -> str:
    """My Requisitions becomes a tick on Roles & Access (requisition.create).

    It used to carry no permission at all, so every role had it and a
    super admin could not take it away. Once, on the first deploy with this
    release: point the existing menu row at the permission and give it to
    every role, so nobody loses the page. A marker setting stops a later
    run from handing it back to a role a super admin has since unticked.
    """

    from app.core.procurement import RAISE_REQUISITION
    from app.models.menu import MenuItem
    from app.services.procurement.common import grant_raise_requisition

    marker = "requisition_access_granted"

    menu = db.query(MenuItem).filter(MenuItem.path == "/procurement/requisitions").first()
    pointed = False
    if menu is not None and menu.permission_key != RAISE_REQUISITION:
        menu.permission_key = RAISE_REQUISITION
        pointed = True

    if db.query(AppSetting).filter(AppSetting.key == marker).first():
        db.commit()
        return "menu pointed at requisition.create" if pointed else "already set up"

    _, granted = grant_raise_requisition(db)
    db.add(AppSetting(key=marker, value="1"))
    db.commit()

    return f"given to {granted} role(s)" + ("; menu pointed at requisition.create" if pointed else "")


def departments_and_roles(db) -> str:
    """The departments and roles HR's employee sheet maps onto
    (app/services/org_setup.py), so people can be uploaded on any database.
    What exists is left exactly as it is."""

    from app.services.org_setup import ensure_departments, ensure_roles

    departments = ensure_departments(db)
    roles = ensure_roles(db)
    said = []
    if departments:
        said.append(f"{len(departments)} departments added")
    if roles:
        said.append(f"roles added: {', '.join(roles)}")
    return "; ".join(said) or "already there"


def coordinator_pending_approvals(db) -> str:
    """The Roles & Access tick that lets the business coordinator read the
    sales orders waiting for approval (order.pending_approval.read).

    The permission row is made if missing. Once, on the first deploy with
    this release, it is given to the Business Coordinator role; a marker
    setting stops a later run from handing it back to a role a super admin
    has since unticked.
    """

    from app.models.permission import Permission
    from app.models.role import Role
    from app.models.role_permission import RolePermission
    from app.services.sales_order_service import SEE_PENDING_APPROVALS

    marker = "coordinator_pending_approvals_granted"

    permission = db.query(Permission).filter(Permission.permission_name == SEE_PENDING_APPROVALS).first()
    made = permission is None
    if made:
        permission = Permission(
            permission_name=SEE_PENDING_APPROVALS,
            module="order",
            description="See sales orders waiting for approval and which approver each is with (read only)",
        )
        db.add(permission)
        db.flush()

    if db.query(AppSetting).filter(AppSetting.key == marker).first():
        db.commit()
        return "permission added" if made else "already set up"

    role = db.query(Role).filter(Role.role_name == "Business Coordinator").first()
    granted = False
    if role is not None and not db.query(RolePermission).filter(
        RolePermission.role_id == role.id, RolePermission.permission_id == permission.id
    ).first():
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        granted = True

    db.add(AppSetting(key=marker, value="1"))
    db.commit()

    if role is None:
        return "permission ready; no Business Coordinator role to give it to"
    return "given to Business Coordinator" if granted else "Business Coordinator already has it"


def master_access(db) -> str:
    """Projects and Vendors get ticks of their own on Roles & Access.

    Projects shared procurement_masters.manage with Departments, Product
    Categories and the PR approval matrix; it now has project.read (open the
    page) and project.manage (add, edit, remove). Vendors gain
    vendor.bulk_upload (Add From Excel) and vendor.export (Export Data).

    Once, on the first deploy with this release: the permission rows are made
    and given to the roles that already could do the same - project ticks to
    those holding procurement_masters.manage, the vendor ticks to those
    holding vendor.manage - so nobody loses a page or an action. A marker
    setting stops a later run from handing them back to a role a super admin
    has since unticked.
    """

    from app.models.permission import Permission
    from app.models.role_permission import RolePermission

    marker = "master_access_granted"
    wanted = {
        "project.read": ("project", "Open the Projects master", "procurement_masters.manage"),
        "project.manage": ("project", "Add, edit and remove projects", "procurement_masters.manage"),
        "vendor.bulk_upload": ("vendor", "Add vendors from an Excel sheet", "vendor.manage"),
        "vendor.export": ("vendor", "Download the whole vendor list as Excel", "vendor.manage"),
    }

    rows, made = {}, 0
    for name, (module, description, _) in wanted.items():
        row = db.query(Permission).filter(Permission.permission_name == name).first()
        if row is None:
            row = Permission(permission_name=name, module=module, description=description)
            db.add(row)
            made += 1
        rows[name] = row
    db.flush()

    if db.query(AppSetting).filter(AppSetting.key == marker).first():
        db.commit()
        return f"{made} permission(s) added" if made else "already set up"

    granted = 0
    for name, (_, _, held) in wanted.items():
        holder = db.query(Permission).filter(Permission.permission_name == held).first()
        if holder is None:
            continue
        for (role_id,) in db.query(RolePermission.role_id).filter(RolePermission.permission_id == holder.id).all():
            if not db.query(RolePermission).filter(
                RolePermission.role_id == role_id, RolePermission.permission_id == rows[name].id
            ).first():
                db.add(RolePermission(role_id=role_id, permission_id=rows[name].id))
                granted += 1

    db.add(AppSetting(key=marker, value="1"))
    db.commit()
    return f"{made} permission(s) added, {granted} grant(s) made to roles that already could"


UNASSIGNED_MARKER = "unassigned_orders_given_to_their_creator"


def _orders_with_no_assignee(db):
    """Every sales order whose Assigned To is empty, with those that can be
    given to somebody (their creator is recorded) separated from those that
    cannot."""

    from sqlalchemy import func

    from app.models.sales_order import SalesOrder

    empty = (
        db.query(SalesOrder)
        .filter(func.coalesce(func.trim(SalesOrder.assigned_to), "") == "")
        .order_by(SalesOrder.id)
        .all()
    )

    giveable = [o for o in empty if (o.creator_name or "").strip()]
    return giveable, [o for o in empty if not (o.creator_name or "").strip()]


def preview_unassigned(db) -> int:
    """What the "Unassigned orders" step would do, changing nothing. Run with
    ``--preview-unassigned`` on the database the deploy will run against."""

    done = db.query(AppSetting).filter(AppSetting.key == UNASSIGNED_MARKER).first()
    giveable, left = _orders_with_no_assignee(db)

    print("Orders with nobody assigned\n")
    print(f"  step already run (marker set): {'yes - it will not run again' if done else 'no'}")
    print(f"  would be given to their creator: {len(giveable)}")
    print(f"  left as they are (no creator recorded): {len(left)}")

    for order in giveable[:8]:
        print(f"    {order.order_number or order.id}: -> {order.creator_name.strip()}")

    if len(giveable) > 8:
        print(f"    ... and {len(giveable) - 8} more")

    print("\nNothing was changed.")
    return 0


def unassigned_orders(db) -> str:
    """No sales order says "Unassigned" any more.

    Assigned To is required on a new order and starts as the person raising
    it. An order raised before that, with the field left empty, is given to
    the person who raised it - the one who has been looking after it - so the
    list, the filters and the order page name somebody. Once, on the first
    deploy with this release (a marker setting); only orders whose Assigned To
    is empty and whose creator is known are touched, and nobody's choice is
    overwritten.
    """

    if db.query(AppSetting).filter(AppSetting.key == UNASSIGNED_MARKER).first():
        return "already done"

    blank, _ = _orders_with_no_assignee(db)

    for order in blank:
        order.assigned_to = order.creator_name.strip()
        # As a person too, so notifications and the customer's owner follow the
        # account. The creator already sees the order: nothing is widened. A
        # name somebody once typed on an older order is not turned into an id -
        # that would give access on a guess.
        order.assigned_to_id = order.creator_id

    db.add(AppSetting(key=UNASSIGNED_MARKER, value="1"))
    db.commit()

    return f"{len(blank)} order(s) with no one assigned given to the person who raised them"


def sales_approval_access(db) -> str:
    """Sales Order Approval gets a tick of its own on Roles & Access.

    Masters > Sales Order Approval - who signs a sales order, by its advance
    payment - was a page only a super admin could open. It now opens, and
    saves, for whoever holds sales_approval.manage, which a super admin
    always does and Roles & Access hands to anyone else. Nobody is given it
    here: the page was super-admin-only, so nobody loses anything and nobody
    gains approval power by a deploy.

    The menu entry moves onto the new key in the Menus step. Safe to run
    again: the row is only made if it is not there.
    """

    from app.models.permission import Permission

    name = "sales_approval.manage"

    if db.query(Permission).filter(Permission.permission_name == name).first():
        return "already there"

    db.add(Permission(
        permission_name=name,
        module="approval",
        description="Set who signs a sales order, by its advance payment (Masters > Sales Order Approval)",
    ))
    db.commit()

    return "permission added; nobody is given it - a super admin has it, Roles & Access hands it out"


def pending_sales_approvals(db) -> str:
    """Sales orders already waiting for approval follow the advance rule too.

    Once, on the first deploy with the advance rule: every order still with
    an approver is worked out again from its own advance (see
    ApprovalService.realign_pending) - an order sent up under the old
    customer-type and discount rule no longer waits on the Founder for a
    reason the business has dropped. Whoever the order is now with is
    written to if it changed. A marker setting stops a later deploy from
    moving orders again after somebody has changed the lists on Masters;
    that change is for orders sent up afterwards.

    Not marked done, and the step fails, if any order failed. An order that
    was saved before its failure (the letter that could not be sent, say) is
    no longer waiting, so a second run will not pick it up again; the
    message says which and what to look at.
    """

    from app.services.approval_service import ApprovalService

    marker = "pending_sales_approvals_realigned"

    if db.query(AppSetting).filter(AppSetting.key == marker).first():
        return "already done"

    report = ApprovalService.realign_pending(db)
    failed = [line for line in report if str(line["outcome"]).startswith("FAILED")]

    for line in report:
        print(f"     {line['order']}: {line['outcome']}  [{', '.join(line['before'])}] -> [{', '.join(line['after'])}]")

    if failed:
        # Raised, so the release script counts it as a failed step instead of
        # ending on "All release setup applied".
        raise RuntimeError(
            f"{len(failed)} of {len(report)} pending order(s) could not be moved onto the advance rule: "
            + "; ".join(f"{line['order']} ({line['outcome']})" for line in failed)
            + ". Not marked done; fix and run again."
        )

    db.add(AppSetting(key=marker, value="1"))
    db.commit()

    moved = [line for line in report if line["outcome"] != "unchanged" and not line["outcome"].startswith("skipped")]

    return f"{len(report)} pending order(s) looked at, {len(moved)} moved onto the advance rule"


def product_categories(db) -> str:
    """The Product Categories master, filled from the stock item list.
    Only names it does not have yet are added, so edits made under
    Masters are kept."""

    from app.services.procurement.product_categories import seed_from_file

    added = seed_from_file(db)
    return f"{added} added" if added else "already there"


def warehouses(db) -> str:
    """Every location gets a type, and every warehouse its standard bins.

    Locations saved before types existed have none; they were set up as
    warehouses, so that is what they become. A super admin can switch any
    of them to an office on the Locations screen.
    """

    from app.models.location import Location
    from app.services.warehouse_service import WarehouseService

    untyped = (
        db.query(Location)
        .filter(Location.location_type.is_(None))
        .update({Location.location_type: "WAREHOUSE"}, synchronize_session=False)
    )

    bins = 0
    for location in db.query(Location).all():
        bins += WarehouseService.ensure_default_bins(db, location)

    # Every company has its store: the one place its stock is kept.
    from app.models.company import Company

    before = db.query(Location.id).count()
    for company in db.query(Company).all():
        WarehouseService.ensure_company_store(db, company)
    stores = db.query(Location.id).count() - before

    db.commit()

    if not untyped and not bins and not stores:
        return "nothing to do"
    return f"{untyped} location(s) typed as warehouse, {stores} company store(s) and {bins} standard bin(s) created"


STEPS = [
    ("Menus", menus),
    ("Requisitions", requisition_access),
    ("Org setup", departments_and_roles),
    ("Warranty terms", warranty_terms),
    ("Founder role", founder_role),
    ("Orphan approvals", orphan_approvals),
    ("Product categories", product_categories),
    ("Pending approvals", coordinator_pending_approvals),
    ("Master access", master_access),
    ("Sales approval", sales_approval_access),
    ("Unassigned orders", unassigned_orders),
    ("Pending orders", pending_sales_approvals),
    ("Warehouses", warehouses),
]


def preview_pending(db) -> int:
    """Look at what the "Pending orders" step would do, and change nothing:
    no order moves and no letter is sent. Run with ``--preview-pending``,
    before a deploy, on the database it will run against."""

    from app.services.approval_service import ApprovalService

    report = ApprovalService.realign_pending(db, apply=False)
    db.rollback()

    print(f"{len(report)} sales order(s) waiting for approval. Nothing has been changed.\n")

    for line in report:
        print(f"  {line['order']:10s} raised by {str(line['raised_by'])[:20]:20s} {line['outcome']}")
        print(f"             [{', '.join(line['before'])}] -> [{', '.join(line['after'])}]")

    return 0


def main() -> int:
    db = SessionLocal()
    failures = 0

    if "--preview-pending" in sys.argv:
        return preview_pending(db)

    if "--preview-unassigned" in sys.argv:
        return preview_unassigned(db)

    print("Applying release setup\n")

    for name, step in STEPS:
        try:
            print(f"  {name:16s} {step(db)}")
        except Exception as error:  # noqa: BLE001
            # One step failing must not stop the rest, and must not fail
            # the deploy: the application is already running by now, and
            # a missing menu is not worth rolling a release back for.
            failures += 1
            db.rollback()
            print(f"  {name:16s} FAILED - {str(error).splitlines()[0][:90]}")

    if failures:
        print(f"\n{failures} step(s) failed. The deploy is not rolled back for this;")
        print("fix it and run this script again.")
    else:
        print("\nAll release setup applied.")

    # Always zero: this is housekeeping after a deploy that has already
    # succeeded, and failing the pipeline here helps nobody.
    return 0


if __name__ == "__main__":
    sys.exit(main())
