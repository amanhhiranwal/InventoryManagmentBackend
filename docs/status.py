"""Build the status document the team reads.

One document covering the whole system: what it does, who does what, the
journey a deal takes, how the business buys what it sells, the rules that
keep it honest, every status, the data model, how the tax is worked out,
the catalogue and the warehouse, the documents and emails, what is tested
and where the work stands.

It is a script so that a figure cannot drift from the rows under it: the
suites and their check counts are listed in one place and every total is
summed from them, never typed. Rebuilding takes one command.

    python3 docs/status.py              # writes docs/Synergy-CRM-Status.pdf
    python3 docs/status.py --html       # stops at the HTML, for a quick look
    python3 docs/status.py --out DIR    # writes the PDF somewhere else too

Rendered through Chrome's headless print, because that is what is on the
machine and it honours the same CSS the screen does.
"""

import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

PRETTY_DATE = "2 January 2027"
PREVIOUS_DATE = "26 October 2026"

FRONTEND_SHA = "4d6fe1e"
BACKEND_SHA = "501877e"

# ---------------------------------------------------------------------------
# Tests. Every figure below is the count a suite printed on its last run.
# ---------------------------------------------------------------------------

#: The live suites: a real server, the office database, mail held back by
#: the guarded server. (title, file, what it proves, checks, last run)
LIVE_SUITES = [
    (
        "One deal, role by role, with and without an advance",
        "test_role_full_journey.py",
        "A lead carried to a completed order for an Area Manager, a Zonal Head, "
        "an AVP and the CEO, each with an advance and with none, every field "
        "filled in; then three more after the approver lists are changed on "
        "Masters and changed back. Mail is read from the log at each step.",
        688, "30 Dec",
    ),
    (
        "Access rules",
        "test_access_rules.py",
        "Who may do what, asked of the server and not of the screen: the "
        "assigned person, a reader, a namesake, the closed lookups, the Users "
        "routes, stock on the desk view, the dispatch clerk and the approval "
        "tick that only a super admin hands out.",
        269, "30 Dec",
    ),
    (
        "The approval chain, live",
        "test_approval_chain.py",
        "Orders at several advances and from every raiser go to exactly the "
        "right people in the right order; a proposal needs nobody; a rejected "
        "or edited order goes round again.",
        267, "30 Dec",
    ),
    (
        "The approval matrix",
        "test_approval_matrix.py",
        "The rule as a table: every role, every case. The chain, that whoever "
        "it waits on can open the order, and that an order needing nobody "
        "really does confirm.",
        214, "30 Dec",
    ),
    (
        "Whole flow and visibility",
        "test_full_sales_flow.py",
        "Lead to completed order, and after every single step who can see it: "
        "the Zonal Head yes, the other Zonal Head no, the Area Manager next "
        "door no, the AVP, CEO and Founder yes.",
        103, "30 Dec",
    ),
    (
        "Order journey",
        "test_order_journey.py",
        "An order through every desk in turn, each refused anything but its "
        "own step.",
        89, "30 Dec",
    ),
    (
        "The desks",
        "test_fulfilment_desks.py",
        "A desk sees only its own queue; a salesperson is refused every stage "
        "the desks own; an approval moves the order one step; a rejection "
        "with no reason is refused; stock reaches only the desks allowed it.",
        70, "30 Dec",
    ),
    (
        "Edit and send again",
        "test_order_edit_resend.py",
        "Changing an order while its approval is live sends it back to Draft, "
        "and it can be sent up again; what does not count as a change.",
        69, "30 Dec",
    ),
    (
        "Dispatch orders",
        "test_dispatch.py",
        "Reserve, pick, pack and dispatch from the warehouse clerk's side; "
        "draft and waiting orders are not found; release still works; goods "
        "cannot leave under a withdrawn approval.",
        62, "30 Dec",
    ),
    (
        "Lead to customer, and the tax on it",
        "test_lead_to_customer.py",
        "One deal walked from lead to invoice, then the invoice read as a "
        "customer reads it: HSN per line, CGST and SGST inside the state, "
        "IGST out of it.",
        58, "30 Dec",
    ),
    (
        "Procurement access",
        "test_procurement_access.py",
        "Who sees and does what on requisitions, purchase orders and vendors.",
        48, "30 Dec",
    ),
    (
        "Warehouse access",
        "test_warehouse_access.py",
        "A person sees and posts only in the warehouses they are given.",
        49, "30 Dec",
    ),
    (
        "Form checks",
        "test_form_checks.py",
        "What each order form refuses, and says why.",
        29, "30 Dec",
    ),
    (
        "After the proforma invoice",
        "test_fulfilment_after_pi.py",
        "Money recorded on the invoice reaches the order but does not move it "
        "by itself: verifying it is the accounts desk's call.",
        25, "30 Dec",
    ),
    (
        "Stock Out",
        "test_stock_out.py",
        "Every unit issued to an order appears on Stock Out as it was recorded.",
        25, "30 Dec",
    ),
    (
        "Product stock",
        "test_product_stock.py",
        "The shelf figure per product and warehouse.",
        23, "30 Dec",
    ),
    (
        "The coordinator's pending view",
        "test_coordinator_pending_view.py",
        "The coordinator reads an order waiting for approval and cannot change it.",
        19, "30 Dec",
    ),
]

#: In-memory suites: a throwaway database, a mailer replaced by a stub, SMTP
#: made to fail if touched, so nothing can leave the machine.
MEMORY_SUITES = [
    (
        "Who signs, by advance",
        "test_advance_approval_chain.py",
        "The rule in every combination of raiser and advance; the lists "
        "followed, refused when bad and read back; every field that reopens "
        "an approval; the approval tick and the sidebar gate.",
        372, "30 Dec",
    ),
    (
        "Assigned To",
        "test_order_assignee.py",
        "The assigned person opens at every stage and edits only while the "
        "order is a draft; never deletes or cancels; a leaver or a namesake "
        "gives nothing; the chain is never shorter than their own authority.",
        156, "30 Dec",
    ),
    (
        "Who is written to",
        "test_email_recipients.py",
        "Every approval and fulfilment mail, stage by stage, goes only to the "
        "person whose turn it is; the no-address cases; names compared "
        "unicode-proof.",
        135, "30 Dec",
    ),
    (
        "Who may see stock",
        "test_stock_visibility.py",
        "The catalogue per role, the order PDF, the approval asks, the "
        "download per role and the letters after approval.",
        189, "30 Dec",
    ),
    (
        "Coordinator advance",
        "test_accept_advance.py",
        "0 is accepted at 0% terms; above 0% the calculated amount must be "
        "entered; less is refused.",
        35, "30 Dec",
    ),
    (
        "Permissions read live",
        "test_permissions_live.py",
        "A tick taken off a role, or a super admin made ordinary, stops at "
        "the next request; a token that names nobody is refused.",
        34, "30 Dec",
    ),
    (
        "Order cover and approval figures",
        "test_order_cover_and_approval_figures.py",
        "The SO-00712 numbers: the form total, the saved order and the "
        "approval agree; warranty priced from its master only.",
        34, "30 Dec",
    ),
    (
        "Approve from the email",
        "test_decide_by_link.py",
        "The first ask carries Approve and Reject; one click decides with no "
        "sign-in; the link is spent afterwards; an altered one is refused.",
        6, "30 Dec",
    ),
]

#: Suites that were run on 30 December and fail for reasons older than the
#: work in this issue. (title, file, passed, failed, what the failure is)
OLDER_FAILURES = [
    (
        "Picker catalogue",
        "test_picker_catalogue.py",
        46, 2,
        "Two checks: that the office database's Zonal Head has no company on their profile (they have one), and "
        "that reading leads alone is not enough to see the catalogue.",
    ),
    (
        "Inventory role access",
        "test_inventory_role_access.py",
        9, 2,
        "Two checks that a test Inventory user with a company set is listed that company's products; none are listed.",
    ),
    (
        "Hierarchy and company scope",
        "test_hierarchy_and_company_scope.py",
        32, 1,
        "One check that the reporting chart lists only the six sales roles; the office database now holds more roles.",
    ),
]

#: Suites from earlier issues that were not re-run for this one. The figure
#: is the last one recorded, and the date it was recorded on.
EARLIER_SUITES = [
    ("Searching and paging", "test_list_paging.py", 37, "22 Oct"),
    ("A lead saved as a draft", "test_lead_draft.py", 9, "21 Oct"),
    ("One deal, role by role (older journey)", "test_role_journeys.py", None, "15 Oct"),
    ("First sign-in", "test_first_login.py", None, "14 Oct"),
    ("Attachments", "test_attachments.py", None, "9 Oct"),
    ("Catalogue, shelf and bulk upload", "test_stock_movements.py, test_inventory_bulk.py, test_inventory_grouping.py", None, "17 Oct"),
]

#: The stock and procurement suites written in November and December. Their
#: counts are the ones recorded when each was built; they were not re-run
#: for this issue.
BUILT_SUITES = [
    ("Stock ledger", "test_stock_ledger.py", 46, "23 Nov"),
    ("Goods receipt and quality check", "test_grn.py", 57, "23 Nov"),
    ("Ledger switch", "test_ledger_live.py", 10, "23 Nov"),
    ("Adjustments and returns", "test_adjustments_returns.py", 21, "23 Nov"),
    ("Transfers and counts", "test_transfers_counts.py", 44, "23 Nov"),
    ("New purchase order form", "test_direct_purchase_order.py", 28, "30 Nov"),
    ("Pre-requisition flow", "test_pre_requisition.py", None, "Dec"),
    ("Purchase order flow", "test_procurement_flow.py", None, "Dec"),
]

LIVE_TOTAL = sum(s[3] for s in LIVE_SUITES) + sum(p for _, _, p, _, _ in OLDER_FAILURES)
MEMORY_TOTAL = sum(s[3] for s in MEMORY_SUITES)
TOTAL = LIVE_TOTAL + MEMORY_TOTAL
FAILED = sum(f for _, _, _, f, _ in OLDER_FAILURES)
SUITE_COUNT = len(LIVE_SUITES) + len(MEMORY_SUITES) + len(OLDER_FAILURES)

# ---------------------------------------------------------------------------
# Who does what
# ---------------------------------------------------------------------------

#: (role, tag, where they work, what is theirs to do)
ROLES = [
    (
        "Super Admin", "everything",
        "Everything, including Masters, Roles &amp; Access and the company switcher for every company.",
        "Sets the company up: users, roles, permissions, the catalogue, every master, the approver lists, the "
        "reporting chart, the bank details. Stands outside the sales line, so their own orders need nobody, and "
        "can stand in for anybody at any desk. The only one who can hand out Roles &amp; Access ticks, "
        "including the one that opens Sales Order Approval.",
    ),
    (
        "Founder", "sales floor",
        "Dashboard, Sales, Customers, Users, Inventory, Reports, Pre-Requisitions.",
        "Top of the sales chart. Signs an order that carries no advance, and the largest purchases. "
        "Their own orders need nobody. Sees the shelf figure beside what an order asks for.",
    ),
    (
        "CEO", "sales floor",
        "Dashboard, Sales, Customers, Users, Inventory, Reports, Pre-Requisitions.",
        "Sees every region's deals. Second signature on an order that carries an advance. Sees the shelf "
        "figure beside what an order asks for.",
    ),
    (
        "AVP", "sales floor",
        "Dashboard, Sales, Customers, Users, Inventory, Reports, Pre-Requisitions.",
        "First signature on an order that carries an advance, from their own region. Can import a sheet of enquiries.",
    ),
    (
        "Zonal Head", "sales floor",
        "Dashboard, Sales, Customers, Users, Inventory, Reports, Pre-Requisitions.",
        "Sees their own Area Managers' work and nobody else's zone. Raises orders and can hand a draft "
        "to somebody below them to fill in. Has no signing power.",
    ),
    (
        "Area Manager", "sales floor",
        "Dashboard, Sales, Customers, Users, Inventory, Reports, Pre-Requisitions.",
        "Does the selling: customers, leads, opportunities, proposals, sales orders and the proforma "
        "invoice raised from them. Signs off the installation. Cannot sign an order or close their own.",
    ),
    (
        "Business Coordinator", "desk",
        "Sales Orders — the advance check and Process Order are on the order itself. Reads every approved order, and orders waiting for approval, without changing them.",
        "Takes an approved order first: records the advance received against the payment terms, accepts it "
        "or holds the order with a reason, and is the only role that can Process Order on to Accounts.",
    ),
    (
        "Accounts", "desk",
        "Accounts Desk, Payment Approvals.",
        "Confirms the advance against the proforma invoice (Payment Verified), entering the date it was "
        "received, and later the balance (Completed). Also approves each purchase-order payment.",
    ),
    (
        "Production Tech Head", "desk",
        "Production desk.",
        "Confirms the stock and starts production, names the serial number of every unit going out "
        "(each is checked against stock), and marks the order ready.",
    ),
    (
        "Logistics", "desk",
        "Logistics desk.",
        "Uploads the invoice copy, insurance copy and docket slip, marks the order Dispatched, then "
        "Out For Delivery with the vehicle and driver, then Delivered.",
    ),
    (
        "Inventory", "desk",
        "Inventory, Stock, Stock In, Stock Out for the warehouses they are given.",
        "Keeps the catalogue, the serials and the shelf, and loads sheets of products. The store side of "
        "buying: receives goods, passes them through quality check, approves issues to departments.",
    ),
    (
        "Procurement and Procurement Head", "desk",
        "Pre-Requisitions, Purchase Requisition, Purchase Order, Vendors.",
        "Work approved requests: allocate stock, raise the purchase requisition, record vendor quotations, "
        "raise purchase orders and keep the vendor master.",
    ),
    (
        "Finance and Director", "desk",
        "Whatever their ticks give them.",
        "Roles the purchase approval matrix can name as a step. Empty until somebody is given one; "
        "whoever holds it decides that step.",
    ),
    (
        "Employee and the other departments", "all",
        "Pre-Requisitions, and what Roles &amp; Access gives them.",
        "Anybody can ask for something to be bought. Their manager confirms the need. Everything else is "
        "opened by a tick.",
    ),
]

# ---------------------------------------------------------------------------
# The journey of a deal
# ---------------------------------------------------------------------------

#: (title, who, what, what it leaves behind)
JOURNEY = [
    (
        "Add the customer", "Area Manager",
        "Company name, the person to talk to, their state and the customer type. The enquiry can be "
        "attached at the same time as a lead, with the company it is for and the product category.",
        "a customer record, and a lead at <b>New</b> — or at <b>Draft</b> if it was saved unfinished.",
    ),
    (
        "Work the lead", "Area Manager",
        "Log the call and move it on. Any later status may be picked — a customer who arrives knowing "
        "what they want is qualified on the first call. Going back is refused. <b>Lost</b> needs a reason.",
        "lead at <b>Contacted</b> or <b>Qualified</b>, every change in its own history with who and when.",
    ),
    (
        "Turn it into an opportunity", "Area Manager",
        "Any lead that is neither lost nor already converted can be converted; raising the opportunity is "
        "itself the act of qualifying it. Every field on the lead is carried across.",
        "lead <b>Converted</b>. Opportunity opens at <b>Qualification</b>.",
    ),
    (
        "Raise the proposal", "Area Manager",
        "Products come from the one catalogue. The unit price is read from the price list the customer "
        "type calls for — never from the form. Warranty is a line of its own, priced from the Warranty "
        "Terms master. One live proposal per opportunity: a second one is refused and names the first.",
        "proposal at <b>Draft</b>, like <code>QT-3250</code>. No approval is needed on a proposal.",
    ),
    (
        "Send it to the client", "Area Manager",
        "Send to Client is on the proposal list and on the proposal itself. The email can be saved as a "
        "draft and finished later; the PDF and the ticked annexures go with it.",
        "proposal <b>Sent</b>. Past its validity date it becomes <b>Expired</b> by itself.",
    ),
    (
        "Raise the sales order", "Area Manager",
        "Convert the proposal, or raise the order directly. Everything is carried over, including the "
        "terms and conditions, which can be added to or deleted while the order is a Draft. "
        "<b>Assigned To</b> is required: it starts as you and lists you and everybody below you, so a "
        "Zonal Head can hand a draft to an Area Manager, who fills it in. The Payment Terms carry the "
        "advance: change it and the balance in the same sentence follows. A PO cannot be dated after the order.",
        "order at <b>Draft</b>, like <code>SO-01917</code>.",
    ),
    (
        "Send the order for approval", "Creator, or above",
        "Only its creator, somebody above them in the reporting line, or a super admin — and the person "
        "it is assigned to, while it is a draft. The system reads the <b>advance</b> in the payment terms "
        "and asks whoever must sign, one at a time, by email: the Sales Order PDF and one-click Approve "
        "and Reject buttons go to the one whose turn it is.",
        "order at <b>Pending Approval</b>. An order with nobody to sign confirms straight away.",
    ),
    (
        "The signatures, in order", "AVP, CEO or Founder",
        "An advance above 0% goes to the AVP, then the CEO. No advance goes to the Founder. Whoever "
        "raised the order is taken off the levels they hold. Each approval moves the request one step; "
        "nobody can sign ahead of their turn. A rejection with its reason sends the order back to "
        "Draft, and any later change to what was approved sends it round again.",
        "order <b>Confirmed</b>. The terms are now locked, and the coordinator desk is told.",
    ),
    (
        "Raise the proforma invoice", "Area Manager",
        "Generate PI on the order: terms are taken from the order and cannot be retyped. Preview it, "
        "download it, or Send PI To Customer with the PDF attached.",
        "invoice <b>Generated</b>, then <b>Sent</b>. The order does not move — that is the desks' call.",
    ),
    (
        "Check the advance", "Business Coordinator",
        "On the order, record the advance received against the payment terms. On 0% terms, 0 is "
        "accepted. Above 0%, at least the calculated advance must be entered — short is refused and "
        "the order stays here. Accept it, or Hold the order with a reason.",
        "order <b>Advance Accepted</b>. A hold puts it <b>On Hold</b> with the reason.",
    ),
    (
        "Process the order", "Business Coordinator",
        "Process Order hands the order to Accounts, with the invoice details and the Sales Order PDF.",
        "order <b>Order Processed</b>, now in Accounts' queue.",
    ),
    (
        "Accounts verify the advance", "Accounts",
        "Record what came in and the date it was received (optional when nothing, or under ₹1, was "
        "received), and verify it. A rejection needs a reason.",
        "order <b>Payment Verified</b>, now on the production queue. A rejection puts it <b>On Hold</b>.",
    ),
    (
        "Production name every unit", "Production Tech Head",
        "Confirm the stock and start production, then enter the serial number of every unit going out. "
        "Each is checked against stock and belongs to that line's own product; the AI add-on and a "
        "warranty line are not units and ask for none. Mark the order ready.",
        "order <b>Procurement</b> (shown as In Production), then <b>Ready</b>.",
    ),
    (
        "Logistics send it out", "Logistics",
        "Upload the invoice copy, the insurance copy and the docket slip, then mark the order Dispatched. "
        "Out For Delivery needs the vehicle and the driver. Delivered is marked when it reaches the client.",
        "order <b>Dispatched</b>, <b>Out For Delivery</b>, <b>Delivered</b>. The shelf has dropped by "
        "exactly what went out, and the buyer is added to Customers.",
    ),
    (
        "Sign off the installation", "Area Manager",
        "The salesperson is on site with the client, so this step is theirs.",
        "order <b>Installed</b>, back with Accounts under “Awaiting Balance”.",
    ),
    (
        "Settle the balance and close it", "Accounts",
        "The remaining balance is recorded and Accounts close the order. The salesperson cannot close their own.",
        "order <b>Completed</b>. Nothing moves after this.",
    ),
]

#: The purchasing journey, from an employee's need to goods in hand.
BUYING = [
    (
        "Ask for something", "Any employee",
        "A pre-requisition for stock, a project, production, or Others (say which). What is needed, how "
        "many and by when — not the price. Procurement sets the price later.",
        "a pre-requisition with its own number, <b>Pending Approval</b> with the reporting manager.",
    ),
    (
        "The manager confirms the need", "Reporting manager",
        "Approve, Reject or send it back, each with the remark written on the page. Where the requester "
        "has no manager, the super admins decide. Nobody ever decides their own request.",
        "request <b>Approved</b>, now with procurement. A returned one is edited and sent again; "
        "both rounds stay on record.",
    ),
    (
        "Use what the store already holds", "Procurement",
        "Allocate stock: a table of the lines against what the store holds, and a store issue to the requester's "
        "department, with the quantity held in the store until it is handed over.",
        "stock held for the request, released again if it is rejected or cancelled.",
    ),
    (
        "Raise the purchase requisition for the rest", "Procurement",
        "What stock cannot cover goes on one purchase requisition, with estimated prices and one delivery "
        "address (a warehouse, or another address typed in parts and checked). Procurement can also raise "
        "a purchase requisition of its own.",
        "a purchase requisition, approved by amount: the bands are kept on Masters &gt; PR Approval Matrix.",
    ),
    (
        "Get quotes and choose the vendors", "Procurement",
        "Quotations from vendors are recorded against the request and compared. Choose a vendor per item, "
        "or split an item's quantity across vendors. One purchase order is made per vendor, each with its "
        "payment terms, delivery, warranty and transport. The vendor master holds who may be used: a "
        "vendor is verified and approved before anything is ordered from it.",
        "one draft purchase order per vendor; the total is shown against the project budget.",
    ),
    (
        "Approve the purchase order", "By amount",
        "The order runs the amount bands up the line and department of the procurement person who raised "
        "it, then finance, then the Founder for the largest. Whoever raised it never approves it. The PDF, "
        "in the Tally layout, can be downloaded only once it is approved.",
        "order <b>Approved</b>, then <b>Sent</b> by the team, then <b>Acknowledged</b> by the vendor.",
    ),
    (
        "Pay it, by instalment", "Procurement, then Accounts",
        "Procurement submits each instalment's cheque or transfer details. Accounts approve it, return it "
        "for correction, or mark it paid with the UTR, the date and the proof. Payment Approvals has a "
        "queue and a month calendar; a reminder goes out every day for each unpaid instalment until it is paid.",
        "each instalment <b>Pending</b>, <b>Submitted</b>, <b>Approved</b>, then <b>Paid</b>.",
    ),
    (
        "Receive it at the store", "Inventory",
        "Stock In: the receipt posts into quarantine, then the quality check passes what is good to the "
        "store and sets rejected and damaged goods aside. A line that is not in the catalogue can be "
        "added to it from the line, or received as non-stock.",
        "goods <b>Posted</b> into the shelf; a GRN sheet in the warehouse's own format.",
    ),
    (
        "Hand it to the person who asked", "Store, then the requester",
        "Goods bought for an allocated request are issued to the requester automatically once quality "
        "check passes, and the store approves the issue. The requester presses Goods Received.",
        "request <b>Completed</b>. A purchase order with goods still due for a requester cannot be closed.",
    ),
]

# ---------------------------------------------------------------------------
# Who signs a sales order, and which desk holds each stage
# ---------------------------------------------------------------------------

#: (raised by, and the advance, who has to sign in order, why)
APPROVAL_ROWS = [
    (
        "Below the AVP, advance above 0%",
        "AVP, then CEO",
        "The standard list for an order that carries an advance. The Founder is not asked.",
    ),
    (
        "Below the AVP, no advance (0%)",
        "Founder",
        "Nothing has been paid up front, so the call is the Founder's alone.",
    ),
    (
        "AVP, advance above 0%",
        "CEO",
        "The AVP's own level is taken off the list; the CEO signs alone.",
    ),
    (
        "AVP, no advance",
        "Founder",
        "The Founder's list has no AVP on it.",
    ),
    (
        "CEO, advance above 0%",
        "Nobody",
        "Both levels on the list are the CEO's own or below. The order confirms at once.",
    ),
    (
        "CEO, no advance",
        "Founder",
        "The Founder is above the CEO.",
    ),
    (
        "Founder, or a super admin",
        "Nobody",
        "The top of the line; a super admin stands outside the sales line.",
    ),
    (
        "A draft handed to a junior (Assigned To)",
        "The junior's own list",
        "Who signs is never less than the assignee's own authority needs: a Founder's, CEO's or AVP's draft "
        "handed to a junior asks the junior's chain, and the request is recorded as the assignee's.",
    ),
]

#: (order sitting at, held by, what that desk is being asked, moves to)
DESKS = [
    (
        "Confirmed", "Business Coordinator",
        "Record the advance received and check it against the payment terms. Accept it, or hold the order with the reason.",
        "Advance Accepted",
    ),
    (
        "Advance Accepted", "Business Coordinator",
        "The advance is accepted. Process the order to send it to Accounts.",
        "Order Processed",
    ),
    (
        "Order Processed", "Accounts",
        "Confirm the advance has been received against the proforma invoice, and the date it arrived.",
        "Payment Verified",
    ),
    (
        "Payment Verified", "Production",
        "Confirm the stock is available and start production.",
        "Procurement (shown as In Production)",
    ),
    (
        "Procurement", "Production",
        "Enter the serial number of every unit going out; each is checked against stock and issued when the order is marked ready.",
        "Ready",
    ),
    (
        "Ready", "Logistics",
        "Upload the invoice copy, the insurance copy and the docket slip, then mark the order dispatched.",
        "Dispatched",
    ),
    (
        "Dispatched", "Logistics",
        "Mark the order out for delivery once the courier has it on the last leg; the vehicle and driver are asked.",
        "Out For Delivery",
    ),
    (
        "Out For Delivery", "Logistics",
        "Mark the order delivered once it has reached the client.",
        "Delivered",
    ),
    (
        "Delivered", "Area Manager",
        "Sign off that it is installed and working on site.",
        "Installed",
    ),
    (
        "Installed", "Accounts",
        "Confirm the balance has been settled and close the order.",
        "Completed",
    ),
]

# ---------------------------------------------------------------------------
# Every status
# ---------------------------------------------------------------------------

STATUSES = {
    "Lead": [
        ("DRAFT", "Saved unfinished. In the list, but on nobody's queue and not counted as New.", "New, Lost"),
        ("NEW", "Written down. Nobody has spoken to them yet.", "any later status, Converted, Lost"),
        ("CONTACTED", "We have spoken to them.", "Qualified, Converted, Lost"),
        ("QUALIFIED", "Real budget, real requirement.", "Converted, Lost"),
        ("CONVERTED", "It became an opportunity. Set only by the conversion, never typed.", "— nothing"),
        ("LOST", "Dead, with a reason on the record.", "— nothing"),
    ],
    "Opportunity": [
        ("QUALIFICATION", "The deal is open.", "any later stage, Won or Lost"),
        ("REQUIREMENT", "We know exactly what they need.", "any later stage, Won or Lost"),
        ("DEMO", "They have seen it working.", "any later stage, Won or Lost"),
        ("PROPOSAL", "A proposal is with them.", "any later stage, Won or Lost"),
        ("NEGOTIATION", "Haggling over price or terms.", "Won or Lost"),
        ("WON", "They bought.", "— nothing"),
        ("LOST", "They did not buy, with a reason.", "— nothing"),
    ],
    "Proposal": [
        ("DRAFT", "Being written, and still editable.", "Sent, Expired"),
        ("SENT", "With the client. A sales order raised from it is what says they agreed.", "Expired"),
        ("EXPIRED", "Past its validity date — set by itself, on the Indian calendar. A new proposal may follow.", "— nothing"),
        ("PENDING_APPROVAL, ACCEPTED, REJECTED", "Kept so proposals from the old flow still read back. Nothing moves to them now.", "—"),
    ],
    "Sales order": [
        ("DRAFT", "Raised, not yet committed to. Terms can be added or deleted. The person it is assigned to may fill it in.", "Pending Approval, Confirmed (needs nobody), Cancelled"),
        ("PENDING_APPROVAL", "Waiting on the approval chain.", "Confirmed, Draft, Cancelled"),
        ("CONFIRMED", "Approved and real. With the business coordinator, for the advance check.", "Advance Accepted, On Hold, Cancelled"),
        ("ADVANCE_ACCEPTED", "The advance is checked against the terms and accepted. Ready to process.", "Order Processed, On Hold, Cancelled"),
        ("ORDER_PROCESSED", "Processed by the coordinator. With Accounts to verify the money.", "Payment Verified, On Hold, Cancelled"),
        ("PAYMENT_VERIFIED", "Accounts have seen the advance. With production.", "Procurement, On Hold, Cancelled"),
        ("PROCUREMENT", "In production: the serial of every unit is being entered and checked.", "Ready, On Hold, Cancelled"),
        ("READY", "Every unit named, stock in hand. With logistics.", "Dispatched, On Hold, Cancelled"),
        ("DISPATCHED", "It has left. The documents are on the order.", "Out For Delivery, On Hold, Cancelled"),
        ("OUT_FOR_DELIVERY", "With the courier on the last leg, vehicle and driver on the record.", "Delivered, On Hold, Cancelled"),
        ("DELIVERED", "It reached the client. The buyer is added to Customers.", "Installed, On Hold, Cancelled"),
        ("INSTALLED", "Working on site, signed off by the salesperson.", "Completed, On Hold, Cancelled"),
        ("COMPLETED", "Balance settled, closed by Accounts.", "— nothing"),
        ("ON_HOLD", "Something is wrong, with the reason on the record.", "any stage it had reached, or Cancelled"),
        ("CANCELLED", "Dead, with the reason on its history.", "— nothing"),
        ("RELEASED", "The old name for Dispatched, on orders raised before the desks existed.", "Delivered, Completed, On Hold, Cancelled"),
    ],
    "Proforma invoice": [
        ("DRAFT", "Being written.", "Generated, Cancelled"),
        ("GENERATED", "Issued. The figures are frozen.", "Sent, Cancelled"),
        ("SENT", "Emailed to the customer with the PDF attached.", "Cancelled"),
        ("CANCELLED", "Withdrawn — also what happens when the order's figures change after approval.", "— nothing"),
    ],
    "Approval request": [
        ("PENDING", "Waiting on whoever is at the current step.", "Approved, Rejected, Cancelled"),
        ("APPROVED", "Every step signed. The order is confirmed.", "— nothing"),
        ("REJECTED", "Somebody said no, with a reason. The order goes back to Draft.", "— nothing"),
        ("CANCELLED", "Withdrawn — for example because the order changed after it was raised.", "— nothing"),
        ("NOT_REQUIRED", "The order needed nobody's signature.", "— nothing"),
    ],
    "Pre-requisition and purchase requisition": [
        ("DRAFT", "Being written by the requester.", "Pending Approval, Cancelled"),
        ("PENDING_APPROVAL", "With the reporting manager (a purchase requisition: with its approvers by amount).", "Approved, Returned, Rejected"),
        ("RETURNED", "Sent back for correction. A new round starts when it is sent again; both stay on record.", "Pending Approval, Cancelled"),
        ("APPROVED", "The need is confirmed. With procurement.", "— worked by procurement"),
        ("REJECTED", "Refused, with a reason.", "— nothing"),
        ("CANCELLED", "Withdrawn, with a reason if it had been sent. Stock held for it is released.", "— nothing"),
    ],
    "Where procurement has got to with an approved request": [
        ("AWAITING_PROCUREMENT", "Approved, nobody has started.", "Assigned, In Progress"),
        ("ASSIGNED / IN_PROGRESS", "A procurement person has it.", "Quotation Collection, On Hold, Cancelled"),
        ("QUOTATION_COLLECTION", "Quotations are being asked for and recorded.", "Quotations Received"),
        ("QUOTATIONS_RECEIVED / COMPARISON_IN_PROGRESS", "Quotes are in; the vendors are being compared.", "PO Approval Pending"),
        ("PO_APPROVAL_PENDING", "A purchase order has been raised and waits on its approval.", "PO Generated"),
        ("PO_GENERATED", "Every line is on an approved purchase order.", "Completed"),
        ("COMPLETED", "Everything is in hand: for a request that went through stock allocation, when the requester has everything.", "— nothing"),
        ("ON_HOLD / CANCELLED", "Set by hand by procurement.", "—"),
    ],
    "Purchase order": [
        ("DRAFT", "Being written; the only state that can be edited on the order form.", "Pending Approval, Cancelled"),
        ("PENDING_APPROVAL", "Running the amount bands.", "Approved, Draft, Cancelled"),
        ("APPROVED", "Signed. The PDF may now be downloaded and payments may be submitted.", "Sent, Cancelled"),
        ("SENT", "Given to the vendor by the team.", "Acknowledged, Closed, Cancelled"),
        ("ACKNOWLEDGED", "The vendor has confirmed it.", "Closed, Cancelled"),
        ("PARTIALLY_RECEIVED / FULLY_RECEIVED", "Set by the goods receipt, never by hand.", "Closed"),
        ("CLOSED", "Finished. Refused while goods are still due for a requester.", "— nothing"),
        ("CANCELLED", "Withdrawn, with a reason if it had been sent.", "— nothing"),
    ],
    "Payment instalment of a purchase order": [
        ("PENDING", "Due on the schedule; nothing sent yet.", "Submitted"),
        ("SUBMITTED", "Procurement sent the cheque or transfer details.", "Approved, Returned"),
        ("RETURNED", "Accounts sent it back for correction.", "Submitted"),
        ("APPROVED", "Accounts agreed.", "Paid"),
        ("PAID", "Marked paid, with UTR, date and proof.", "— nothing"),
    ],
    "Vendor": [
        ("DRAFT", "Only the name is needed yet. Creating a complete vendor needs the fields the form marks required.", "Pending Verification (Submit)"),
        ("PENDING_VERIFICATION", "The documents are being checked.", "Approved, On Hold, Blocked"),
        ("APPROVED / ACTIVE", "May be quoted against and ordered from.", "On Hold, Blocked, Inactive"),
        ("ON_HOLD", "Paused. Cannot be quoted against or ordered from.", "Approved, Blocked, Inactive"),
        ("BLOCKED / INACTIVE", "Cannot be used until a person with the vendor approval tick changes it.", "Approved"),
    ],
    "Stock In (goods receipt)": [
        ("DRAFT", "Being written by the storekeeper.", "Submitted, Cancelled"),
        ("SUBMITTED", "Sent in. No stock has moved.", "Post receipt"),
        ("QC_PENDING", "Receipt posted: everything received sits in quarantine.", "Quality check"),
        ("POSTED", "Quality check done: accepted goods are on the shelf, rejected and damaged are set aside.", "— nothing"),
        ("CANCELLED", "Only before the receipt is posted.", "— nothing"),
    ],
    "Dispatch order, transfer and stock count": [
        ("Dispatch: DRAFT, PICKED, PACKED", "Reserve, pick and pack move nothing.", "the next, or Cancelled"),
        ("Dispatch: DISPATCHED, DELIVERED", "Commit is the only stock-out; delivery closes it.", "Delivered"),
        ("Transfer: DRAFT, SUBMITTED, APPROVED", "Approved by somebody other than the requester.", "Shipped"),
        ("Transfer: SHIPPED, RECEIVED", "In transit to the other warehouse of the same company; shortage or damage is written down on receipt.", "Received"),
        ("Count: OPEN, SUBMITTED, POSTED", "Blind count; approved by somebody other than the counter; each difference posts as an adjustment.", "Posted, Cancelled"),
    ],
}

# ---------------------------------------------------------------------------
# Tax, data model
# ---------------------------------------------------------------------------

GST_ROWS = [
    ("85285900", "Interactive flat panels, standees", "18%"),
    ("84714190", "75″ panels filed as data processing machines", "18%"),
    ("85291029", "OPS compute modules", "18%"),
    ("85258900", "Cameras and video bars", "18%"),
    ("85184000", "Microphones and array mics", "18%"),
    ("84733099", "Stands, frames and OPS upgrades", "18%"),
    ("85044090", "UPS and cabinet", "18%"),
    ("998719", "AMC and extended warranty (a service, so SAC)", "18%"),
]

#: (table, points at, what it carries)
TABLES = [
    ("sales_lead", "a customer, a company", "status (including Draft), creator, assignee, customer type, state, source, company, product category"),
    ("sales_opportunity", "one lead", "status, deal value, priority, product lines"),
    ("sales_quotation", "one opportunity", "the proposal: number, status, lines with HSN and warranty, totals, the saved or sent email"),
    ("sales_order, sales_order_line", "one opportunity", "order number, status, PO number and date, totals, advance %, payment terms, who it is assigned to (by person), company, terms and conditions, dispatch documents"),
    ("sales_proforma_invoice", "one sales order", "PI number, status, totals, amount paid, balance"),
    ("sales_approval", "an order, by id", "the steps, the current step, the advance it was raised on, who asked, who decided, the reason"),
    ("notifications, *_activity", "any document", "who needs telling, and what happened, by whom and when"),
    ("document_counter", "—", "one row per series (orders, invoices, GRNs, purchase orders…); only moves forward"),
    ("purchase_requisition, _item, _approval", "a requester, a project, a company", "the pre-requisition and the purchase requisition raised against it: lines, delivery address, approval steps by round"),
    ("vendor, vendor_quotation, quotation_collection", "a company", "who we buy from, their documents and bank details, what each quoted, and which quote was chosen"),
    ("purchase_order, _item, _payment, _approval", "a requisition, a vendor", "lines, terms, the schedule of instalments and each one's state, the approval steps"),
    ("goods_receipt, goods_receipt_line", "a purchase order or a dispatch", "what arrived, what passed quality check, what was set aside"),
    ("inventory_ledger, stock_balance, stock_serial", "a SKU, a warehouse and bin", "every movement, signed and never edited; the balance by company, warehouse, bin, SKU and stock status; one row per serial"),
    ("stock_document, _line", "a warehouse", "opening stock, adjustments, vendor returns and department issues, each prepared and approved by different people"),
    ("dispatch_order, _line, stock_reservation, gate_pass", "a sales order", "pick, pack and dispatch of reserved stock, and the gate pass made when goods leave"),
    ("stock_transfer, stock_count", "two warehouses, or one", "transfers through in-transit; cycle counts posted as adjustments"),
    ("locations, warehouse_bins, user_warehouses", "a company", "a warehouse is a location; each has STORE, QC and REJECT bins; who may work in it"),
    ("companies, user_companies, user_co_managers", "people", "the companies a person belongs to, and a second manager over one person"),
    ("app_setting", "—", "the approver lists, the purchase approval matrix, the stock ledger switch, the company profile"),
]

# ---------------------------------------------------------------------------
# Documents and emails
# ---------------------------------------------------------------------------

#: (document, what it looks like, where it goes)
DOCUMENTS = [
    (
        "Proposal",
        "Two pages in the business proposal format, branded from Masters (logo, photograph, copy). Lines with model, HSN, "
        "GST rate and amount; clauses that can be added, edited and removed; annexures chosen by the sender.",
        "Send to Client, from the list or the proposal. Can be saved as a draft first.",
    ),
    (
        "Sales Order PDF",
        "Laid out like the New Sales Order page: order information, organisation, contact, location, products, every "
        "total, terms. Whole rupees. No buttons. The copy for the CEO and the Founder adds an In Stock column, with "
        "“short by N” where the shelf cannot cover the line.",
        "Each approval request; the stage letters to the desks. Downloadable by the raiser's own AVP, the CEO, the "
        "Founder, Accounts, and a super admin.",
    ),
    (
        "Proforma Invoice",
        "The printed Tax Invoice form: seller, buyer and consignee with GSTIN, voucher grid, goods with HSN and tax, "
        "HSN-wise summary, amounts in words, bank details from Masters, the order's terms and the declaration. One A4 "
        "page. It bills the prices its sales order agreed, and prints a 0% advance as 0%.",
        "Attached to Send PI To Customer. Downloadable from the order and from the desks.",
    ),
    (
        "Purchase Order PDF",
        "The Tally layout: Invoice To, Consignee, Supplier, voucher grid, HSN and discount, input IGST or CGST and SGST, "
        "round-off, amount in words.",
        "Downloaded by procurement once the order is approved; refused before that, and for a cancelled order.",
    ),
    (
        "Purchase requisition PDF",
        "What is to be bought, what it is estimated at, where it goes and who has approved it. An internal paper.",
        "Download from the purchase requisition. Nothing on it goes to a vendor.",
    ),
    (
        "GRN sheet and gate pass",
        "Drawn as the warehouse's own GRN SHEET and Gate Pass workbooks: same columns, a number per company and financial "
        "year (2026-27/001…). The gate pass takes optional e-way bill number and transporter.",
        "Printed or downloaded from Stock In and from the dispatch order.",
    ),
    (
        "Export Data",
        "The whole list as an Excel file the server writes — every record the person sees, in their reporting line and "
        "the company picked at the top, not the page on screen.",
        "Leads, opportunities, proposals, sales orders, customers, users, vendors, pre-requisitions, purchase requisitions "
        "and purchase orders. The sales lists, vendors, purchase orders and pre-requisitions each have their own Export "
        "tick on Roles &amp; Access, checked on the route.",
    ),
]

#: (email, sent to, attachment)
EMAILS = [
    ("Approval request, with Approve and Reject", "only the approver whose turn it is", "Sales Order PDF"),
    ("Approved / Not approved", "the raiser and their line", "none"),
    ("Stage letters as an order lands on a desk", "the people staffing that desk; or the order's owner where it is nobody's desk (delivered, on hold, cancelled)", "Sales Order PDF"),
    ("Process Order — “ready to process”", "the accounts desk only (the bell still reaches the order's line)", "Sales Order PDF"),
    ("Proforma invoice to customer", "the addresses typed, each checked", "PI PDF and the chosen annexures"),
    ("Proposal to client", "the addresses typed", "Proposal PDF and annexures"),
    ("Payment reminder, daily", "procurement, Accounts and whoever raised the order, for each unpaid instalment", "none"),
    ("Welcome, and password reset", "the person", "none — a temporary password"),
]

# ---------------------------------------------------------------------------
# The guide for the sales floor
# ---------------------------------------------------------------------------

#: (title, where, what to do, what to watch for)
USING = [
    (
        "Add the customer, with the enquiry attached",
        "Customers → Add Customer",
        "Company name, the person you deal with, their state and the customer type. Tick the box to attach "
        "the enquiry as a lead, and say which company it is for and which product category.",
        "<b>Customer type</b> decides the price list for everything after: End Customer at end customer price, "
        "everybody else at the dealer transfer price. Whoever bought and was delivered to is added here by itself.",
    ),
    (
        "Work the lead",
        "Sales → Leads → open the row",
        "Log the call and move the status forward. Save as Draft if you are not finished — a draft is not on "
        "anybody's queue.",
        "<b>Lost</b> needs a reason. Going backwards is refused.",
    ),
    (
        "Turn it into an opportunity",
        "Sales → Opportunity → New → Select a Lead",
        "Everything on the lead is carried across. Add the products, the quantity, the deal value and the "
        "expected close date.",
        "Unit price and HSN are shown, not typed. Nobody is told how many are on the shelf here: any product "
        "with a price can be added.",
    ),
    (
        "Raise the proposal",
        "Sales → Proposal → New",
        "Pick the opportunity and the deal comes across. Adjust quantities, discounts, the warranty term and charges.",
        "One live proposal per opportunity. To change the price, edit the one that exists. A selling price typed "
        "above the list price takes no discount.",
    ),
    (
        "Send it to the client",
        "Send to Client on the proposal list or on the proposal",
        "The email opens with the covering letter, the PDF and the annexures. Save as Draft keeps it to finish later.",
        "No approval is needed for a proposal. It expires by itself on its validity date.",
    ),
    (
        "Raise the sales order",
        "Convert To Sales Order, or Sales → Sales Order → New",
        "Check the lines, the PO number and date, the payment terms and the terms and conditions. Choose "
        "<b>Assigned To</b>: you, or somebody below you who will fill it in.",
        "Changing the advance % in the Payment Terms rewrites the balance % beside it; nothing else you type is "
        "touched. A PO dated after the order is refused. The CEO and the Founder see “In Stock” beside each line. "
        "On the order page the list shows the Unit Price, the Discount and the Selling Price that comes to; quantity, "
        "discount and tax are read there and changed in <b>Edit Order</b>.",
    ),
    (
        "Send it for approval",
        "Send For Approval on the order",
        "The panel says who it is going to and why. Each approver gets an email with the Sales Order PDF and "
        "Approve / Reject buttons, one at a time.",
        "With nobody to sign it confirms at once. Rejected? It is back in Draft with the reason on the panel. "
        "<b>Any</b> change to what was approved — lines, charges, customer, addresses, PO, payment terms, advance, "
        "conditions, notes — sends it round again. Remarks, attachments and Assigned To do not.",
    ),
    (
        "Generate and send the proforma invoice",
        "Generate PI on the confirmed order",
        "Preview it, Download PI, or Send PI To Customer — the PDF is attached to the email. Only valid "
        "addresses are accepted.",
        "Terms come from the order and cannot be retyped on the PI. The invoice bills the prices the order agreed.",
    ),
    (
        "Watch the desks",
        "The order → status timeline",
        "The coordinator checks the advance and processes the order; Accounts verify it; production names every "
        "serial; logistics send it out and mark it delivered. Each stage is on the order's history with who and when.",
        "Stock comes off the shelf at Dispatched, not before. You watch: only the desk that holds a stage can move it.",
    ),
    (
        "Sign off the installation",
        "The order, once it is Delivered",
        "You are on site with the client, so this step is yours. Accounts then close the order when the balance is in.",
        "You cannot close your own order.",
    ),
    (
        "Ask for something to be bought",
        "Procurement → Pre-Requisitions → New",
        "Choose Stock, Project, Production or Others (and say what). List what you need, how many and by when; "
        "your manager confirms it. The form shows the number the request will get.",
        "Price is not yours to type — procurement sets it. Once goods are in, press <b>Goods Received</b> to close it.",
    ),
]

#: (you are stuck on, what is going on)
STUCK = [
    (
        "My order confirmed without going to anyone",
        "Nobody was left to sign: you are the top of the list for it (a CEO's own order with an advance, a "
        "Founder's, a super admin's).",
    ),
    (
        "My approved order went back to Draft",
        "Something it was approved for was changed while the approval was live: lines, charges, customer, addresses, "
        "PO, payment terms, advance, conditions or notes. Send it for approval again; any PI raised on the old "
        "figures was cancelled.",
    ),
    (
        "I cannot see the Edit buttons on an order",
        "You are only allowed to read it: you are the person it is assigned to and it is no longer a draft, or you "
        "were let in to read it. The server says so on every order and refuses the change either way.",
    ),
    (
        "I cannot send this order for approval",
        "Only its creator, somebody above the creator in the reporting line, or a super admin can — and the person "
        "it is assigned to, while it is a draft. A desk cannot.",
    ),
    (
        "Assigned To will not take a name",
        "The list is you and everybody below you. A name that two active people share cannot be chosen.",
    ),
    (
        "I cannot see how many are in stock",
        "The shelf figure is shown only to the CEO, the Founder, a super admin, and the production and logistics "
        "desks on their own screens. The server does not send it to anybody else.",
    ),
    (
        "The coordinator's Accept stays grey",
        "Above 0% terms the advance entered must be at least the calculated amount. The panel says how much is short.",
    ),
    (
        "My new name was refused on my profile",
        "Another person — or a leaver — already has that full name, or it is a colleague's whole name typed into the "
        "first-name box. The message says so.",
    ),
    (
        "I cannot type a unit price",
        "It comes from the price list your customer type calls for. Negotiate with the discount instead. A selling "
        "price above the list price is allowed and takes no discount.",
    ),
    (
        "I cannot change the quantity, discount or tax on the order page",
        "They are read there and changed in Edit Order, which saves the whole order and works out every total again. "
        "Edit Order is on the page whenever you may edit the order. Only the remove-line bin is left in a row.",
    ),
    (
        "I cannot raise a second proposal",
        "There is already a live one on that opportunity; the message names it. Edit that one.",
    ),
    (
        "In-Stock will not save",
        "In-Stock must equal the number of serials listed, except for a product type that is ticked “Serial number "
        "not needed” on Masters. The message says how many to add or remove.",
    ),
    (
        "The warehouse is not moving my order",
        "It is on whichever desk the timeline shows. Until the coordinator accepts the advance and processes it, and "
        "Accounts verify the money, production never sees it.",
    ),
    (
        "I cannot download a purchase order",
        "The PDF is only made once the order is approved, and the button says why until then.",
    ),
    (
        "I am asked to change my password",
        "You signed in with an emailed temporary password. Choose your own and everything opens.",
    ),
]

# ---------------------------------------------------------------------------
# Where the work stands
# ---------------------------------------------------------------------------

#: (walked through, what was seen, result). Only what was walked by hand.
BY_HAND = [
    (
        "The order page's product list, 2 January",
        "On a draft order (SO-03784) in the development app: the list shows Unit Price, Discount and a Selling Price "
        "beside it; a line whose price was stored as the rate now shows the rate, not 0; quantity, discount and tax are "
        "plain text with only the remove-line bin left in the row; Edit Order still has them editable (nothing saved). "
        "At phone width the table scrolls inside its own box. Not yet looked at on the live site, signed in.",
        "Passed",
    ),
    (
        "The order page as the person an order is assigned to",
        "Edit Order, Send For Approval and the rest are on the page while the order is a Draft, and gone once it is "
        "Pending Approval. The assigned person's name shows on the page and on the Edit form.",
        "Passed",
    ),
    (
        "New Sales Order and Edit Order, Payment Terms",
        "Changing 30% to 70% in the terms rewrites the balance beside it to 30%; editing the balance or another word "
        "leaves the rest as typed and the cursor where it was; the helper line under the box is gone.",
        "Passed",
    ),
    (
        "The release to the live site, 30 December",
        "Both deploy pipelines green; schema and release steps already in place; the site and the health check answer "
        "200; the signed-out calls to users, profile, a fulfilment order, dispatch availability and order assignees all "
        "answer 401.",
        "Passed",
    ),
]

#: (head, body). Grouped in the order the document lists them.
DONE = {
    "The order runs through four desks": [
        (
            "Approved orders go Coordinator, Accounts, Production, Logistics, Delivered",
            "The single inventory desk is gone. The Business Coordinator checks the advance and processes the order; "
            "Accounts verify the money; Production confirm stock and name the serial of every unit; Logistics upload the "
            "documents and send it; the salesperson signs off the installation and Accounts close it. Every desk reads "
            "like the order and has Approved and Rejected history. Out For Delivery asks the vehicle and the driver.",
        ),
        (
            "Accounts enter the date the money came in",
            "Required when an advance was received; optional when nothing, or under ₹1 of rounding, was. Accounts can "
            "download the Sales Order and the PI they work against.",
        ),
        (
            "The coordinator reads orders that are still waiting for approval",
            "Read only: no editing, no invoicing, no sending.",
        ),
    ],
    "Who signs, by the advance payment (30 December)": [
        (
            "Approval follows the advance, not the customer type or the discount",
            "An advance above 0% goes to the AVP then the CEO; no advance goes to the Founder. Whoever raised the order "
            "is taken off the levels they hold. The two lists are kept on Masters &gt; Sales Order Approval, opened and "
            "saved only by a holder of the new tick, which a super admin alone can hand out. Orders already waiting "
            "were moved onto the rule at the release, writing to whoever they are now with.",
        ),
        (
            "Any edit while approval is live sends the order round again",
            "Customer, addresses, PO, payment terms, advance, conditions, notes, and (as before) lines and charges. "
            "Remarks, attachments and Assigned To are not changes to what was agreed.",
        ),
        (
            "Assigned To is required, and the assigned person fills in a draft",
            "A higher person hands a draft to someone below, who fills it in and sends it up by the same steps. The "
            "assignee opens the order at every stage but edits it only while it is a Draft, and can never delete or "
            "cancel it. The server tells the page whether the reader may edit, so the buttons are left off for a reader.",
        ),
        (
            "The coordinator takes the full advance",
            "0 is accepted at 0% terms; above 0% at least the calculated amount must be entered.",
        ),
        (
            "Only a creator, or somebody above them, sends an order up",
            "The chain is worked out for the creator, so a superior sending it up no longer leaves it stuck.",
        ),
        (
            "Payment terms keep their balance in step",
            "Change the advance % in the text and the balance % beside it follows, on New and Edit order.",
        ),
    ],
    "Selling and pricing": [
        (
            "Warranty is priced from the Warranty Terms master only",
            "Each term is a line of its own. The per-product warranty rates, which charged the same cover twice, are "
            "gone, so the total on the form is the lines. The AI add-on for interactive panels is priced on the same master.",
        ),
        (
            "The price you type is the price billed",
            "A typed selling price keeps every decimal of the discount it works out to, shown to two places, so the line "
            "bills exactly what was typed. A price above the list price takes no discount. The proforma bills the prices "
            "its order agreed, and prints a 0% advance as 0%.",
        ),
        (
            "A new proposal format",
            "Two pages in the business proposal layout, branded from Masters; clauses can be added, edited and removed.",
        ),
        (
            "Customers made by delivery",
            "A delivered order adds its buyer to Customers; from there the last order can be duplicated or a new one "
            "started. The customer list is searched and paged by the server.",
        ),
        (
            "Several companies, one installation",
            "A company switcher at the top. Leads, opportunities, proposals and sales orders carry a company; companies "
            "in the same Sales Group (Noida and Bangalore) share them, Makerspace Masters and any other do not. A lead "
            "chooses its product category from the types given to its company.",
        ),
        (
            "Photos and the rest of the paperwork",
            "JPG, PNG and WEBP attach to leads, opportunities and orders; an uploaded GST, PAN or COI shows in its own "
            "box; every GSTIN field checks the state code and check digit as you type.",
        ),
    ],
    "Buying": [
        (
            "Pre-requisition to purchase requisition to purchase order",
            "Raised by any employee, confirmed by their manager, allocated from stock where the store has it, bought "
            "from vendors for the rest, approved by amount, paid by instalment, received at the store and handed to "
            "whoever asked. Screens follow the design for every role.",
        ),
        (
            "Vendor-wise purchase orders",
            "One per vendor from a comparison, an item's quantity split across vendors, each with its payment terms, "
            "delivery, warranty and transport. A New Purchase Order form raises one directly.",
        ),
        (
            "Accounts approve every payment",
            "Payment Approvals has a queue and a month calendar; each instalment is approved, returned or marked paid "
            "with its UTR and proof; a reminder goes every day until it is paid.",
        ),
        (
            "Vendors as designed",
            "Fields as the design, Add From Excel, bank details filled from the IFSC, GST number or Aadhaar with PAN by "
            "registration type, and a vendor is verified before it can be used.",
        ),
    ],
    "Stock and the warehouse": [
        (
            "Warehouses, a stock ledger, goods receipt, dispatch, transfers, returns and counts",
            "Stock lives in one immutable ledger per company, warehouse, bin and product; receipts land in quarantine "
            "until quality check; every screen sits under Inventory, Stock, Stock In and Stock Out, with store access by "
            "role. GRN sheets and gate passes are drawn in the warehouse's own Excel layouts.",
        ),
        (
            "Stock Out shows where stock went",
            "Issued Units, Issued to Departments, Returned to Vendors and Written Off, each with figures and an "
            "Awaiting Approval tab.",
        ),
        (
            "Serial and ECP rate follow the type",
            "Category groups and product types can be ticked “Serial number not needed” and “ECP rate not needed”; the "
            "forms and the Excel upload follow. A group's name must be unique.",
        ),
    ],
    "People, access and mail": [
        (
            "Roles &amp; Access lists every permission",
            "Under its page, with several roles per person; ticks the server never checked are no longer offered; "
            "Projects, vendor Add From Excel and every Export Data have their own tick.",
        ),
        (
            "Mail goes to the person whose turn it is",
            "The Founder no longer receives a letter at every fulfilment stage; the bell still reaches the owner and the "
            "reporting line. Where nobody with an address can be written to, the log says so.",
        ),
        (
            "People",
            "Add users from an Excel sheet, a second reporting manager shown on the Users list, a one-time welcome "
            "email a super admin can send, and no two people may hold the same name.",
        ),
    ],
    "The order page (2 January)": [
        (
            "A Selling Price column beside the Unit Price",
            "The product list on the order page shows the unit price less the discount, worked out with the same helper "
            "as the order form and the proposal, so the three cannot disagree. A line sold above its list price has no "
            "discount, so it reads the same as its unit price.",
        ),
        (
            "Quantity, discount and tax are read on the order page and changed in Edit Order",
            "They are plain text for every status. Edit Order saves the whole order and works out every total again, and "
            "it shows under the same conditions the page's own controls did, so nobody who could change a line loses "
            "the way to. The remove-line bin is unchanged.",
        ),
    ],
}

#: (head, body). What was found, and fixed, since the last issue.
FIXED = [
    (
        "Attachments opened for anyone with the link",
        "Aadhaar, PAN, cheques and purchase orders were served from an open folder. They are now read only by a "
        "signed-in person the server lets in.",
    ),
    (
        "Anybody signed in could send any order for approval, and permissions came from the login token",
        "Now only a creator or somebody above, and permissions are read from the account on every request, so a tick "
        "taken off a role stops at once.",
    ),
    (
        "Open user and role lookups",
        "Three routes answered with no login and nothing called them; they are gone, and the role list shows only roles "
        "below the caller.",
    ),
    (
        "A person could take a colleague's name, and adding a user needed only the right to read users",
        "A name is refused if another person (or leaver) has it, in any spelling, on the profile, the Users screen and "
        "the bulk upload, under one lock so two people cannot take it at once. Adding a user now needs its own tick.",
    ),
    (
        "Shelf figures reached people who should not see them",
        "The picker, the order PDF, the fulfilment view, the stage letter and the dispatch clerk's view now send stock "
        "only to the people allowed it.",
    ),
    (
        "Editing an order erased its attachments",
        "The edit form never loaded them, so saving sent an empty list. A proposal's edit lost the stored file key. Both keep them.",
    ),
    (
        "An order total on the form differed from the saved one",
        "Warranty cover was charged on the line and again as its own line: 1,00,300 typed, 1,09,386 stored on SO-00712. "
        "Cover is priced once, from the master.",
    ),
    (
        "Production asked for a serial on the AI add-on and on a warranty",
        "They are not units. The desk now lists only the lines that need one.",
    ),
    (
        "The PI printed “30% Advance” on an order with none, and an AI line at 0.00",
        "Both read today's price or a default instead of the order's. The PI bills what the order agreed.",
    ),
    (
        "An inventory product could not be saved with every serial removed",
        "It now saves at zero and the removed serials appear on Stock Out.",
    ),
    (
        "The notification panel ran off a phone screen, and lists scrolled twice",
        "The panel sits under the navbar on a phone; a list grows with its rows and the page scrolls once.",
    ),
    (
        "Unit Price showed 0 on orders whose price is stored as the rate",
        "An order raised from an opportunity or through the API can keep a line's price as its rate with a price of "
        "nought. The total was right, because the server reads the rate, but the order page stopped at the nought and "
        "showed the line as free. It now reads the rate, as the server and the Accounts desk already do.",
    ),
    (
        "The quantity buttons on the order page saved but the quantity did not change",
        "A saved line keeps its quantity twice, as qty and quantity_case. The buttons changed only one and the server "
        "reads the other first, so the old quantity was written back under a “saved” message. The buttons are gone; "
        "Edit Order, which saves the whole order, is the one place a quantity is changed.",
    ),
]

#: (head, body). What is waiting on a person.
WAITING = [
    (
        "Check the 30 December release as a signed-in person",
        "The pipelines and the signed-out checks passed. Walk one order through as an Area Manager, the coordinator and "
        "Accounts on the live site to see the new rules working there.",
    ),
    (
        "Look at the order page on the live site, signed in",
        "The two order-page changes of 2 January were checked in the development app only. Open a draft order and see "
        "the Selling Price column, and quantity, discount and tax as plain text with Edit Order beside them.",
    ),
    (
        "A decision: should a line's Tax % drive the order's GST?",
        "A line's Tax % is saved, but GST is one rate for the whole order (18% by default), so changing a line's tax "
        "does not change the Estimated GST or the total, on the order page or in Edit Order. The proforma invoice's "
        "HSN table can use a line's own rate, so an order total and its invoice could disagree. Either the line tax "
        "drives the GST total, or the Tax box becomes read-only. Jira SS-114.",
    ),
    (
        "The live super admin login changed on 30 December",
        "It is now <span class='mono'>support@synergy-sync.com</span>; the old mailinator account and the extra super "
        "admin are gone. Sign in, change the password, try Forgot password, and tell the team to stop using the old "
        "login. Do not run <span class='mono'>sync_all_databases.py</span> on the live server: it would recreate the old account.",
    ),
    (
        "Five older checks fail, in three suites",
        "They failed the same way before this work began (see section 12). They should be looked at, not left.",
    ),
    (
        "A decision: which edits reopen an approval",
        "Customer, address, PO, terms and notes reopen an order only while its approval is live — waiting, or approved "
        "and not yet taken up by the coordinator — so that an address fix on a dispatched order does not drag it to "
        "Draft and cancel its invoice. Lines and charges reopen it at any stage, as before. Please confirm that is what you want.",
    ),
    (
        "Known gaps, reported and not fixed",
        "A warehouse clerk with the dispatch ticks can open an approved order of any company. A reopened order keeps "
        "its reservations and open dispatch orders. Lead and customer imports and the PI's Assigned To still find a "
        "person by the older name match. A desk letter goes to whoever holds the desk role even if their desk tick is "
        "off. Two rows in one sheet with the same new name both preview fine. A sent invoice's advance can still be "
        "edited after approval, and an order On Hold can resume into any stage. Workflows, product types and category "
        "groups still let “create” include “read”.",
    ),
    (
        "The stock ledger is behind a switch",
        "Dispatch orders, gate passes, transfers and counts run only when the setting <span class='mono'>stock_ledger_live</span> "
        "is on; it is off on the development database. Loading the opening stock and switching it on is a go-live "
        "decision, with <span class='mono'>docs/INVENTORY_MODULE.md</span> as the plan.",
    ),
    (
        "One-time data fills",
        "Giving old sales records their company, and making customers of orders delivered before 14 December, were run on "
        "the development database when they were built, and each has a dry run first. Confirm they have been run on live before relying on them.",
    ),
]


def esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


CSS = """
@page { size: A4; margin: 18mm 16mm 20mm; }
* { box-sizing: border-box; }

body {
  font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
  font-size: 10.5pt; line-height: 1.48; color: #1f2937; margin: 0;
}

h1 { font-size: 30pt; line-height: 1.15; margin: 0 0 14px; color: #1e3a8a; }
h2 { font-size: 17pt; margin: 0 0 4px; color: #111827; page-break-after: avoid; }
h3 { font-size: 12pt; margin: 24px 0 8px; color: #111827; page-break-after: avoid; }
h2 .n { color: #2563eb; margin-right: 8px; }
p { margin: 0 0 10px; }

.lede { color: #6b7280; font-size: 11pt; margin: 0 0 14px; }
.rule { width: 56px; height: 5px; background: #2563eb; margin-bottom: 26px; }

.cover { padding-top: 56px; }
.cover .sub { font-size: 12.5pt; color: #4b5563; line-height: 1.6; margin-bottom: 64px; }

.meta { border-top: 1px solid #d1d5db; padding-top: 12px; font-size: 9.5pt; }
.meta div { margin-bottom: 3px; }
.meta b { color: #1e3a8a; display: inline-block; min-width: 92px; vertical-align: top; }
.meta .v { display: inline-block; width: calc(100% - 100px); vertical-align: top; }

.toc { margin-top: 20px; font-size: 10pt; }
.toc div { padding: 5px 0; border-bottom: 1px dotted #d1d5db; }
.toc .n { color: #6b7280; display: inline-block; width: 22px; }
.toc .t { color: #374151; }
.toc .d { color: #9ca3af; }

section { page-break-before: always; }
section.cover { page-break-before: avoid; }
section.cont { page-break-before: avoid; margin-top: 30px; }

table { width: 100%; border-collapse: collapse; margin: 10px 0 16px; font-size: 9.5pt; }
th { background: #f3f4f6; text-align: left; font-weight: 600; color: #374151;
     padding: 7px 9px; border-bottom: 1px solid #d1d5db; }
td { padding: 7px 9px; border-bottom: 1px solid #e5e7eb; vertical-align: top; }
td.num, th.num { text-align: right; }
tr { page-break-inside: avoid; }
table.keep { page-break-inside: avoid; }
tr.sub td { border-top: 1px solid #9ca3af; border-bottom: none; }

code, .mono { font-family: "SFMono-Regular", Menlo, Consolas, monospace;
              font-size: 9pt; color: #374151; }

.note { border-left: 3px solid #2563eb; background: #eff6ff;
        padding: 11px 14px; margin: 14px 0; page-break-inside: avoid; }
.note.warn { border-left-color: #ea580c; background: #fff7ed; }
.note.good { border-left-color: #16a34a; background: #f0fdf4; }
.note > b:first-child { display: block; margin-bottom: 3px; }

.pill { display: inline-block; padding: 1px 7px; border-radius: 9px;
        font-size: 8pt; font-weight: 600; }
.pill.all { background: #e0e7ff; color: #3730a3; }
.pill.floor { background: #dbeafe; color: #1e40af; }
.pill.desk { background: #dcfce7; color: #166534; }
.pill.ok { background: #dcfce7; color: #166534; }
.pill.bad { background: #fee2e2; color: #991b1b; }

.headline { font-size: 15pt; font-weight: 700; color: #111827; }

ul { margin: 0 0 12px; padding-left: 18px; }
li { margin-bottom: 6px; }

.item { margin-bottom: 11px; page-break-inside: avoid; }
.item b { color: #111827; }

.step { display: flex; gap: 10px; margin-bottom: 13px; page-break-inside: avoid; }
.step .no { flex: 0 0 22px; height: 22px; border-radius: 50%; background: #2563eb;
            color: #fff; font-size: 9pt; font-weight: 700; text-align: center;
            line-height: 22px; }
.step .body { flex: 1; }
.step .who { display: inline-block; background: #eef2ff; color: #3730a3;
             border-radius: 4px; padding: 1px 7px; font-size: 8pt;
             font-weight: 600; margin-left: 6px; vertical-align: 2px; }
.step .after { font-size: 9pt; color: #6b7280; margin-top: 2px; }
.step .after b { color: #374151; }
.step h4 { margin: 0 0 3px; font-size: 11pt; color: #111827; }

.flow { display: flex; gap: 7px; margin: 16px 0 6px; }
.flow .box { flex: 1; border: 1px solid #c7d2fe; background: #eef2ff;
             border-radius: 7px; padding: 9px 6px; text-align: center;
             font-size: 8.5pt; }
.flow .box b { display: block; font-size: 9.5pt; margin-bottom: 2px; hyphens: none; }
.flow .box.now { border-color: #ea580c; background: #fff7ed; }
.flow .box.done { border-color: #86efac; background: #f0fdf4; }
.flow .box.todo { border-color: #d1d5db; background: #f9fafb; color: #6b7280; }
.flow.tight { gap: 5px; }
.flow.tight .box { padding: 8px 4px; font-size: 8pt; }
.flow.tight .box b { font-size: 8.8pt; }

.cap { font-size: 8.5pt; color: #9ca3af; margin-top: 2px; }

.step .where { font-size: 8.5pt; color: #2563eb; font-weight: 600;
               margin: 0 0 4px; }
.step .watch { font-size: 9pt; color: #6b7280; margin: 0;
               border-left: 2px solid #e5e7eb; padding-left: 8px; }
.step .watch b { color: #374151; }
.foot { margin-top: 28px; padding-top: 10px; border-top: 1px solid #e5e7eb;
        font-size: 8.5pt; color: #9ca3af; }
"""


def _n(value, plain="count not recorded"):
    return plain if value is None else f"{value}"


def suites_table(rows) -> str:
    body = "".join(
        f"<tr><td><b>{esc(name)}</b><br><span class='mono'>{esc(f)}</span></td>"
        f"<td>{esc(what)}</td><td class='num'>{n}</td><td class='num'>{esc(when)}</td></tr>"
        for name, f, what, n, when in rows
    )
    total = sum(r[3] for r in rows)
    return (
        "<table><thead><tr><th style='width:27%'>Suite</th><th>What it proves</th>"
        "<th class='num' style='width:9%'>Checks</th><th class='num' style='width:11%;white-space:nowrap'>Last run</th></tr></thead>"
        f"<tbody>{body}"
        f"<tr class='sub'><td><b>Subtotal</b></td><td></td><td class='num'><b>{total}</b></td><td></td></tr></tbody>"
        "</table>"
    )


def failures_table() -> str:
    body = "".join(
        f"<tr><td><b>{esc(name)}</b><br><span class='mono'>{esc(f)}</span></td>"
        f"<td>{esc(what)}</td><td class='num'>{passed}</td>"
        f"<td class='num'><span class='pill bad'>{failed} failed</span></td></tr>"
        for name, f, passed, failed, what in OLDER_FAILURES
    )
    return (
        "<table><thead><tr><th style='width:27%'>Suite</th><th>What fails</th>"
        "<th class='num' style='width:9%'>Passed</th><th class='num' style='width:12%'>Failed</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def recorded_table(rows) -> str:
    body = "".join(
        f"<tr><td><b>{esc(name)}</b></td><td><span class='mono'>{esc(f)}</span></td>"
        f"<td class='num'>{_n(n, 'passed, not counted')}</td><td class='num'>{esc(when)}</td></tr>"
        for name, f, n, when in rows
    )
    return (
        "<table><thead><tr><th style='width:30%'>Suite</th><th>File</th>"
        "<th class='num' style='width:17%'>Last recorded</th><th class='num' style='width:11%'>On</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def by_hand_table() -> str:
    body = "".join(
        f"<tr><td><b>{esc(what)}</b></td><td>{seen}</td><td><span class='pill ok'>{esc(res)}</span></td></tr>"
        for what, seen, res in BY_HAND
    )
    return (
        "<table><thead><tr><th style='width:26%'>Walked through</th><th>What was seen</th>"
        "<th style='width:9%'>Result</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def roles_table() -> str:
    rows = "".join(
        f"<tr><td><b>{esc(role)}</b><br>"
        f"<span class='pill {'all' if tag in ('everything', 'all') else ('desk' if tag == 'desk' else 'floor')}'>"
        f"{esc(tag)}</span></td><td>{menu}</td><td>{does}</td></tr>"
        for role, tag, menu, does in ROLES
    )
    return (
        "<table><thead><tr><th style='width:19%'>Role</th>"
        "<th style='width:27%'>Works in</th>"
        "<th>What is theirs to do</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def steps(rows) -> str:
    return "".join(
        f"<div class='step'><div class='no'>{i}</div><div class='body'>"
        f"<h4>{esc(title)}<span class='who'>{esc(who)}</span></h4>"
        f"<p style='margin:0'>{body}</p>"
        f"<p class='after'><b>After this:</b> {after}</p>"
        "</div></div>"
        for i, (title, who, body, after) in enumerate(rows, 1)
    )


def approval_table() -> str:
    rows = "".join(
        f"<tr><td><b>{esc(raised)}</b></td><td>{esc(who)}</td><td>{esc(why)}</td></tr>"
        for raised, who, why in APPROVAL_ROWS
    )
    return (
        "<table><thead><tr><th style='width:28%'>Raised by, and the advance</th>"
        "<th style='width:22%'>Who has to sign, in this order</th>"
        "<th>Why</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def desks_table() -> str:
    tone = {"Accounts": "desk", "Production": "desk", "Logistics": "desk",
            "Business Coordinator": "desk", "Area Manager": "all"}
    rows = "".join(
        f"<tr><td>{esc(at)}</td>"
        f"<td><span class='pill {tone.get(held, 'floor')}'>{esc(held)}</span></td>"
        f"<td>{esc(asked)}</td><td>{esc(to)}</td></tr>"
        for at, held, asked, to in DESKS
    )
    return (
        "<table><thead><tr><th style='width:16%'>Order sitting at</th>"
        "<th style='width:17%'>Held by</th><th>What that desk is being asked</th>"
        "<th style='width:17%'>Moves to</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def status_tables() -> str:
    out = []

    for kind, rows in STATUSES.items():
        body = "".join(
            f"<tr><td><b class='mono'>{esc(s)}</b></td><td>{esc(words)}</td>"
            f"<td>{esc(moves)}</td></tr>"
            for s, words, moves in rows
        )
        out.append(
            f"<h3>{esc(kind)}</h3>"
            "<table><thead><tr><th style='width:25%'>Status</th>"
            "<th>In plain words</th><th style='width:25%'>Can move to</th>"
            "</tr></thead>"
            f"<tbody>{body}</tbody></table>"
        )

    return "".join(out)


def gst_table() -> str:
    rows = "".join(
        f"<tr><td class='mono'>{esc(c)}</td><td>{esc(d)}</td>"
        f"<td class='num'>{esc(r)}</td></tr>"
        for c, d, r in GST_ROWS
    )
    return (
        "<table class='keep'><thead><tr><th style='width:18%'>HSN</th><th>What it covers</th>"
        "<th class='num' style='width:12%'>GST</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def tables_table() -> str:
    rows = "".join(
        f"<tr><td class='mono'>{esc(t)}</td><td>{esc(p)}</td><td>{esc(c)}</td></tr>"
        for t, p, c in TABLES
    )
    return (
        "<table><thead><tr><th style='width:27%'>Table</th><th style='width:19%'>Points at</th>"
        "<th>What it carries</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def documents_table() -> str:
    rows = "".join(
        f"<tr><td><b>{esc(d)}</b></td><td>{what}</td><td>{where}</td></tr>"
        for d, what, where in DOCUMENTS
    )
    return (
        "<table><thead><tr><th style='width:16%'>Document</th><th>What it looks like</th>"
        "<th style='width:31%'>Where it goes</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def emails_table() -> str:
    rows = "".join(
        f"<tr><td>{esc(e)}</td><td>{esc(to)}</td><td>{esc(a)}</td></tr>"
        for e, to, a in EMAILS
    )
    return (
        "<table><thead><tr><th style='width:30%'>Email</th><th>Sent to</th>"
        "<th style='width:22%'>Attachment</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def using_steps() -> str:
    """The hands-on guide: screen, what to do, what to watch for."""

    return "".join(
        f"<div class='step'><div class='no'>{i}</div><div class='body'>"
        f"<h4>{esc(title)}</h4>"
        f"<p class='where'>{where}</p>"
        f"<p style='margin:0 0 4px'>{what}</p>"
        f"<p class='watch'>{watch}</p>"
        "</div></div>"
        for i, (title, where, what, watch) in enumerate(USING, 1)
    )


def stuck_table() -> str:
    rows = "".join(
        f"<tr><td><b>{question}</b></td><td>{answer}</td></tr>"
        for question, answer in STUCK
    )
    return (
        "<table><thead><tr><th style='width:34%'>If you are stuck on\u2026</th>"
        "<th>What is going on</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def items(pairs) -> str:
    return "".join(f"<div class='item'><b>{h}</b> {b}</div>" for h, b in pairs)


def done_groups() -> str:
    return "".join(f"<h3>{esc(group)}</h3>{items(rows)}" for group, rows in DONE.items())


REFUSALS = [
    ("Send an order up for approval as somebody who is neither its creator nor above them", "Refused"),
    ("Edit an order as the person it is assigned to, once it is past Draft", "Refused — the order is no longer a draft"),
    ("Delete or cancel an order as the person it is assigned to", "Refused"),
    ("Confirm an order nobody has signed", "Refused, naming who still has to sign"),
    ("Accept a short advance on terms above 0%", "Refused; the order stays with the coordinator"),
    ("Rename yourself to a colleague's name, in any spelling, or hold a leaver's", "Refused, saying whose it is"),
    ("Add a user with only the right to read users", "Refused"),
    ("Ask the server for the shelf figure as a salesperson", "Not sent at all"),
    ("Open an order as a warehouse clerk while it is a draft or waiting for approval", "Not found"),
    ("Commit a dispatch while its order is not approved", "Refused"),
    ("Use an email Approve link twice, or alter it", "Refused"),
    ("Keep working after a tick is taken off your role", "Refused at the next request"),
]


def refusals_table() -> str:
    rows = "".join(f"<tr><td>{esc(a)}</td><td>{esc(b)}</td></tr>" for a, b in REFUSALS)
    return (
        "<table><thead><tr><th>Somebody tries to\u2026</th><th style='width:38%'>What happens</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


HTML = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Synergy CRM — Flow, Data Model and Status</title>
<style>{CSS}</style></head>
<body>

<section class="cover">
  <div class="rule"></div>
  <h1>Synergy CRM<br>How the system works</h1>
  <p class="sub">
    The journey of one deal, how the business buys what it sells, who signs what,
    the documents it produces, every status it can hold, and where the work stands today.
  </p>

  <div class="meta">
    <div><b>Prepared for</b> <span class="v">the Synergy team — sales, accounts, warehouse, procurement and management</span></div>
    <div><b>Date</b> <span class="v">{PRETTY_DATE}</span></div>
    <div><b>Replaces</b> <span class="v">the issue of {PREVIOUS_DATE}</span></div>
    <div><b>Covers</b> <span class="v">frontend <span class="mono">{FRONTEND_SHA}</span> ·
         backend <span class="mono">{BACKEND_SHA}</span>, branch <span class="mono">vikas</span>.
         The backend has been live on main since 30 December and the frontend since 2 January.</span></div>
    <div><b>Test result</b> <span class="v">{TOTAL:,} automated checks in {SUITE_COUNT} suites pass on the backend;
         {FAILED} older checks in {len(OLDER_FAILURES)} suites fail, as they did before this work began.
         The new rules were also walked by hand and against the live site on 30 December. The two order-page changes of
         2 January are screen changes only: they were checked in the development app, and the backend suites are
         unaffected.</span></div>
  </div>

  <div class="toc">
    <div><span class="n">1</span><span class="t">What this system does</span>
      <span class="d">— one page, no jargon</span></div>
    <div><span class="n">2</span><span class="t">Who does what</span>
      <span class="d">— the roles and the desks</span></div>
    <div><span class="n">3</span><span class="t">The journey, step by step</span>
      <span class="d">— customer to completed order</span></div>
    <div><span class="n">4</span><span class="t">Buying what we sell</span>
      <span class="d">— a request to goods in hand</span></div>
    <div><span class="n">5</span><span class="t">Using it, screen by screen</span>
      <span class="d">— the guide for the sales floor</span></div>
    <div><span class="n">6</span><span class="t">The rules that keep it honest</span>
      <span class="d">— approval, desks, who sees what, stock, buying</span></div>
    <div><span class="n">7</span><span class="t">Every status, and what it means</span></div>
    <div><span class="n">8</span><span class="t">The data model</span>
      <span class="d">— what is stored, and where</span></div>
    <div><span class="n">9</span><span class="t">How the tax is worked out</span>
      <span class="d">— CGST, SGST, IGST and the HSN behind them</span></div>
    <div><span class="n">10</span><span class="t">The catalogue, the shelf and the warehouse</span></div>
    <div><span class="n">11</span><span class="t">The documents and the emails</span>
      <span class="d">— who gets what</span></div>
    <div><span class="n">12</span><span class="t">What we have tested</span>
      <span class="d">— {TOTAL:,} checks across {SUITE_COUNT} suites</span></div>
    <div><span class="n">13</span><span class="t">Where we are today</span>
      <span class="d">— done, fixed, and waiting on you</span></div>
  </div>
</section>

<section>
  <h2><span class="n">1</span>What this system does</h2>
  <p class="lede">If you read nothing else, read this page.</p>

  <p>Synergy sells interactive panels, OPS modules, standees, cameras and the hardware around them.
  Every sale follows the same path, and what is sold has to be bought, received and kept on a shelf.
  This system is both paths written down, so that nothing is lost, nobody has to remember, and
  everybody can see where a deal, or a purchase, has got to.</p>

  <p><b>Somebody shows interest.</b> A salesperson writes them down as a <i>customer</i>, and the
  enquiry as a <i>lead</i>, which is worked until it is real or lost.</p>

  <p><b>A real lead becomes an opportunity</b>, and the deal is shaped: what they want, what it is
  worth, when they will buy.</p>

  <p><b>A proposal goes to the client.</b> Prices come from one catalogue and one price list, chosen
  by the customer type. A proposal needs no signature — it is a price shown to see what the client says.</p>

  <p><b>The client says yes, and a sales order is raised.</b> This is the commitment, so this is where
  the signatures are, and they follow one thing: the <b>advance</b> in its payment terms. An order with
  an advance is signed by the AVP then the CEO; an order with none, by the Founder. Each is emailed
  the Sales Order PDF with Approve and Reject buttons, one at a time. The order is <b>assigned</b> to one
  person, who may be the one filling it in.</p>

  <p><b>The business coordinator checks the advance</b> against the terms and processes the order to
  <b>Accounts</b>, who confirm the money. <b>Production</b> name the serial number of every unit,
  <b>Logistics</b> send it out and mark it delivered, the salesperson signs off the installation, and
  Accounts close the order when the balance is in.</p>

  <p><b>And what we sell has to be bought.</b> Anybody can ask for something to be bought; their manager
  confirms the need; procurement use what the store already holds, get quotes for the rest, raise
  purchase orders, and Accounts approve each payment. The store receives the goods, checks them, and
  hands them to whoever asked.</p>

  <div class="note"><b>The one idea worth remembering</b>
  A deal is never “done” because one person said so. Each stage names the role that owns it. Only that
  role can move it on — everybody senior can watch, and even they cannot push.</div>

  <div class="flow">
    <div class="box"><b>Interest</b>customer, lead, opportunity</div>
    <div class="box"><b>Price</b>proposal to the client</div>
    <div class="box"><b>Commit</b>sales order, signed by its advance</div>
    <div class="box"><b>Money</b>coordinator checks, Accounts verify</div>
    <div class="box"><b>Goods</b>production, logistics, delivered</div>
    <div class="box"><b>Close</b>installed, then completed</div>
  </div>
  <div class="cap">Figure 1 — The six things that happen to every deal. Since the last issue the order passes four desks
  instead of two, and who signs follows the advance, not the discount.</div>

  <div class="flow tight">
    <div class="box"><b>Ask</b>a need, confirmed by the manager</div>
    <div class="box"><b>Allocate</b>from stock, or buy</div>
    <div class="box"><b>Order</b>a purchase order per vendor</div>
    <div class="box"><b>Approve</b>by amount</div>
    <div class="box"><b>Pay</b>by instalment, through Accounts</div>
    <div class="box"><b>Receive</b>quarantine, then quality check</div>
    <div class="box"><b>Hand over</b>to whoever asked</div>
  </div>
  <div class="cap">Figure 2 — Buying, from a request to goods in hand. New since the last issue.</div>
</section>

<section>
  <h2><span class="n">2</span>Who does what</h2>
  <p class="lede">From the top of the company to the employee who only asks for something to be bought. A person's role decides which screens they can open, whose records
  appear inside them, and which buttons actually work. Roles are data: a super admin can add one and tick
  what it may do on Roles &amp; Access.</p>

  {roles_table()}

  <h3>Whose records you can see</h3>
  <p>A record is visible to you if <b>you created it</b>, <b>it is assigned to you</b>, or <b>the person who created
  it reports to you</b> — or to you as their second manager — however many steps down. Never sideways: two Area
  Managers in the same zone do not see each other's deals, and four AVPs see only their own regions. A gap in the
  Reporting Chart is fixed in Masters, not by widening who sees a deal. A super admin is outside the rule.</p>
  <p>Sales records also follow their <b>company</b>. You see the records of the companies on your profile, and of
  any company that shares your Sales Group — Synergy Noida and Bangalore are one business and share; Makerspace
  Masters does not. The company switcher at the top right narrows every sales list to one of them.</p>

  <h3>Signing in</h3>
  <p>A new account is sent a temporary password by email. Until its owner chooses their own — eight characters with
  a small letter, a capital, a number and a symbol — it can do nothing else. A deactivated account is locked out at
  its next click. Permissions are read from the account on every request, not from the login: a tick taken off a
  role stops working at the next click.</p>
</section>

<section>
  <h2><span class="n">3</span>The journey, step by step</h2>
  <p class="lede">One deal, from the first phone call to a closed order. The role beside each step is the one
  that owns it.</p>

  {steps(JOURNEY)}

  <div class="note"><b>What happens at every step, without anybody asking</b>
  The change is written into the record's history with the person's name and the time (in IST); the next person's
  bell links straight to the record; and everyone above them can see it happen without being able to touch it.
  The <i>email</i> goes to one person only: whoever's turn it is.</div>
</section>

<section class="cont">
  <h2><span class="n">4</span>Buying what we sell</h2>
  <p class="lede">From somebody saying “we need this” to the goods in their hands. The role beside each step is
  the one that owns it.</p>

  {steps(BUYING)}

  <div class="note good"><b>The store in one sentence</b>
  Goods arrive into quarantine, quality check passes what is good onto the shelf and sets the rest aside, and
  every movement after that — an issue to a department, a return to a vendor, a write-off, a transfer, a dispatch
  to a customer — is one line in one ledger that is never edited, only reversed.</div>
</section>

<section>
  <h2><span class="n">5</span>Using it, screen by screen</h2>
  <p class="lede">The guide for the sales floor: what you do, where, and what you should see when it works.</p>

  {using_steps()}

  <h3>If it will not let you</h3>
  <p>Almost everything the system refuses comes down to one of these. None of them is a fault.</p>
  {stuck_table()}
</section>

<section>
  <h2><span class="n">6</span>The rules that keep it honest</h2>

  <h3>Rule 1 — A sales order is signed according to the advance it carries</h3>
  <p>Who signs is read from one thing: the advance in the order's payment terms, with an empty advance counted as
  the standard 30%. The customer type still picks the price list, but it no longer routes an order; neither does
  the size of the discount, nor a line sold above its list price.</p>
  {approval_table()}
  <ul>
    <li>Who signs is read up the raiser's own reporting line, so two Area Managers under different AVPs go to different
    AVPs. Where nobody in the line holds an approver role, the request goes to another holder of the role in the
    business, and then to a super admin.</li>
    <li>The two lists live on <b>Masters &gt; Sales Order Approval</b>, each in the order they sign: AVP, CEO, Founder in
    that order wherever they appear, none twice, at most six. Only a holder of the <i>sales_approval.manage</i> tick
    opens and saves it, and only a super admin can give that tick. A change applies to orders sent up afterwards; an
    approval already raised keeps its steps.</li>
    <li>A rejection anywhere ends it: the order goes back to Draft with the reason on its panel.</li>
    <li>Changing what an order was approved for — lines, charges, customer, addresses, PO, payment terms, advance,
    conditions, notes — while the approval is live sends it back to Draft, withdraws the approval and cancels the
    proformas raised on the old figures. Once a desk has it, correcting a field is allowed as it always was; lines and
    amounts still send it back at any stage.</li>
    <li>Only the order's creator, somebody above them, or a super admin can send it up; the chain is worked out for
    the creator. Proposals need no approval at all.</li>
  </ul>

  <h3>Rule 2 — One person fills an order in, and the record says who</h3>
  <p>Every sales order has an <b>Assigned To</b>: the person signed in, or somebody below them. The assigned person
  opens the order at every stage, reads its history and attachments, and is told of what happens on it — but may
  edit it, log on it and send it for approval <b>only while it is a Draft</b>. It is never theirs to delete or to
  cancel. Access, notifications and the customer's owner follow the <i>account</i>, never the name, so sharing or
  taking a name gives nothing.</p>

  <h3>Rule 3 — Each stage of an order names the desk that owns it</h3>
  {desks_table()}
  <p>A super admin stands in for anybody, at any stage. A desk sees its own queue and is refused the others'.
  Rejecting at a desk puts the order <b>On Hold</b> with the reason, rather than dropping it back to draft: the order
  is real, it is the paperwork behind it that needs fixing.</p>

  <h3>Rule 4 — A number reaches only the person allowed to see it</h3>
  <p>The <b>shelf figure</b> is shown beside an order's lines only to the CEO, the Founder and a super admin, and on
  the order's fulfilment view only to them and to the production and logistics desks whose own tick is on. The
  opportunity and proposal pickers show no availability and lock nothing. The stage letters carry “left in stock”
  lines only to those two desks. This is decided on the server, so a figure a role may not see is never in the
  response. A warehouse clerk who is not allowed to see an order gets “not found”, not “forbidden”.</p>
  <p>Two people cannot hold the same full name (a leaver's counts, in any spelling). The rest of the system finds a
  person by name in a few places — the bell, a customer's owner — so a name that could be taken would be a way to
  be written to as somebody else. A super admin can still set up a real namesake.</p>

  <h3>Rule 5 — The server decides, not the screen</h3>
  <p>A button that is hidden is a courtesy, never the protection. Every action is checked on the route against the
  ticks on Roles &amp; Access, read from the database on each request. The Inventory page needs its own tick; adding
  a user needs its own tick; every Export Data has its own; attachments open only for a signed-in person the server
  lets in; and the lookups that once answered a stranger are closed.</p>

  <h3>Rule 6 — Stock is one unit per serial, and moves once</h3>
  <p>One serial number is one unit. Where a product type is ticked “serial not needed”, it is a count instead. Every
  movement is a line in the ledger, posted by one service, never twice (each carries its own key) and never below
  zero; a mistake is corrected by a reversing line, not an edit. Receipts land in quarantine; only a quality check
  moves goods onto the shelf. Stock leaves at dispatch, not before.</p>

  <h3>Rule 7 — Buying has its own checks</h3>
  <ul>
    <li>Nobody decides a step on a record they raised. Where nobody else holds a step, the super admins stand in, and
    the step says so.</li>
    <li>Cancelling or rejecting a request that has been sent needs a reason written in the page's Remarks box, and the
    server asks for it too. Only a cancel that just leaves a screen needs none.</li>
    <li>A purchase order's PDF is made only once it is approved. A payment is made only against an approved order, and
    only after Accounts approve it. An order with goods still due for a requester cannot be closed.</li>
    <li>A vendor is verified and approved before anything is quoted against it or ordered from it.</li>
  </ul>

  <h3>Rule 8 — A document is drawn once, by the server, and mail goes to one person</h3>
  <p>The PDF a person downloads is the PDF that is emailed. An email only goes to addresses that are addresses. An
  approval request or a stage letter goes to the person whose turn it is — not to the owner and every manager above
  them — and the in-app bell is what keeps the rest of the line informed.</p>

  <div class="note warn"><b>And one rule about deleting</b>
  A record raised in error can be deleted only until something is built on top of it, and the refusal names what.
  Deleting an order takes its approvals with it, so a later order can never inherit them. An assigned person can
  never delete one.</div>
</section>

<section>
  <h2><span class="n">7</span>Every status, and what it means</h2>
  <p class="lede">The exact values the system stores. A move not listed is refused with a message saying what <i>is</i>
  allowed.</p>
  {status_tables()}
</section>

<section>
  <h2><span class="n">8</span>The data model</h2>
  <p class="lede">What is stored, and where.</p>

  <table>
    <thead><tr><th style="width:18%">Store</th><th style="width:38%">Holds</th><th>Why there</th></tr></thead>
    <tbody>
      <tr><td><b>PostgreSQL</b><br>relational</td>
          <td>People, roles, permissions, companies, master lists; the documents of a deal with their histories and
          approvals; procurement; and the whole stock ledger.</td>
          <td>These records point at each other constantly and must never disagree. Stock has to post several lines
          in one step or not at all, which a standalone MongoDB cannot do.</td></tr>
      <tr><td><b>MongoDB</b><br>document</td>
          <td>The product catalogue — each product with its serial numbers — and the customer directory.</td>
          <td>A product's attributes differ by type, so there is no one fixed set of columns. The ledger keys a
          product by its SKU, the catalogue's model number.</td></tr>
    </tbody>
  </table>

  {tables_table()}

  <p>Masters hold the states (with GST codes), customer types, lead sources, product types and category groups,
  units, warranty terms, departments, projects, product categories, the reporting chart, the approver lists, the
  purchase approval matrix, the bank details and the company profile. Every dropdown comes from one of them.</p>
</section>

<section>
  <h2><span class="n">9</span>How the tax is worked out</h2>
  <p class="lede">Nobody chooses this on a form. It follows from where we are registered and where the customer is billed.</p>

  <p>The seller's state is on the Company Profile in Masters — Uttar Pradesh, state code 09. Billed inside that state,
  the tax is CGST 9% plus SGST 9%; anywhere else it is one IGST line at 18%. Each state's two-digit GST code is held in
  Masters and can be corrected there, and all 36 states and union territories are listed. Every GSTIN typed on a form is
  checked for its state code and check digit as it is typed.</p>

  {gst_table()}
</section>

<section>
  <h2><span class="n">10</span>The catalogue, the shelf and the warehouse</h2>
  <p class="lede">What we price against, what we hold, and how it moves.</p>

  <p><b>Two price lists.</b> End Customer Price for an end customer; the fixed Dealer Transfer Price for everybody
  else. Chosen by the customer type, never on a form, and always read from the catalogue. A customer type changed on
  an order re-prices its lines. A selling price typed above the list price is allowed and takes no discount.</p>

  <p><b>Warranty is a line of its own.</b> The Warranty Terms master prices each term, and an interactive panel can carry
  an AI add-on priced on the same master. Nothing is priced on the product any more, so a cover is never charged twice.</p>

  <p><b>Serials, and when they are not needed.</b> Edit Product lists every serial number; adding or removing one changes
  In-Stock with it. A category group or a product type can be ticked “Serial number not needed” and “ECP rate not needed”
  (custom-priced goods such as Active LED and Digital Podium): the forms and the Excel upload then stop asking. Group names
  must be unique.</p>

  <p><b>Types belong to companies.</b> A product type can be given to one company or several, and a new lead offers
  the categories of its own company.</p>

  <p><b>Bulk upload, labels.</b> Add Products takes an .xlsx or .csv sheet laid out like the form, with a Warehouse column.
  Print Label gives a QR code and a barcode carrying the SKU.</p>

  <h3>The warehouse</h3>
  <p>Every company has a store, made when the company is. A warehouse is a location with a STORE, a QC and a REJECT bin,
  and each person — or role — is given the warehouses they may work in; the server refuses the rest. Stock is a ledger:
  a line for every movement, a balance per company, warehouse, bin, product and stock status
  (<span class="mono">UNRESTRICTED, QUARANTINE, REJECTED, BLOCKED, IN_TRANSIT</span>). Only unrestricted stock, less what is
  reserved, is available.</p>

  <table>
    <thead><tr><th style="width:22%">What happens</th><th>Where the stock goes</th><th style="width:25%">Who decides</th></tr></thead>
    <tbody>
      <tr><td><b>Stock In</b></td><td>The whole receipt posts into quarantine. Quality check sends the good to the store, the
          rejected to the REJECT bin and the damaged to BLOCKED. A line not in the catalogue can be added to it, or received as
          non-stock.</td><td>Storekeeper prepares; quality check is a separate tick.</td></tr>
      <tr><td><b>Issue to a department</b></td><td>Taken from the store against an approved request; held until handed over.
          Goods bought for an allocated request are issued to the requester after quality check.</td>
          <td>The store approves.</td></tr>
      <tr><td><b>Dispatch to a customer</b></td><td>Reserve, pick and pack move nothing; commit is the only stock-out. Serials travel
          with it. A gate pass is made when goods leave.</td><td>The warehouse clerk; refused unless the order is approved.</td></tr>
      <tr><td><b>Transfer</b></td><td>Out of one warehouse, in transit, into the other warehouse of the <i>same company</i>;
          a shortage or damage is written down on receipt. Between companies is a sale and a purchase, and is refused.</td>
          <td>Somebody other than the requester approves.</td></tr>
      <tr><td><b>Returns, write-offs, counts</b></td><td>A vendor return against a posted receipt; a customer return, which can
          name the dispatch it went out on and cannot exceed it; an adjustment with a reason code; a blind cycle count whose
          differences post as adjustments.</td><td>Somebody other than the preparer; above a limit, finance too.</td></tr>
    </tbody>
  </table>

  <div class="note warn"><b>Behind a switch</b>
  The ledger-based dispatch, gate pass, transfers and counts run only while the setting <span class="mono">stock_ledger_live</span>
  is on. Until it is, the Inventory list stays the record of stock and dispatch orders are not offered. The switch is off on the
  development database; turning it on for the live one is a go-live decision (section 13).</div>
</section>

<section class="cont">
  <h2><span class="n">11</span>The documents and the emails</h2>
  <p class="lede">Every document is drawn once by the server. The same file that is downloaded is the one that is emailed.</p>

  {documents_table()}

  <h3>The emails</h3>
  {emails_table()}
  <p>All mail goes out from the one company sender address set in the deployment. The live test suites run against a copy
  of the server that records each message and hands none to the mail server.</p>
</section>

<section>
  <h2><span class="n">12</span>What we have tested</h2>
  <p class="lede">By hand, in the browser and against the live site, and by {SUITE_COUNT} automated suites with the figure
  each last printed.</p>

  <div class="note"><b>{TOTAL:,} automated checks pass; {FAILED} older ones fail</b>
  Every figure below is the last count a suite printed, on 30 December, on the backend code that is now live. The {FAILED} failures
  are in {len(OLDER_FAILURES)} suites and failed the same way before this work began.</div>

  <h3>By hand, 30 December and 2 January</h3>
  {by_hand_table()}
  <p>The whole flow was not walked by hand again for this issue, as it was on 23–26 October. The automated role journey
  below walks it, lead to completed order, for four roles with and without an advance.</p>

  <h3>The automated suites</h3>
  <p><b>Live suites.</b> They run against a real server and the office database, through a guarded copy of the API that
  records every message and sends none.</p>
  {suites_table(LIVE_SUITES)}

  <p><b>In-memory suites.</b> A throwaway database, a stub for the mailer, and SMTP made to fail if touched: nothing can
  leave the machine.</p>
  {suites_table(MEMORY_SUITES)}

  <p><b>Live suites that still fail</b>, in the same way they did before.</p>
  {failures_table()}

  <div class="note"><b>Total {TOTAL:,} passing</b>
  {LIVE_TOTAL:,} in the live suites and {MEMORY_TOTAL:,} in the in-memory ones; {FAILED} failing. Each rule added on 29–30 December
  was also switched off on purpose and the suite run: it failed, so the checks are known to be able to fail.</div>

  <h3>Not re-run for this issue</h3>
  <p>Suites from the October issue, with the last figure recorded for each.</p>
  {recorded_table(EARLIER_SUITES)}
  <p>The stock and procurement suites written since, with the figure recorded when each was built.</p>
  {recorded_table(BUILT_SUITES)}

  <h3>The refusals we specifically went looking for</h3>
  {refusals_table()}

  <h3>Running them</h3>
  <p>The in-memory suites can be run any time:</p>
  <p class="mono">docker exec -w /app backend_app python test_advance_approval_chain.py<br>
  docker exec -w /app backend_app python test_order_assignee.py<br>
  docker exec -w /app backend_app python test_email_recipients.py<br>
  docker exec -w /app backend_app python test_stock_visibility.py<br>
  docker exec -w /app backend_app python test_accept_advance.py<br>
  docker exec -w /app backend_app python test_permissions_live.py<br>
  docker exec -w /app backend_app python test_order_cover_and_approval_figures.py<br>
  docker exec -w /app backend_app python test_decide_by_link.py</p>
  <p>The live suites write to the office database and, on the real server, would send real mail (the development mail
  account has already hit its daily limit once). They are run only against the guarded copy of the server on its own
  port, which is kept outside the repository.</p>
</section>

<section>
  <h2><span class="n">13</span>Where we are today</h2>
  <p class="lede">{PRETTY_DATE}. Both repositories are pushed to <span class="mono">vikas</span> — frontend
  <span class="mono">{FRONTEND_SHA}</span>, backend <span class="mono">{BACKEND_SHA}</span> — and the release of
  29–30 December and the order-page changes of 2 January are merged to main and live.</p>

  <div class="flow">
    <div class="box done"><b>Flow and roles</b>built and tested</div>
    <div class="box done"><b>Approval by advance</b>live since 30 Dec</div>
    <div class="box done"><b>Buying</b>built; screens as designed</div>
    <div class="box now"><b>Stock ledger</b>built, behind a switch</div>
    <div class="box now"><b>Checks on live</b>we are here</div>
    <div class="box todo"><b>Go-live of stock</b>on your word</div>
  </div>
  <div class="cap">Figure 3 — Where the work stands.</div>

  <h3 style="margin-top:18px">Finished since the last issue</h3>
  <p style="color:#6b7280">26 October to 2 January. The Jira board Synergy-SYNC (SS-1 to SS-114) carries each item.</p>
  {done_groups()}

  <h3>What we found and fixed</h3>
  {items(FIXED)}

  <h3>What is waiting on you</h3>
  {items(WAITING)}

  <div class="foot">Synergy CRM — flow, data model, statuses and test status · {PRETTY_DATE} ·
  frontend {FRONTEND_SHA} · backend {BACKEND_SHA}</div>
</section>

</body></html>
"""


def _chrome() -> str:
    for candidate in (
        "google-chrome",
        "chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if shutil.which(candidate) or Path(candidate).exists():
            return candidate
    raise SystemExit("  no Chrome or Chromium found to print the PDF with")


def main() -> int:
    html_path = HERE / "Synergy-CRM-Status.html"
    html_path.write_text(HTML, encoding="utf-8")
    print(f"  wrote {html_path}")

    if "--html" in sys.argv:
        return 0

    pdf_path = HERE / "Synergy-CRM-Status.pdf"

    result = subprocess.run(
        [
            _chrome(), "--headless", "--disable-gpu", "--no-sandbox",
            "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}",
            html_path.as_uri(),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )

    if not pdf_path.exists():
        print("  chrome did not produce a PDF:")
        print(result.stderr[-800:])
        return 1

    print(f"  wrote {pdf_path}  ({pdf_path.stat().st_size // 1024} KB)")

    if "--out" in sys.argv:
        target = Path(sys.argv[sys.argv.index("--out") + 1]).expanduser()
        target.mkdir(parents=True, exist_ok=True)

        copied = target / "Synergy-CRM-Flow-and-Test-Status.pdf"
        shutil.copy2(pdf_path, copied)
        print(f"  copied to {copied}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
