from uuid import UUID

from sqlalchemy import asc, text
from sqlalchemy.orm import Session

from app.models.menu import MenuItem
from app.schemas.menu import CreateMenuItemRequest, UpdateMenuItemRequest

# Default titles that were corrected to match the design. A row still carrying
# the old default is renamed on seed; a title the user chose is left alone.
RENAMED_DEFAULT_TITLES = {
  "Oppurtunity": "Opportunity",
  "Sales Orders": "Sales Order",
  # The document is called a proposal on every screen the design covers.
  # The record, its route and its QT- reference are unchanged; only what
  # a person reads has.
  "Quotation": "Proposal",
  "Quotation Approval": "Proposal Approval",
  # Approval sits on the sales order now - a proposal is a price put in
  # front of a customer and needs no signature. The bands on this screen
  # decide who signs an order, so the name follows them.
  "Proposal Approval": "Sales Order Approval",
}

#: Renames that would be ambiguous on the title alone, so the path decides.
#: "Accounts" used to mean the user directory, which reads as the finance
#: team now that there is an accounts desk - so the directory becomes
#: "Users" and the name is freed up for the desk.
RENAMED_BY_PATH = {
  ("Accounts", "/users"): "Users",
  ("My Requisitions", "/procurement/requisitions"): "Pre-Requisitions",
  # The design's sidebar names it in the singular, as it does the others.
  ("Purchase Orders", "/procurement/purchase-orders"): "Purchase Order",
  # Briefly called Products; the catalogue is Inventory again.
  ("Products", "/inventory"): "Inventory",
}

#: Default pages replaced by another at a new address, under the same
#: heading: (title, path) -> (new title, new path, new icon). The row is kept,
#: with its permission and position. The procurement desk's list became the
#: Purchase Requisition list.
REPLACED_DEFAULT_CHILDREN = {
  ("Procurement Desk", "/procurement/desk"): ("Purchase Requisition", "/procurement/purchase-requisitions", "LuBook"),
}

#: Default headings renamed with what is under them, matched on the old
#: heading and its old child path together: (old heading, old child,
#: child path) -> (new heading, new child, new path, new permission).
#: The procurement desk became Production under a Technology heading when
#: the desk passed from the warehouse to the Production Tech Head.
RENAMED_DEFAULT_GROUPS = {
    ("Procurement", "Procurement Desk", "/fulfilment/procurement"): (
        "Technology",
        "Production",
        "/fulfilment/production",
        "production_desk.read",
    ),
}

#: Top-level default pages moved under a heading: (title, path) -> heading.
#: Inventory went under SCM beside Logistics. A row somebody has renamed
#: or already moved is left where it is.
MOVED_UNDER_HEADING = {
    ("Inventory", "/inventory"): "SCM",
    # The same page after its rename to Products, which runs first.
    ("Products", "/inventory"): "SCM",
}

#: Default icons changed after they shipped: (title, old icon) -> new icon.
#: A row still on the old default is updated; one somebody picked is not.
#: SCM first shipped with the truck, which is Logistics' icon under it.
REICONED_DEFAULTS = {
    ("SCM", "LuTruck"): "LuWarehouse",
    # Renamed from Procurement with the old icon, the same one Production
    # under it carries.
    ("Technology", "LuPackageCheck"): "LuCpu",
}

#: The same for a page under a heading: (title, path, old icon) -> new icon.
#: The design draws Pre-Requisitions as an open book and Purchase Requisition
#: as a closed one; the Purchase Order is a page with lines of text.
REICONED_DEFAULT_CHILDREN = {
    ("Pre-Requisitions", "/procurement/requisitions", "LuClipboardList"): "LuBookOpen",
    ("Purchase Requisition", "/procurement/purchase-requisitions", "LuFileText"): "LuBook",
    ("Purchase Requisition", "/procurement/purchase-requisitions", "LuTablet"): "LuBook",
    ("Purchase Order", "/procurement/purchase-orders", "LuFileCheck"): "LuFileText",
    ("Purchase Orders", "/procurement/purchase-orders", "LuFileCheck"): "LuFileText",
}

#: Default menus withdrawn before anyone could have arranged them. The row
#: and its children go; one the user has since renamed is left alone.
#: "Fulfilment" grouped the two desks together, which put the accounts team
#: and the warehouse behind the same heading - they are separate teams and
#: now have separate menus. "Order Tracking" was a second answer to a
#: question the sales order's own Order Process panel already answers.
#: "Proforma Invoice" was a list of documents that only ever belong to a
#: sales order, and a second place to go looking for one. The invoice now
#: lives on the order that raised it - generated, downloaded, previewed
#: and sent from there - so the heading is a route to the same documents
#: by a longer way round.
RETIRED_DEFAULT_MENUS = {"Fulfilment", "Order Tracking"}

#: A default child retired from one heading only, when the same title and
#: path stay under another: (heading, title, path).
RETIRED_DEFAULT_CHILDREN_UNDER = {
    # Accounts see the calendar as a view of Payment Approvals now; it stays
    # under Procurement.
    ("Accounts", "Payment Calendar", "/procurement/payment-calendar"),
    # And for procurement, a view of Purchase Orders.
    ("Procurement", "Payment Calendar", "/procurement/payment-calendar"),
}

#: The same, for a menu that sits under another one. Matched on title and
#: path together, so a heading somebody made themselves is never swept up.
RETIRED_DEFAULT_CHILDREN = {
    ("Proforma Invoice", "/sales/proforma-invoices"),
    # Seeded briefly under Business Coordinator; RENAMED_DEFAULT_TITLES
    # turns "Sales Orders" into "Sales Order", so the seed then added it
    # again beside the renamed one. The singular is the default now.
    ("Sales Orders", "/sales/orders"),
    # The coordinator's separate queue. Their work is on the Sales Order
    # pages, where the advance is checked on the order itself.
    ("Approved Orders", "/fulfilment/coordination"),
    # A requisition's cost centre is now the company it is for.
    ("Cost Centers", "/cost-centers"),
    # SCM regrouped into Products, Stock, Stock In, Stock Out, Logistics:
    # these are tabs of the Stock and Stock Out pages now.
    ("Warehouse", "/inventory/warehouse"),
    ("Transfers", "/inventory/transfers"),
    ("Stock Count", "/inventory/counts"),
    ("Dispatch", "/inventory/dispatch"),
}

#: Default pages whose view permission changed: (title, path) -> (old, new).
#: A row still on the old key moves; one somebody changed is left alone.
#: Stock Out now opens on dispatch orders; its earlier issued-units record
#: keeps stock_out.read as a tick inside the page.
REKEYED_DEFAULT_CHILDREN = {
    ("Stock Out", "/inventory/stock-out"): ("stock_out.read", "dispatch.read"),
    # Projects has its own ticks; roles that kept the Masters tick are given them
    # by the release setup (apply_release_setup.master_access).
    ("Projects", "/projects"): ("procurement_masters.manage", "project.read"),
    # Sales Order Approval has a tick of its own on Roles & Access. It was
    # filed under company.read, and the page refused everyone but a super
    # admin, so nobody loses a page they could open.
    ("Sales Order Approval", "/quotation-approval"): ("company.read", "sales_approval.manage"),
}

#: Not a permission: routes/menu.py adds it for someone who approves, so the
#: sidebar shows them Purchase Requisition.
APPROVES_PURCHASES = "menu.approves_purchases"

#: Pages shown in the sidebar for more than their own permission: path ->
#: other permissions that also open it. Stock Out holds both dispatch
#: orders (dispatch.read) and the earlier issued-units record
#: (stock_out.read); either is a reason to see it.
SIDEBAR_ALSO_FOR = {
    "/inventory/stock-out": ("stock_out.read",),
    # Procurement works from this list too, whether or not it raises requests.
    "/procurement/requisitions": ("procurement.read",),
    # Heads and managers approve purchase requisitions from this page; the
    # list itself holds them to what was put to them (routes/menu.py).
    "/procurement/purchase-requisitions": (APPROVES_PURCHASES,),
}

#: Default pages under a heading that moved: (title, path) -> (olds, new).
MOVED_CHILD_ORDER = {
    ("Logistics", "/fulfilment/logistics"): ((2,), 5),
    # Some databases have it at 3, level with Stock In.
    ("Stock Out", "/inventory/stock-out"): ((3,), 4),
    # SCM in the order goods move: received (Stock In), held (Inventory,
    # Stock), sent out (Stock Out), delivered (Logistics).
    ("Stock In", "/inventory/stock-in"): ((3,), 1),
    ("Inventory", "/inventory"): ((1,), 2),
    ("Stock", "/inventory/stock"): ((2,), 3),
}

#: Top-level menus the design moved: title -> (old defaults, new default).
#: A row still at one of its old defaults is moved; one the user reordered
#: is not. Several carry more than one old position, having moved once for
#: the design and again to make room for the desks.
MOVED_DEFAULT_ORDER = {
  # The business coordinator sits right under Sales, where approved
  # orders come from, and Technology above SCM; the rest moved down to
  # make room. Earlier positions are kept as olds.
  "Business Coordinator": ((7, 8), 4),
  "Users": ((4,), 5),
  "Technology": ((5, 8, 9), 6),
  # Procurement sits right above SCM: requisition, purchase order, then
  # the stock it brings in. Everything from SCM down moved one place.
  "Procurement": ((13,), 7),
  "SCM": ((5, 6, 7), 8),
  "Customers": ((2, 6, 7, 8), 9),
  "Accounts": ((7, 8, 9), 10),
  "Reports": ((6, 7, 8, 10), 11),
  "Masters": ((8, 9, 11), 12),
  "Workflows": ((9, 10, 12), 13),
}

#: Set once the default menus have been checked in this process.
_DEFAULTS_ENSURED = False

#: Any fixed number, the same in every worker: the advisory lock that lets
#: only one of them seed the default menus at a time.
MENU_SEED_LOCK = 7_310_031

DEFAULT_MENUS_DATA = [
  {
    "title": "Dashboard",
    "icon": "LuLayoutGrid",
    "path": "/dashboard",
    "permission_key": "dashboard.read",
    "order_index": 1,
    "children": []
  },
  {
    "title": "Customers",
    "icon": "LuContact",
    "path": "/sales/customers",
    "permission_key": "customer.read",
    # After SCM.
    "order_index": 9,
    "children": []
  },
  {
    "title": "Sales",
    "icon": "LuMegaphone",
    "path": None,
    "permission_key": "sales.menu",
    "order_index": 3,
    "children": [
      {"title": "Leads", "icon": "LuUser", "path": "/leads", "permission_key": "lead.read", "order_index": 1},
      {"title": "Opportunity", "icon": "LuStar", "path": "/sales/opportunities", "permission_key": "opportunity.read", "order_index": 2},
      {"title": "Proposal", "icon": "LuQuoteOpen", "path": "/sales/quotations", "permission_key": "quotation.read", "order_index": 3},
      {"title": "Sales Order", "icon": "LuFileText", "path": "/sales/orders", "permission_key": "order.read", "order_index": 4},
      # Raised against a confirmed sales order, so whoever can see orders can
      # see their invoices - no separate permission to grant.
    ]
  },
  {
    # The user directory. Called "Accounts" until the finance team needed
    # that word for their own desk.
    "title": "Users",
    "icon": "LuUsers",
    "path": "/users",
    "permission_key": "user.read",
    "order_index": 5,
    "children": []
  },
  {
    # Supply chain: the catalogue and getting orders out of the door. Each
    # page is gated on its own permission, so the warehouse sees Inventory
    # and the dispatch team sees Logistics.
    "title": "SCM",
    "icon": "LuWarehouse",
    "path": None,
    "permission_key": "inventory.read",
    "order_index": 8,
    "children": [
      # The catalogue: what is sold, with a product's stock per warehouse.
      {"title": "Inventory", "icon": "LuPackage", "path": "/inventory", "permission_key": "inventory.read", "order_index": 2},
      # Stock on the shelf and everything that moves it there: ledger,
      # transfers, counts, adjustments, opening stock, vendor returns.
      {"title": "Stock", "icon": "LuWarehouse", "path": "/inventory/stock", "permission_key": "stock.read", "order_index": 3},
      # Goods arriving: GRN, quality check, customer returns.
      {"title": "Stock In", "icon": "LuPackagePlus", "path": "/inventory/stock-in", "permission_key": "grn.read", "order_index": 1},
      # Goods leaving: dispatch orders, and the earlier issued-units record.
      {"title": "Stock Out", "icon": "LuPackageMinus", "path": "/inventory/stock-out", "permission_key": "dispatch.read", "order_index": 4},
      {"title": "Logistics", "icon": "LuTruck", "path": "/fulfilment/logistics", "permission_key": "logistics_desk.read", "order_index": 5},
    ]
  },
  {
    # Where an approved order goes first: the advance is checked against
    # the payment terms and the order is processed on to accounts. Gated
    # on its own permission, like every desk.
    "title": "Business Coordinator",
    "icon": "LuClipboardCheck",
    "path": None,
    "permission_key": "coordination_desk.read",
    "order_index": 4,
    "children": [
      # The same Sales Order list and pages everyone else uses, showing
      # every approved order: the coordinator checks the documents and
      # tracks each one to delivery, and accepts the advance on the page.
      {"title": "Sales Order", "icon": "LuFileText", "path": "/sales/orders", "permission_key": "coordination_desk.read", "order_index": 1},
    ]
  },
  {
    # The finance team's own menu. Separate from procurement on purpose:
    # they are different people doing different jobs, and an accounts
    # clerk granted only this permission sees nothing else.
    "title": "Accounts",
    "icon": "LuWallet",
    "path": None,
    "permission_key": "payment_desk.read",
    "order_index": 10,
    "children": [
      {"title": "Accounts Desk", "icon": "LuWallet", "path": "/fulfilment/accounts", "permission_key": "payment_desk.read", "order_index": 1},
      # Accounts' own queue of the PO instalments procurement submit: approve
      # or return them, then mark them paid, as a list or on a calendar. Not
      # mixed with sales approvals.
      {"title": "Payment Approvals", "icon": "LuBadgeCheck", "path": "/accounts/payment-approvals", "permission_key": "purchase_order.pay", "order_index": 2},
    ]
  },
  {
    # The Production Tech Head's menu, gated on its own permission. Was
    # "Procurement" when the warehouse worked this desk.
    "title": "Technology",
    "icon": "LuCpu",
    "path": None,
    "permission_key": "production_desk.read",
    "order_index": 6,
    "children": [
      {"title": "Production", "icon": "LuPackageCheck", "path": "/fulfilment/production", "permission_key": "production_desk.read", "order_index": 1},
    ]
  },
  {
    "title": "Reports",
    "icon": "LuTrendingUp",
    "path": "/reports",
    "permission_key": "reports.read",
    "order_index": 11,
    "children": []
  },
  {
    "title": "Masters",
    "icon": "LuDatabase",
    "path": None,
    "permission_key": "masters.menu",
    "order_index": 12,
    "children": [
      {"title": "Companies", "icon": "LuBuilding", "path": "/companies", "permission_key": "company.read", "order_index": 1},
      {"title": "Locations", "icon": "LuMapPin", "path": "/locations", "permission_key": "location.read", "order_index": 2},
      {"title": "Customer Type", "icon": "LuTag", "path": "/customer-types", "permission_key": "customer_type.read", "order_index": 3},
      {"title": "Product Type", "icon": "LuBoxes", "path": "/product-types", "permission_key": "product_type.read", "order_index": 4},
      {"title": "Category Group", "icon": "LuLayers", "path": "/category-groups", "permission_key": "category_group.read", "order_index": 5},
      {"title": "Units", "icon": "LuList", "path": "/units", "permission_key": "unit.read", "order_index": 6},
      # Where enquiries come from. The table and its API have existed since
      # the beginning with no screen, so a new channel meant an insert by
      # hand. Filed under location.read, beside the other lists a
      # salesperson picks from on a form.
      {"title": "Lead Source", "icon": "LuRadio", "path": "/lead-sources", "permission_key": "location.read", "order_index": 7},
      # The states we trade in, and the GST code each carries. That code
      # decides whether a sale is taxed as CGST + SGST or as IGST, so it is
      # a tax setting kept where somebody can correct it.
      {"title": "States", "icon": "LuMap", "path": "/states", "permission_key": "location.read", "order_index": 8},
      # Where customers remit, and the registration the tax is worked out
      # against. Its own entry rather than a panel on Company Profile:
      # nobody looks for an account number under a page about proposals.
      {"title": "Bank Details", "icon": "LuLandmark", "path": "/bank-details", "permission_key": "company.read", "order_index": 9},
      {"title": "Roles & Access", "icon": "LuShieldCheck", "path": "/rbac", "permission_key": "role.read", "order_index": 10},
      # Who the proposals and emails come from. Super admin only, like the
      # rest of Masters - the page refuses anyone else.
      {"title": "Company Profile", "icon": "LuBuilding2", "path": "/company-profile", "permission_key": "company.read", "order_index": 11},
      # Who signs a sales order, by its advance payment. Opened and saved by
      # whoever holds sales_approval.manage (Roles & Access); a super admin
      # always does.
      {"title": "Sales Order Approval", "icon": "LuPercent", "path": "/quotation-approval", "permission_key": "sales_approval.manage", "order_index": 12},
      # How long the cover runs and what extending to it costs. Filed under
      # product_type.read, beside the other lists that describe what is
      # being sold rather than who is buying it.
      {"title": "Warranty Terms", "icon": "LuShield", "path": "/warranty-terms", "permission_key": "product_type.read", "order_index": 13},
      # Who reports to whom. Workflows charts the roles, which decides
      # seniority; this charts the people, which decides who approves a
      # given discount and who can see whose work.
      {"title": "Reporting Chart", "icon": "LuNetwork", "path": "/hierarchy", "permission_key": "user.read", "order_index": 14},
      # What a purchase requisition is filed and charged under, and how
      # high it goes for approval by amount.
      {"title": "Departments", "icon": "LuBuilding", "path": "/departments", "permission_key": "procurement_masters.manage", "order_index": 15},
      # What vendors supply, picked from a list on the vendor form.
      {"title": "Product Categories", "icon": "LuTags", "path": "/product-categories", "permission_key": "procurement_masters.manage", "order_index": 16},
      # What a "Project" requisition is charged to, with its budget.
      {"title": "Projects", "icon": "LuFolderKanban", "path": "/projects", "permission_key": "project.read", "order_index": 18},
      {"title": "PR Approval Matrix", "icon": "LuListChecks", "path": "/pr-approval", "permission_key": "procurement_masters.manage", "order_index": 17},
    ]
  },
  {
    "title": "Workflows",
    "icon": "LuGitBranch",
    "path": "/workflows",
    "permission_key": "workflow.read",
    "order_index": 13,
    "children": []
  },
  # Buying: a requisition an employee raises, up to the purchase order.
  # My Requisitions is the requisition.create tick - every role has it
  # unless a super admin removes it - and approvers keep the page whatever
  # their role, since what waits on them is listed there (routes/menu.py).
  # The procurement team's pages each need their own.
  {
    "title": "Procurement",
    "icon": "LuShoppingCart",
    "path": None,
    "permission_key": None,
    "order_index": 7,
    "children": [
      # Approvals need no page: a pre-requisition to approve is under Pending
      # on Pre-Requisitions, a purchase requisition or PO under "To Approve"
      # there, and each is decided on the record itself.
      {"title": "Pre-Requisitions", "icon": "LuBookOpen", "path": "/procurement/requisitions", "permission_key": "requisition.create", "order_index": 1},
      {"title": "Purchase Requisition", "icon": "LuBook", "path": "/procurement/purchase-requisitions", "permission_key": "procurement.read", "order_index": 2},
      {"title": "Purchase Order", "icon": "LuFileText", "path": "/procurement/purchase-orders", "permission_key": "purchase_order.read", "order_index": 3},
      {"title": "Vendors", "icon": "LuStore", "path": "/procurement/vendors", "permission_key": "vendor.read", "order_index": 4},
      # The Payment Calendar is the Calendar view of Purchase Orders.
    ]
  },
]

class MenuService:

    @staticmethod
    def seed_default_menus(db: Session):
        """Ensure every default menu item exists.

        Backfills anything missing, matched on title within its parent, and
        leaves existing rows - including any the user has renamed or
        reordered - untouched. Reads every menu row in one query and commits
        only when something was actually added or renamed, so it costs a
        single query when the menus are already in place.

        Taken under a database lock: a page asks for the menu tree and the
        sidebar at once, and several workers start together, so two of
        these used to run side by side - each saw an item missing and each
        added it. The second now waits, then sees the first one's rows.
        """

        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MENU_SEED_LOCK})

        rows = db.query(MenuItem).all()
        changed = False

        # Old default titles corrected to match the design.
        for old_title, new_title in RENAMED_DEFAULT_TITLES.items():
            for row in [r for r in rows if r.title == old_title]:
                taken = any(
                    other.title == new_title and other.parent_id == row.parent_id
                    for other in rows
                )

                if not taken:
                    row.title = new_title
                    changed = True

        # Renames where the title alone is ambiguous, so the path decides.
        # If the destination already exists at the same path - which happens
        # when the new default was seeded before this rename shipped - the
        # old row is a duplicate of it and goes.
        duplicates: list[MenuItem] = []

        for (old_title, path), new_title in RENAMED_BY_PATH.items():
            for row in [
                r for r in rows if r.title == old_title and r.path == path
            ]:
                already = any(
                    other.title == new_title
                    and other.path == path
                    and other.parent_id == row.parent_id
                    and other.id != row.id
                    for other in rows
                )

                if already:
                    duplicates.append(row)
                else:
                    row.title = new_title

                changed = True

        # Pages replaced by another; a duplicate of the new one goes.
        for (old_title, old_path), (title, path, icon) in REPLACED_DEFAULT_CHILDREN.items():
            for row in [r for r in rows if r.parent_id is not None and r.title == old_title and r.path == old_path]:
                if any(o.path == path and o.parent_id == row.parent_id for o in rows):
                    duplicates.append(row)
                else:
                    row.title, row.path, row.icon = title, path, icon
                changed = True

        # Headings renamed together with the page under them. The old
        # heading is matched with its old child, so a menu somebody named
        # "Procurement" themselves is never swept up.
        for (old_heading, old_child, old_path), (
            heading, child_title, path, permission
        ) in RENAMED_DEFAULT_GROUPS.items():
            for parent in [
                r for r in rows if r.parent_id is None and r.title == old_heading
            ]:
                children = [
                    r
                    for r in rows
                    if r.parent_id == parent.id
                    and r.title == old_child
                    and (r.path or "") == old_path
                ]

                if not children or any(
                    r.parent_id is None and r.title == heading for r in rows
                ):
                    continue

                parent.title = heading
                parent.permission_key = permission

                for child in children:
                    child.title = child_title
                    child.path = path
                    child.permission_key = permission

                changed = True

        # Icons corrected after they shipped.
        for row in rows:
            new_icon = REICONED_DEFAULTS.get((row.title, row.icon))

            if new_icon and row.parent_id is None:
                row.icon = new_icon
                changed = True

            child_icon = REICONED_DEFAULT_CHILDREN.get((row.title, row.path or "", row.icon))

            if child_icon and row.parent_id is not None:
                row.icon = child_icon
                changed = True

        # Top-level pages moved under a heading, which is created here if
        # it is not there yet so the page keeps its own row and settings.
        for (title, path), heading in MOVED_UNDER_HEADING.items():
            for row in [
                r
                for r in rows
                if r.parent_id is None
                and r.title == title
                and (r.path or "") == path
            ]:
                parent = next(
                    (r for r in rows if r.parent_id is None and r.title == heading),
                    None,
                )

                if parent is None:
                    spec = next(g for g in DEFAULT_MENUS_DATA if g["title"] == heading)
                    parent = MenuItem(
                        title=heading,
                        icon=spec["icon"],
                        path=spec.get("path"),
                        permission_key=spec["permission_key"],
                        order_index=spec["order_index"],
                        is_active=True,
                    )
                    db.add(parent)
                    db.flush()
                    rows.append(parent)

                # By path: the default may have been renamed since it moved.
                spec = next(
                    c
                    for g in DEFAULT_MENUS_DATA
                    if g["title"] == heading
                    for c in g["children"]
                    if (c.get("path") or "") == path
                )

                row.parent_id = parent.id
                row.order_index = spec["order_index"]
                changed = True

        # Defaults withdrawn before anyone could have arranged them. Matched
        # on the title and on the path the default shipped with, so a menu
        # somebody built themselves is never swept up.
        headings = {row.id: row.title for row in rows if row.parent_id is None}
        retired = duplicates + [
            row
            for row in rows
            if row.parent_id is None
            and row.title in RETIRED_DEFAULT_MENUS
            and (row.path or "") in ("", "/fulfilment/tracking")
        ] + [
            row
            for row in rows
            if row.parent_id is not None
            and (row.title, row.path or "") in RETIRED_DEFAULT_CHILDREN
        ] + [
            row
            for row in rows
            if row.parent_id is not None
            and (headings.get(row.parent_id), row.title, row.path or "") in RETIRED_DEFAULT_CHILDREN_UNDER
        ]

        for row in retired:
            for child in [r for r in rows if r.parent_id == row.id]:
                db.delete(child)

            db.delete(row)
            changed = True

        if retired:
            gone = {row.id for row in retired}
            rows = [
                r for r in rows if r.id not in gone and r.parent_id not in gone
            ]

        for row in rows:
            if row.parent_id is None:
                continue
            rekey = REKEYED_DEFAULT_CHILDREN.get((row.title, row.path or ""))
            if rekey and row.permission_key == rekey[0]:
                row.permission_key = rekey[1]
                changed = True
            move = MOVED_CHILD_ORDER.get((row.title, row.path or ""))
            if move and row.order_index in move[0]:
                row.order_index = move[1]
                changed = True

        # Default positions the design changed (Customers now sits after
        # Inventory). Checked against the old defaults first, so moving one
        # row cannot be mistaken for another row's old position.
        moves = [
            (row, new)
            for row in rows
            if row.parent_id is None
            for title, (olds, new) in MOVED_DEFAULT_ORDER.items()
            if row.title == title and row.order_index in olds
        ]
        for row, new in moves:
            row.order_index = new
            changed = True

        parents_by_title = {r.title: r for r in rows if r.parent_id is None}
        children_keys = {(r.parent_id, r.title) for r in rows if r.parent_id is not None}

        for g_item in DEFAULT_MENUS_DATA:
            parent_menu = parents_by_title.get(g_item["title"])

            if parent_menu is None:
                parent_menu = MenuItem(
                    title=g_item["title"],
                    icon=g_item["icon"],
                    path=g_item.get("path"),
                    permission_key=g_item["permission_key"],
                    order_index=g_item["order_index"],
                    is_active=True,
                )
                db.add(parent_menu)
                db.flush()
                parents_by_title[parent_menu.title] = parent_menu
                changed = True

            for c_item in g_item.get("children", []):
                if (parent_menu.id, c_item["title"]) in children_keys:
                    continue

                db.add(
                    MenuItem(
                        title=c_item["title"],
                        icon=c_item["icon"],
                        path=c_item.get("path"),
                        permission_key=c_item["permission_key"],
                        parent_id=parent_menu.id,
                        order_index=c_item["order_index"],
                        is_active=True,
                    )
                )
                children_keys.add((parent_menu.id, c_item["title"]))
                changed = True

        # Either ends the transaction, which is what lets go of the seeding
        # lock, so the next worker is not held up for the rest of this
        # request. Nothing changed means nothing to keep.
        if changed:
            db.commit()
        else:
            db.rollback()

    @staticmethod
    def ensure_default_menus(db: Session):
        """Run the default-menu check once per server process.

        The sidebar is fetched on every page load; the defaults only need
        checking once after start-up, not on each request.
        """

        global _DEFAULTS_ENSURED

        if _DEFAULTS_ENSURED:
            return

        MenuService.seed_default_menus(db)
        _DEFAULTS_ENSURED = True

    @staticmethod
    def get_menu_tree(db: Session):
        MenuService.ensure_default_menus(db)

        # Every menu in one query, grouped into parents and children here.
        rows = db.query(MenuItem).order_by(asc(MenuItem.order_index)).all()

        children_by_parent: dict = {}
        for row in rows:
            if row.parent_id is not None:
                children_by_parent.setdefault(row.parent_id, []).append(row)

        result = []
        for p in (r for r in rows if r.parent_id is None):
            children = children_by_parent.get(p.id, [])

            result.append({
                "id": str(p.id),
                "title": p.title,
                "icon": p.icon,
                "path": p.path,
                "permission_key": p.permission_key,
                "parent_id": None,
                "order_index": p.order_index,
                "is_active": p.is_active,
                "children": [
                    {
                        "id": str(c.id),
                        "title": c.title,
                        "icon": c.icon,
                        "path": c.path,
                        "permission_key": c.permission_key,
                        "parent_id": str(p.id),
                        "order_index": c.order_index,
                        "is_active": c.is_active,
                    }
                    for c in children if c.is_active
                ]
            })
        return result

    @staticmethod
    def get_user_sidebar(user_permissions: set[str], is_super_admin: bool, db: Session):
        tree = MenuService.get_menu_tree(db)

        # Hidden menus stay hidden for everyone, super admins included; a
        # super admin only skips the permission check.
        if is_super_admin:
            return [item for item in tree if item["is_active"]]

        filtered = []
        for item in tree:
            if not item["is_active"]:
                continue
            
            # If item has submenus
            if item["children"]:
                allowed_children = [
                    ch for ch in item["children"]
                    if ch["is_active"] and (
                        not ch["permission_key"]
                        or ch["permission_key"] in user_permissions
                        or any(p in user_permissions for p in SIDEBAR_ALSO_FOR.get(ch.get("path") or "", ()))
                    )
                ]
                if allowed_children:
                    item_copy = dict(item)
                    item_copy["children"] = allowed_children
                    filtered.append(item_copy)
            else:
                if not item["permission_key"] or item["permission_key"] in user_permissions:
                    filtered.append(item)
                    
        return filtered

    @staticmethod
    def create_menu_item(request: CreateMenuItemRequest, db: Session):
        parent_id = UUID(request.parent_id) if request.parent_id else None
        item = MenuItem(
            title=request.title,
            icon=request.icon,
            path=request.path,
            permission_key=request.permission_key,
            parent_id=parent_id,
            order_index=request.order_index or 0,
            is_active=request.is_active if request.is_active is not None else True,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return item

    @staticmethod
    def update_menu_item(menu_id: str, request: UpdateMenuItemRequest, db: Session):
        item = db.query(MenuItem).filter(MenuItem.id == UUID(menu_id)).first()
        if not item:
            return None
        if request.title is not None:
            item.title = request.title
        if request.icon is not None:
            item.icon = request.icon
        if request.path is not None:
            item.path = request.path
        if request.permission_key is not None:
            item.permission_key = request.permission_key
        if request.parent_id is not None:
            item.parent_id = UUID(request.parent_id) if request.parent_id else None
        if request.order_index is not None:
            item.order_index = request.order_index
        if request.is_active is not None:
            item.is_active = request.is_active
        db.commit()
        db.refresh(item)
        return item

    @staticmethod
    def delete_menu_item(menu_id: str, db: Session):
        """Remove a menu item.

        A default item is hidden (is_active = False), with its sub-menus,
        rather than deleted: the seed recreates any default that is missing,
        so a real delete would bring it back. Hidden, it stays gone and can be
        switched back on with is_active = True. Custom items are deleted.
        """

        item = db.query(MenuItem).filter(MenuItem.id == UUID(menu_id)).first()

        if not item:
            return False

        if MenuService.is_default_menu(item, db):
            item.is_active = False

            for child in db.query(MenuItem).filter(MenuItem.parent_id == item.id).all():
                child.is_active = False
        else:
            db.delete(item)

        db.commit()
        return True

    @staticmethod
    def is_default_menu(item: MenuItem, db: Session) -> bool:
        """Whether the item is one the seed would recreate."""

        titles = set(RENAMED_DEFAULT_TITLES) | set(RENAMED_DEFAULT_TITLES.values())

        if item.parent_id is None:
            return item.title in titles or any(
                g["title"] == item.title for g in DEFAULT_MENUS_DATA
            )

        parent = db.query(MenuItem).filter(MenuItem.id == item.parent_id).first()

        for g_item in DEFAULT_MENUS_DATA:
            if parent is not None and g_item["title"] == parent.title:
                return item.title in titles or any(
                    c["title"] == item.title for c in g_item.get("children", [])
                )

        return False
