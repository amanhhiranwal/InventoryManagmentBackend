"""Who may do what on a sales order - checked against the running API.

Nine rules, each tried by the people they apply to and the ones they do not:

  1. Assigned To: every order is assigned to somebody - the person raising it
     unless they choose someone below them. Required, and refused for anyone
     above, beside or outside the person's reporting line.
  2. Stock on the order itself: the CEO, the Founder and a super admin read
     what the shelf holds beside each product line of an order. Nobody else is
     sent a number, and the list of orders never carries one.
  3. The Inventory page (its stock list, pictures and labels) needs the tick
     given on Roles & Access - being in sales is not enough.
  4. Permissions follow the account, not the login token: one taken off a role
     stops working at once, one given works at once, and a super admin made an
     ordinary user (or the other way round) is treated as what they are now.
  5. Only the person who created an order, or somebody above them in the
     reporting line, can send it for approval.
  6. The business coordinator: an advance of 0% is accepted as 0; above 0% the
     order stays with them until at least the calculated amount is entered.
  7. The Masters permission (Sales Order Approval) is the super admin's to give.
     Nobody else can pass it on, whatever they hold.
  8. The person an order is assigned to can open it (page, list, history) at every
     stage, and fill it in while it is a draft - edit it, log on it, send it for
     approval; once it has gone for approval it is read-only to them. Found by their
     account, never by a name, so sharing or taking a name gives nothing.
  9. The user and role lookups are not open: nothing is returned without a
     login, the role list is only the roles below the caller, and creating a role
     is the super admin's.

Run seed_sales_team.py and seed_fulfilment_roles.py first. Everything it creates
is removed again, and every permission it changes is put back as found.

It raises approvals and moves orders through the desks, which send mail, and it
changes permissions and a seeded user's super admin flag in the database it is
pointed at. So it refuses to run against the development backend on port 8000:
run it against the log-only guarded server (port 8010, see run_live.py), which
records every message instead of sending it. If a run is killed part-way, put
things back with:

    update users set is_super_admin = false where email = 'am.north.2@mailinator.com';
    delete from role_permissions where permission_id =
        (select id from permissions where permission_name = 'sales_approval.manage');

    docker exec -w /app backend_app python /tmp/run_live.py test_access_rules.py
"""

import json
import os
import sys
import uuid

import requests
from datetime import datetime, timedelta, timezone

from seed_sales_team import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    BASE,
    TEAM_PASSWORD,
    api,
    email_for,
    login,
    rows,
    sign_off_order,
)

if ":8000" in BASE and os.environ.get("ALLOW_REAL_MAIL") != "1":
    sys.exit(
        "Refusing to run against the development backend (port 8000): this test sends approval and "
        "desk mail and changes permissions. Run it through run_live.py against the log-only guarded "
        "server (port 8010)."
    )

TAG = uuid.uuid4().hex[:6].upper()
MODEL = f"ACC-{TAG}"
SERIALS = [f"ACC-{TAG}-{n}" for n in (1, 2, 3)]
TODAY = datetime.now(timezone.utc).date().isoformat()
MANAGE = "sales_approval.manage"

#: The seeded team's names, as they are written on an order.
NAME = {
    "founder": "Nina Kapoor", "ceo": "Arjun Sethi", "avp": "Rohit Malhotra",
    "zh_north": "Priya Nair", "zh_south": "Sanjay Mehta",
    "am_north_1": "Anil Kumar", "am_north_2": "Deepa Iyer", "am_south_1": "Vikram Rao",
}

passed, failed = [], []
section = ""


def check(name, condition, detail=""):
    (passed if condition else failed).append(f"{section}: {name}")
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


def banner(title):
    global section
    section = title
    print(f"\n{title}")


token: dict[str, str] = {}
created_orders: list[int] = []
created_invoices: list[int] = []
created_quotations: list[int] = []
created_roles: list[str] = []
#: How many roles held the Masters permission before this ran - it is put back
#: to exactly that, not to "nobody".
granted_before = None

#: Put back in the finally, whatever happened: [(sql, params), ...]
undo: list[tuple[str, dict]] = []


def sql(statement, **params):
    from sqlalchemy import text

    from app.database.postgres import SessionLocal

    with SessionLocal() as db:
        result = db.execute(text(statement), params)
        out = result.fetchall() if result.returns_rows else None
        db.commit()
        return out


try:
    admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    token["admin"] = admin

    for key in ("founder", "ceo", "avp", "zh_north", "zh_south", "am_north_1", "am_north_2", "am_south_1"):
        token[key] = login(email_for(key), TEAM_PASSWORD)

    for key in ("coordinator", "accounts", "production", "logistics", "inventory"):
        token[key] = login(f"{key}@mailinator.com", TEAM_PASSWORD)

    owner = token["am_north_1"]
    now = datetime.now(timezone.utc)
    print("Signed in as the super admin, the sales line and the desks.")

    granted_before = sql(
        "select count(*) from role_permissions rp join permissions p on p.id = rp.permission_id where p.permission_name = :p",
        p=MANAGE,
    )[0][0]

    # A product of our own: three units, so the shelf this reads is one nobody
    # else is moving.
    for serial in SERIALS:
        made = api("post", "/inventory/items", admin, json={
            "name": f"Access Panel {TAG}",
            "serial_number": serial,
            "product_type_code": "DISPLAY",
            "category": "Interactive Panels",
            "attributes": {
                "rate": 1000, "unit": "Nos", "instock": 1, "case_size": 1,
                "model_number": MODEL, "specification": "Test unit",
            },
        })

        if made.status_code >= 400:
            raise RuntimeError(f"could not stock {serial}: {made.text[:160]}")

    def order_body(label, *, advance=None, assigned="__absent__", qty=2, extra_lines=()):
        body = {
            "customer_name": f"{label} {TAG}",
            "company_name": "Access Test School",
            "state": "Uttar Pradesh",
            "order_date": now.isoformat(),
            "shipping_address": {"street": "1 Test Road", "city": "Noida", "state": "Uttar Pradesh", "pin": "201301"},
            "items": [
                {"product": f"Access Panel {TAG}", "sku": MODEL, "qty": qty, "rate": 1000, "tax_rate": 18},
                *extra_lines,
            ],
        }

        if advance is not None:
            body["advance_percent"] = advance

        if assigned != "__absent__":
            body["assigned_to"] = assigned

        return body

    def make_order(who, label, **kw):
        r = api("post", "/orders", token[who], json=order_body(label, **kw))

        if r.status_code >= 400:
            raise RuntimeError(f"{label}: {r.status_code} {r.text[:200]}")

        order = r.json()["data"]
        created_orders.append(order["id"])
        return order

    def send_up(order, who):
        return api("post", "/approvals", token[who], json={
            "document_type": "SALES_ORDER", "document_id": order["id"],
            "document_number": order.get("order_number"), "price_type": "ECP",
            "discount_percent": 0, "document_value": order.get("grand_total") or 0,
        })

    def order_as(who, order_id):
        return api("get", f"/orders/{order_id}", token[who])

    def status_of(order_id):
        return api("get", f"/orders/{order_id}", admin).json()["data"]["status"]

    # ============================================================ 1. assigned to
    banner("1. Assigned To: yourself or somebody below you, and never empty")

    def assignees(who):
        r = api("get", "/orders/assignees", token[who])
        return r, [p["name"] for p in (r.json().get("data") or [])] if r.status_code == 200 else []

    r, am = assignees("am_north_1")
    check("an Area Manager can read the list", r.status_code == 200, f"{r.status_code} {r.text[:100]}")
    check("it starts with themselves, marked as them",
          am[:1] == [NAME["am_north_1"]] and r.json()["data"][0]["is_me"] is True, str(am[:3]))
    check("and has nobody above or beside them",
          not {NAME["zh_north"], NAME["avp"], NAME["ceo"], NAME["founder"], NAME["am_north_2"], NAME["am_south_1"]} & set(am), str(am))

    r, zh = assignees("zh_north")
    check("a Zonal Head: themselves first, then both Area Managers under them",
          zh[:1] == [NAME["zh_north"]] and {NAME["am_north_1"], NAME["am_north_2"]} <= set(zh), str(zh[:6]))
    check("not the AVP above, nor the other zone",
          not {NAME["avp"], NAME["ceo"], NAME["zh_south"], NAME["am_south_1"]} & set(zh), str(zh))

    r, avp = assignees("avp")
    check("an AVP: both zones below them, not the CEO",
          {NAME["zh_north"], NAME["zh_south"], NAME["am_north_1"], NAME["am_south_1"]} <= set(avp) and NAME["ceo"] not in avp, str(avp[:8]))

    r, ceo = assignees("ceo")
    check("the CEO: everyone below, not the Founder",
          NAME["avp"] in ceo and NAME["am_south_1"] in ceo and NAME["founder"] not in ceo, str(ceo[:8]))

    r, everyone = assignees("admin")
    active = sql("select count(*) from users where is_active")[0][0]
    check("a super admin: every active person", len(everyone) == active, f"{len(everyone)} vs {active}")
    check("themselves first", everyone[:1] == ["Super Admin"], str(everyone[:2]))

    for desk in ("accounts", "inventory"):
        r = api("get", "/orders/assignees", token[desk])
        check(f"{desk}, who raise no orders, are refused the list", r.status_code == 403, f"{r.status_code}")

    r = api("get", "/orders/assignees", "not-a-token")
    check("so is somebody not signed in", r.status_code in (401, 403), f"{r.status_code}")

    # --- creating
    default = make_order("am_north_1", "Default Assignee")
    check("an order raised without choosing is assigned to its raiser", default.get("assigned_to") == NAME["am_north_1"], str(default.get("assigned_to")))

    mine = make_order("am_north_1", "Own Name", assigned="anil   KUMAR ")
    check("naming yourself works however it is typed, and is saved as recorded", mine.get("assigned_to") == NAME["am_north_1"], str(mine.get("assigned_to")))

    r = api("post", "/orders", token["zh_north"], json=order_body("Down The Line", assigned=NAME["am_north_2"]))
    if r.status_code < 400:
        created_orders.append(r.json()["data"]["id"])
    check("a Zonal Head can assign to an Area Manager under them", r.status_code == 200 and r.json()["data"]["assigned_to"] == NAME["am_north_2"], f"{r.status_code} {r.text[:120]}")
    check("and the order is theirs, not the Area Manager's", r.status_code == 200 and r.json()["data"].get("creator_name") == NAME["zh_north"], r.text[:200])

    for label, who, name in (
        ("upwards", "am_north_1", NAME["zh_north"]),
        ("to somebody beside them", "am_north_1", NAME["am_north_2"]),
        ("to another zone", "zh_north", NAME["am_south_1"]),
        ("to the Founder from the CEO", "ceo", NAME["founder"]),
        ("to somebody who is not in the CRM", "zh_north", "Wizard Merlin"),
    ):
        r = api("post", "/orders", token[who], json=order_body(f"Refused {label}", assigned=name))
        if r.status_code < 400:
            created_orders.append(r.json()["data"]["id"])
        check(f"assigning {label} is refused, with what to do", r.status_code == 400 and "Choose yourself" in r.text, f"{r.status_code} {r.text[:140]}")

    for label, blank in (("an empty name", ""), ("only spaces", "   ")):
        r = api("post", "/orders", owner, json=order_body("Blank", assigned=blank))
        if r.status_code < 400:
            created_orders.append(r.json()["data"]["id"])
        check(f"{label} is refused: it is required", r.status_code == 400 and "required" in r.text, f"{r.status_code} {r.text[:140]}")

    r = api("post", "/orders", owner, json={**order_body("Null"), "assigned_to": None})
    if r.status_code < 400:
        created_orders.append(r.json()["data"]["id"])
    check("not sent at all (null) it is the raiser, the same as the screen's default", r.status_code == 200 and r.json()["data"]["assigned_to"] == NAME["am_north_1"], f"{r.status_code} {r.text[:120]}")

    # --- editing
    r = api("put", f"/orders/{default['id']}", owner, json={"assigned_to": ""})
    check("it cannot be emptied afterwards", r.status_code == 400 and "required" in r.text, f"{r.status_code} {r.text[:140]}")

    r = api("put", f"/orders/{default['id']}", owner, json={"assigned_to": NAME["zh_north"]})
    check("nor moved upwards", r.status_code == 400, f"{r.status_code} {r.text[:140]}")

    r = api("put", f"/orders/{default['id']}", token["zh_north"], json={"assigned_to": NAME["am_north_2"]})
    check("the Zonal Head, above its creator, can hand it to another Area Manager", r.status_code == 200 and r.json()["data"]["assigned_to"] == NAME["am_north_2"], f"{r.status_code} {r.text[:140]}")

    # An order raised when Assigned To was free text keeps whatever it carries.
    sql("update sales_order set assigned_to = 'Rohit S.' where id = :id", id=mine["id"])
    r = api("put", f"/orders/{mine['id']}", owner, json={"assigned_to": "Rohit S.", "technical_notes": "Edited"})
    check("an order carrying an old typed name can be saved as it is", r.status_code == 200 and r.json()["data"]["assigned_to"] == "Rohit S.", f"{r.status_code} {r.text[:140]}")

    r = api("put", f"/orders/{mine['id']}", owner, json={"technical_notes": "Edited again"})
    check("and edited without touching the field", r.status_code == 200 and r.json()["data"]["assigned_to"] == "Rohit S.", f"{r.status_code} {r.text[:140]}")

    r = api("put", f"/orders/{mine['id']}", owner, json={"assigned_to": "Somebody Else"})
    check("but a new name is held to the list", r.status_code == 400, f"{r.status_code} {r.text[:140]}")

    # An order whose name is empty (raised before this) cannot be saved with an
    # empty one sent again - a blank that is posted is always refused.
    sql("update sales_order set assigned_to = '' where id = :id", id=default["id"])
    r = api("put", f"/orders/{default['id']}", owner, json={"assigned_to": ""})
    check("an old order with no name cannot be saved with a blank one", r.status_code == 400 and "required" in r.text, f"{r.status_code} {r.text[:140]}")
    r = api("put", f"/orders/{default['id']}", owner, json={"technical_notes": "Not touching Assigned To"})
    check("but can be edited without sending the field", r.status_code == 200, f"{r.status_code} {r.text[:140]}")
    r = api("put", f"/orders/{default['id']}", owner, json={"assigned_to": NAME["am_north_1"]})
    check("and is given somebody the first time it is chosen", r.status_code == 200 and r.json()["data"]["assigned_to"] == NAME["am_north_1"], f"{r.status_code} {r.text[:140]}")

    # ======================================================= 2. stock on the order
    banner("2. The CEO, the Founder and a super admin read stock beside the lines of an order")

    stocked = make_order("am_north_1", "Stock Lines", qty=5, extra_lines=({"product": "Typed By Hand", "sku": f"NOPE-{TAG}", "qty": 1, "rate": 500, "tax_rate": 18},))

    for who in ("ceo", "founder", "admin"):
        r = order_as(who, stocked["id"])
        data = (r.json() or {}).get("data") or {}
        lines = {l.get("sku"): l for l in data.get("items", [])}
        check(f"{who} is told stock is shown", r.status_code == 200 and data.get("stock_visible") is True and data.get("stock_unread") is False, f"{r.status_code} {r.text[:120]}")
        check(f"{who} reads the three units on the shelf against the line", (lines.get(MODEL) or {}).get("instock") == 3, str(lines.get(MODEL)))
        check(f"{who} gets no figure for a line with no product behind it", f"NOPE-{TAG}" in lines and "instock" not in lines[f"NOPE-{TAG}"], str(lines.get(f"NOPE-{TAG}")))

    # The page sends the lines it was given back when one is changed. The
    # figure on them is the shelf's, read for that page: it is not saved.
    seen = order_as("ceo", stocked["id"]).json()["data"]
    r = api("put", f"/orders/{stocked['id']}", token["ceo"], json={"items": seen["items"]})
    check("the CEO can save the lines back as they were read", r.status_code == 200, f"{r.status_code} {r.text[:140]}")
    answer = (r.json() or {}).get("data") or {}
    check("and what the edit answers still carries the stock and the download flag - the page replaces what it shows with it",
          answer.get("stock_visible") is True and any(line.get("instock") == 3 for line in answer.get("items", [])) and "can_download_pdf" in answer,
          str({k: answer.get(k) for k in ("stock_visible", "can_download_pdf")}))
    r_am = api("put", f"/orders/{stocked['id']}", owner, json={"technical_notes": "Area Manager edit"})
    answer_am = (r_am.json() or {}).get("data") or {}
    check("the Area Manager's own edit answers with no stock at all",
          r_am.status_code == 200 and answer_am.get("stock_visible") is False and "instock" not in json.dumps(answer_am.get("items")), f"{r_am.status_code}")
    stored = sql("select cast(items as text) from sales_order where id = :id", id=stocked["id"])[0][0]
    check("and no stock figure was written onto the order", "instock" not in stored, stored[:200])

    for who in ("am_north_1", "zh_north", "avp"):
        r = order_as(who, stocked["id"])
        data = (r.json() or {}).get("data") or {}
        check(f"{who} can open the order", r.status_code == 200, f"{r.status_code}")
        check(f"{who} is not shown stock - and the response has no figure to find",
              data.get("stock_visible") is False and "instock" not in json.dumps(data.get("items")), str(data.get("stock_visible")))

    for who in ("ceo", "admin"):
        listing = api("get", "/orders", token[who], params={"search": f"Stock Lines {TAG}"})
        listed = {row["id"] for row in rows(listing)} if listing.status_code == 200 else set()
        check(f"the list of orders, read by {who}, carries no stock - and does contain the order",
              listing.status_code == 200 and stocked["id"] in listed and '"instock"' not in listing.text, f"{listing.status_code} {sorted(listed)[:5]}")

    # ========================================================= 3. the Inventory page
    banner("3. The Inventory page needs the tick from Roles & Access")

    # Which of these roles hold the Inventory tick on this database: a release
    # that has ticked it for sales roles (see DEPLOYING.md) must not fail this.
    ticked = {row[0] for row in sql(
        "select r.role_name from role_permissions rp join permissions p on p.id = rp.permission_id "
        "join roles r on r.id = rp.role_id where p.permission_name = 'inventory.read'")}
    role_of = {"am_north_1": "Area Manager", "zh_north": "Zonal Head", "avp": "AVP", "ceo": "CEO",
               "coordinator": "Business Coordinator", "accounts": "Accounts"}

    for who, role in role_of.items():
        if role in ticked:
            print(f"  NOTE  {role} holds inventory.read on this database - not expected to be refused")
            continue

        r = api("get", "/inventory/items", token[who])
        check(f"{who} is refused the stock list", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    for who in ("inventory", "admin"):
        r = api("get", "/inventory/items", token[who], params={"page": 1, "size": 1})
        check(f"{who} reads it", r.status_code == 200 and r.json().get("data"), f"{r.status_code} {r.text[:100]}")

    first = api("get", "/inventory/items", admin, params={"page": 1, "size": 1}).json()["data"][0]
    item_id = first.get("_id") or first.get("id")

    for path in (f"/inventory/items/{item_id}/image", f"/inventory/items/{item_id}/label"):
        refused = api("get", path, owner)
        allowed = api("get", path, token["inventory"])
        check(f"an Area Manager is refused {path.rsplit('/', 1)[1]}", refused.status_code == 403, f"{refused.status_code}")
        check(f"the Inventory role is not", allowed.status_code != 403, f"{allowed.status_code}")

    r = api("get", "/inventory/catalogue", owner, params={"purpose": "order"})
    check("the Add Product picker still works for sales, with no stock",
          r.status_code == 200 and r.json().get("stock_visible") is False and '"instock"' not in r.text, f"{r.status_code}")
    r = api("get", "/inventory/catalogue", token["ceo"], params={"purpose": "order"})
    check("and shows it to the CEO on the order page", r.status_code == 200 and r.json().get("stock_visible") is True, f"{r.status_code}")

    # ========================================================== 4. permissions follow the account
    banner("4. Permissions follow the account, not the token")

    role_id = sql("select id from roles where role_name = 'Area Manager'")[0][0]
    perm_id = sql("select id from permissions where permission_name = :p", p=MANAGE)[0][0]
    assert not sql("select 1 from role_permissions where role_id = :r and permission_id = :p", r=role_id, p=perm_id), "the Area Manager already holds it"

    # Signed in BEFORE the tick is given.
    before_grant = login(email_for("am_north_2"), TEAM_PASSWORD)
    r = api("get", "/approvals/rules", before_grant)
    check("without the tick the Masters screen is refused", r.status_code == 403, f"{r.status_code}")

    undo.append(("delete from role_permissions where role_id = :r and permission_id = :p", {"r": role_id, "p": perm_id}))
    sql("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) values (cast(:i as uuid), :r, :p, now(), now())", i=str(uuid.uuid4()), r=role_id, p=perm_id)

    r = api("get", "/approvals/rules", before_grant)
    check("a tick given today works on a token issued yesterday", r.status_code == 200, f"{r.status_code} {r.text[:100]}")

    holding = login(email_for("am_north_2"), TEAM_PASSWORD)
    r = api("get", "/approvals/rules", holding)
    check("and on a fresh one", r.status_code == 200, f"{r.status_code}")

    sql("delete from role_permissions where role_id = :r and permission_id = :p", r=role_id, p=perm_id)
    undo.pop()

    for name, bearer in (("the token signed in while it was ticked", holding), ("the one signed in before", before_grant)):
        r = api("get", "/approvals/rules", bearer)
        check(f"the tick taken away stops {name} at once", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    # A super admin made ordinary, and an ordinary user made super admin.
    user_id = sql("select id from users where email = :e", e=email_for("am_north_2"))[0][0]
    undo.append(("update users set is_super_admin = false where id = :u", {"u": user_id}))
    sql("update users set is_super_admin = true where id = :u", u=user_id)
    promoted = login(email_for("am_north_2"), TEAM_PASSWORD)
    r = api("get", "/approvals/rules", promoted)
    check("a super admin is let in", r.status_code == 200, f"{r.status_code}")

    ordinary_token_issued_before = before_grant
    r = api("get", "/approvals/rules", ordinary_token_issued_before)
    check("and made one, a token from before is let in as well", r.status_code == 200, f"{r.status_code}")

    sql("update users set is_super_admin = false where id = :u", u=user_id)
    undo.pop()

    r = api("get", "/approvals/rules", promoted)
    check("made ordinary again, the token that says super admin is refused", r.status_code == 403, f"{r.status_code} {r.text[:100]}")
    r = api("post", f"/rbac/roles/{role_id}/permissions/{perm_id}", promoted)
    check("and cannot grant a permission with it", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    # ===================================================== 5. who may send an order up
    banner("5. Only the creator, or somebody above them, sends an order for approval")

    def raised_by(who, label):
        order = make_order("am_north_1", label)
        return order, send_up(order, who)

    for who in ("am_north_2", "zh_south", "am_south_1", "coordinator", "accounts", "production", "inventory"):
        order, r = raised_by(who, f"Refused {who}")
        waiting = api("get", f"/approvals/document/SALES_ORDER/{order['id']}", admin)
        check(f"{who} cannot send somebody else's order up",
              r.status_code == 403 and "created this order" in r.text, f"{r.status_code} {r.text[:140]}")
        check(f"and nothing was started by trying ({who})", not (waiting.json().get("data") if waiting.status_code == 200 else None), waiting.text[:100])

    for who in ("am_north_1", "zh_north", "avp", "ceo", "founder", "admin"):
        order, r = raised_by(who, f"Allowed {who}")
        sent = (r.json() or {}).get("data") if r.status_code == 200 else None
        check(f"{who} can send it up", r.status_code == 200 and sent is not None, f"{r.status_code} {r.text[:140]}")
        check(f"and it asks for the AVP then the CEO - the creator's chain, not the sender's ({who})",
              sent is not None and [s["role"] for s in sent["steps"]] == ["AVP", "CEO"], str(sent and sent["steps"]))
        check(f"recorded as the creator's request ({who})", sent is not None and sent["requested_by_name"] == NAME["am_north_1"], str(sent and sent["requested_by_name"]))

        if who != "am_north_1":
            history = api("get", f"/orders/{order['id']}/activities", admin).json().get("data") or []
            check(f"and the order's history says who actually sent it ({who})",
                  any("on behalf of" in str(a.get("description")) for a in history), str([a.get("description") for a in history][:4]))

    # A superior's send is not stuck: the chain clears and the order confirms.
    stuck_test = make_order("am_north_1", "Superior Not Stuck")
    r = send_up(stuck_test, "ceo")
    approval = r.json()["data"]
    for _ in range(4):
        decided = api("put", f"/approvals/{approval['id']}/decide", admin, json={"approve": True, "remarks": "Signed for the test."})
        approval = decided.json()["data"] if decided.status_code == 200 else approval
        if approval.get("status") != "PENDING":
            break
    check("an order a CEO sent up on an Area Manager's behalf clears and is released", approval.get("status") == "APPROVED" and status_of(stuck_test["id"]) == "CONFIRMED",
          f"{approval.get('status')} {status_of(stuck_test['id'])}")

    r = send_up({"id": 99999999, "order_number": "SO-NONE"}, "admin")
    check("an order that does not exist is a 404, not a quiet success", r.status_code == 404, f"{r.status_code} {r.text[:100]}")

    # The same rule for a proposal: its creator, the person it is assigned to,
    # and their superiors - nobody else.
    made = api("post", "/quotations/", owner, json={
        "organization_name": f"Raise Guard Proposal {TAG}", "contact_name": "Access Test",
        "email": f"raise.{TAG}@mailinator.com", "mobile_number": "+91 9812345670",
        "quotation_date": now.isoformat(), "validation_date": (now + timedelta(days=30)).isoformat(),
        "items": [{"sku": MODEL, "product": f"Access Panel {TAG}", "model": MODEL, "quantity": 1, "unit_price": 0, "discount": 0, "tax": 18}],
    })
    check("an Area Manager raises a proposal", made.status_code == 200, f"{made.status_code} {made.text[:140]}")

    if made.status_code == 200:
        quotation_id = made.json()["data"]["id"]
        created_quotations.append(quotation_id)

        def send_proposal(who, document_id=quotation_id):
            return api("post", "/approvals", token[who], json={
                "document_type": "QUOTATION", "document_id": document_id, "document_number": f"QT-{TAG}",
                "price_type": "ECP", "discount_percent": 0, "document_value": 1000,
            })

        for who in ("am_north_2", "zh_south", "am_south_1", "accounts", "coordinator"):
            r = send_proposal(who)
            check(f"{who} cannot send somebody else's proposal up",
                  r.status_code == 403 and "created this proposal" in r.text, f"{r.status_code} {r.text[:140]}")

        r = send_proposal("admin", 99999999)
        check("a proposal that does not exist is a 404", r.status_code == 404 and "Proposal not found" in r.text, f"{r.status_code} {r.text[:100]}")

        for who in ("am_north_1", "zh_north", "ceo", "admin"):
            r = send_proposal(who)
            check(f"{who} is not refused (the creator, and those above)", r.status_code != 403, f"{r.status_code} {r.text[:140]}")

    # ============================================================ 6. the coordinator
    banner("6. The coordinator: 0% takes 0; above 0% the full amount, or the order stays")

    def confirmed_order(label, advance):
        order = make_order("am_north_1", label, advance=advance)
        sign_off_order(order, owner)
        api("put", f"/orders/{order['id']}/status", owner, json={"status": "CONFIRMED"})
        made = api("post", "/proforma-invoices", owner, json={"sales_order_id": order["id"], "status": "DRAFT", "advance_percent": advance if advance is not None else 30})
        assert made.status_code < 400, made.text[:160]
        created_invoices.append(made.json()["data"]["id"])
        return api("get", f"/orders/{order['id']}", admin).json()["data"]

    def decide(order_id, **body):
        return api("put", f"/fulfilment/orders/{order_id}/decide", token["coordinator"], json={"approve": True, **body})

    thirty = confirmed_order("Thirty Percent", 30)
    oid = thirty["id"]
    expected = round(float(thirty["grand_total"]) * 0.30, 2)
    check("it is with the coordinator", status_of(oid) == "CONFIRMED", status_of(oid))

    for label, amount in (("nothing", 0), ("a negative figure", -500), ("a hundred rupees short", expected - 100), ("one rupee short", expected - 1)):
        r = decide(oid, advance_amount=amount)
        check(f"{label} is refused, saying what the terms ask",
              r.status_code == 400 and "30%" in r.text and "does not go on to Accounts" in r.text if amount >= 0 else r.status_code == 400,
              f"{r.status_code} {r.text[:200]}")
        check(f"and the order stays with the coordinator ({label})", status_of(oid) == "CONFIRMED", status_of(oid))

    r = decide(oid, advance_amount=float(thirty["grand_total"]) + 1000)
    check("more than the order is worth is refused", r.status_code == 400 and "more than the order" in r.text, f"{r.status_code} {r.text[:140]}")

    r = decide(oid)
    check("no figure at all is refused", r.status_code == 400, f"{r.status_code} {r.text[:140]}")

    r = decide(oid, advance_amount=expected)
    check("the calculated amount is accepted", r.status_code == 200 and status_of(oid) == "ADVANCE_ACCEPTED", f"{r.status_code} {r.text[:200]}")
    invoice = api("get", f"/proforma-invoices/{created_invoices[-1]}", admin).json()["data"]
    check("and is written on the invoice", abs(float(invoice["amount_paid"]) - expected) < 0.01, str(invoice["amount_paid"]))
    check("the order moves on to accounts from there", api("post", f"/orders/{oid}/process", token["coordinator"]).status_code == 200 and status_of(oid) == "ORDER_PROCESSED", status_of(oid))

    over = confirmed_order("Paid More", 30)
    more = round(float(over["grand_total"]) * 0.30 + 500, 2)
    r = decide(over["id"], advance_amount=more)
    check("more than the terms ask is accepted", r.status_code == 200 and status_of(over["id"]) == "ADVANCE_ACCEPTED", f"{r.status_code} {r.text[:160]}")

    zero = confirmed_order("No Advance", 0)
    zid = zero["id"]
    r = decide(zid, advance_amount=-1)
    check("at 0% a negative figure is still refused", r.status_code == 400, f"{r.status_code}")
    r = decide(zid, advance_amount=0, remarks="Pay against delivery.")
    check("at 0% an advance of 0 is accepted", r.status_code == 200 and status_of(zid) == "ADVANCE_ACCEPTED", f"{r.status_code} {r.text[:200]}")
    history = api("get", f"/orders/{zid}/activities", admin).json().get("data") or []
    check("and the order's history says nothing was asked for",
          any("No advance asked for" in str(a.get("description")) for a in history), str([a.get("description") for a in history][:3]))
    r = api("post", f"/orders/{zid}/process", token["coordinator"])
    check("it goes on to accounts", r.status_code == 200 and status_of(zid) == "ORDER_PROCESSED", f"{r.status_code} {r.text[:140]}")
    r = api("put", f"/fulfilment/orders/{zid}/decide", token["accounts"], json={"approve": True, "remarks": "Nothing due up front."})
    check("accounts verify it with no payment date, as nothing was paid", r.status_code == 200 and status_of(zid) == "PAYMENT_VERIFIED", f"{r.status_code} {r.text[:200]}")

    zero_paid = confirmed_order("No Advance But Paid", 0)
    r = decide(zero_paid["id"], advance_amount=750)
    invoice = api("get", f"/proforma-invoices/{created_invoices[-1]}", admin).json()["data"]
    check("at 0% money that did arrive is still recorded", r.status_code == 200 and abs(float(invoice["amount_paid"]) - 750) < 0.01, f"{r.status_code} {invoice.get('amount_paid')}")

    # ======================================================== 7. the Masters permission
    banner("7. The Masters permission is the super admin's to give")

    zh_role = sql("select id from roles where role_name = 'Zonal Head'")[0][0]
    zh_held_it = bool(sql("select 1 from role_permissions where role_id = :r and permission_id = :p", r=zh_role, p=perm_id))
    undo.append(("delete from role_permissions where role_id = :r and permission_id = :p", {"r": role_id, "p": perm_id}))
    sql("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) values (cast(:i as uuid), :r, :p, now(), now())", i=str(uuid.uuid4()), r=role_id, p=perm_id)
    holder = login(email_for("am_north_2"), TEAM_PASSWORD)

    r = api("get", "/approvals/rules", holder)
    check("somebody holding it can open Sales Order Approval", r.status_code == 200, f"{r.status_code}")
    r = api("post", f"/rbac/roles/{zh_role}/permissions/{perm_id}", holder)
    check("but cannot give it to another role", r.status_code == 403 and "Super Admin" in r.text, f"{r.status_code} {r.text[:120]}")
    check("and nothing was granted by trying", zh_held_it or not sql("select 1 from role_permissions where role_id = :r and permission_id = :p", r=zh_role, p=perm_id))
    r = api("delete", f"/rbac/roles/{role_id}/permissions/{perm_id}", holder)
    check("nor take it away from their own role - or anybody's", r.status_code == 403, f"{r.status_code} {r.text[:120]}")

    if zh_held_it:
        print("  NOTE  the Zonal Head role already holds it on this database - not granted or taken away by this test")
    else:
        r = api("post", f"/rbac/roles/{zh_role}/permissions/{perm_id}", admin)
        check("the super admin can give it", r.status_code in (200, 201), f"{r.status_code} {r.text[:120]}")
        undo.append(("delete from role_permissions where role_id = :r and permission_id = :p", {"r": zh_role, "p": perm_id}))
    r = api("get", "/approvals/rules", token["zh_north"])
    check("and the person it was given to can use it at once", r.status_code == 200, f"{r.status_code}")
    r = api("get", "/approvals/rules", token["admin"])
    check("a super admin always can, with or without the tick", r.status_code == 200, f"{r.status_code}")

    # ======================================================= 8. the assigned person
    banner("8. The person an order is assigned to can open it and work it - by their account, not their name")

    am1_id = sql("select id from users where email = :e", e=email_for("am_north_1"))[0][0]
    am2_id = sql("select id from users where email = :e", e=email_for("am_north_2"))[0][0]
    zh_id = sql("select id from users where email = :e", e=email_for("zh_north"))[0][0]

    r = api("post", "/orders", token["zh_north"], json=order_body("Handed Down", assigned=NAME["am_north_1"]))
    assert r.status_code == 200, r.text[:200]
    handed = r.json()["data"]
    created_orders.append(handed["id"])
    check("the order records who it is assigned to as a person, not only a name", handed.get("assigned_to_id") == str(am1_id), str(handed.get("assigned_to_id")))

    def opens(who, order_id=handed["id"]):
        return api("get", f"/orders/{order_id}", token[who]).status_code

    def listed_for(who, label="Handed Down"):
        r = api("get", "/orders", token[who], params={"search": f"{label} {TAG}"})
        return {row["id"] for row in rows(r)} if r.status_code == 200 else set()

    check("the Area Manager it is assigned to opens it", opens("am_north_1") == 200, str(opens("am_north_1")))
    check("and finds it in their list", handed["id"] in listed_for("am_north_1"))
    check("and reads its history", api("get", f"/orders/{handed['id']}/activities", token["am_north_1"]).status_code == 200)
    check("the other Area Manager under the same Zonal Head cannot open it", opens("am_north_2") == 403 and handed["id"] not in listed_for("am_north_2"), str(opens("am_north_2")))
    check("nor can the other zone", opens("am_south_1") == 403 and opens("zh_south") == 403)
    check("the Zonal Head who raised it still can", opens("zh_north") == 200 and handed["id"] in listed_for("zh_north"))

    def page_says_can_edit(who):
        return (api("get", f"/orders/{handed['id']}", token[who]).json().get("data") or {}).get("can_edit")

    check("the page is told the assignee may edit it, so its Edit controls show", page_says_can_edit("am_north_1") is True, str(page_says_can_edit("am_north_1")))
    check("and the Zonal Head who raised it, and a super admin, the same", page_says_can_edit("zh_north") is True and page_says_can_edit("admin") is True)

    # They work it: edit, log on it, send it up.
    r = api("put", f"/orders/{handed['id']}", token["am_north_1"], json={"technical_notes": "The assignee's own note"})
    check("the assignee can change it", r.status_code == 200 and r.json()["data"]["technical_notes"] == "The assignee's own note", f"{r.status_code} {r.text[:120]}")
    check("and the answer to that edit still tells the page they may edit", r.status_code == 200 and r.json()["data"].get("can_edit") is True)
    r = api("post", f"/orders/{handed['id']}/activities", token["am_north_1"], json={"remarks": "Called the customer."})
    check("log on it", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    r = api("put", f"/orders/{handed['id']}", token["am_north_1"], json={"assigned_to": NAME["zh_north"]})
    check("but cannot hand it upwards: the choice is themselves and the people below them", r.status_code == 400 and "Choose yourself" in r.text, f"{r.status_code} {r.text[:120]}")

    worked = make_order("zh_north", "Worked By Assignee", assigned=NAME["am_north_1"])
    r = send_up(worked, "am_north_1")
    sent = (r.json() or {}).get("data") if r.status_code == 200 else None
    check("the assignee can send it for approval", r.status_code == 200 and sent is not None, f"{r.status_code} {r.text[:140]}")
    check("on the chain of the person who raised it (AVP then CEO), recorded as theirs",
          sent is not None and [s["role"] for s in sent["steps"]] == ["AVP", "CEO"] and sent["requested_by_name"] == NAME["zh_north"], str(sent and (sent["steps"], sent["requested_by_name"])))
    history = api("get", f"/orders/{worked['id']}/activities", admin).json().get("data") or []
    check("and the history says who actually sent it", any(f"by {NAME['am_north_1']} on behalf of {NAME['zh_north']}" in str(a.get("description")) for a in history), str([a.get("description") for a in history][:4]))

    # Sent for approval: the form is no longer theirs. They still open it.
    check("once sent for approval the order is with the approvers", status_of(worked["id"]) == "PENDING_APPROVAL", status_of(worked["id"]))
    check("the assignee still opens it, and finds it in their list",
          opens("am_north_1", worked["id"]) == 200 and worked["id"] in listed_for("am_north_1", "Worked By Assignee"))
    r = api("put", f"/orders/{worked['id']}", token["am_north_1"], json={"technical_notes": "After it went up"})
    check("but cannot change it any more, and is told why", r.status_code == 403 and "no longer a draft" in r.text, f"{r.status_code} {r.text[:140]}")
    check("the page is told, so its Edit controls go",
          (api("get", f"/orders/{worked['id']}", token["am_north_1"]).json()["data"]).get("can_edit") is False)
    check("nor can they log on it or move it", api("post", f"/orders/{worked['id']}/activities", token["am_north_1"], json={"remarks": "Late"}).status_code == 403
          and api("put", f"/orders/{worked['id']}/status", token["am_north_1"], json={"status": "CANCELLED"}).status_code == 403)
    check("while the Zonal Head who raised it still may",
          (api("get", f"/orders/{worked['id']}", token["zh_north"]).json()["data"]).get("can_edit") is True)

    r = send_up(worked, "am_north_1")
    check("nor send it up again: it is no longer a draft", r.status_code == 403 and "no longer a draft" in r.text, f"{r.status_code} {r.text[:140]}")

    r = send_up(worked, "am_north_2")
    check("the other Area Manager still cannot send it up, nor change it",
          r.status_code == 403 and "created this order" in r.text and api("put", f"/orders/{worked['id']}", token["am_north_2"], json={"technical_notes": "x"}).status_code == 403, f"{r.status_code} {r.text[:120]}")

    # Told about it by who they are. Logging an activity is what rings the bell.
    sql("delete from notifications where module = 'sales_order' and entity_id = :i", i=handed["id"])  # this test's own order: start the count again
    r = api("post", f"/orders/{handed['id']}/activities", token["zh_north"], json={"remarks": "Zonal Head's note"})
    told = {str(row[0]) for row in sql("select distinct user_id from notifications where module = 'sales_order' and entity_id = :i", i=handed["id"])}
    check("the assignee is notified of what happens on it", str(am1_id) in told and r.status_code == 200, f"{r.status_code} {sorted(told)}")
    check("the Area Manager it was not assigned to is not", str(am2_id) not in told)

    # Moving it.
    r = api("put", f"/orders/{handed['id']}", token["zh_north"], json={"assigned_to": NAME["am_north_2"]})
    check("reassigned, the order records the new person", r.status_code == 200 and r.json()["data"]["assigned_to_id"] == str(am2_id), f"{r.status_code} {r.text[:120]}")
    check("and the answer to that edit still carries the flag, as the page replaces what it shows with it", r.json()["data"].get("can_edit") is True)
    check("the first assignee loses it - to open and to change - and the second gains it",
          opens("am_north_1") == 403 and opens("am_north_2") == 200 and handed["id"] in listed_for("am_north_2")
          and api("put", f"/orders/{handed['id']}", token["am_north_1"], json={"technical_notes": "Still mine?"}).status_code == 403
          and api("put", f"/orders/{handed['id']}", token["am_north_2"], json={"technical_notes": "Now mine"}).status_code == 200)

    # A name is not a person: take the second assignee's name and see what it buys.
    first, last = sql("select first_name, last_name from users where id = :u", u=am1_id)[0]
    undo.append(("update users set first_name = :f, last_name = :l where id = :u", {"f": first, "l": last, "u": am1_id}))
    sql("update users set first_name = 'Deepa', last_name = 'Iyer' where id = :u", u=am1_id)
    check("somebody who renames themselves to the assignee's name still cannot open it, or change it",
          opens("am_north_1") == 403 and handed["id"] not in listed_for("am_north_1")
          and api("put", f"/orders/{handed['id']}", token["am_north_1"], json={"technical_notes": "By name"}).status_code == 403)
    sql("delete from notifications where module = 'sales_order' and entity_id = :i", i=handed["id"])
    r = api("post", f"/orders/{handed['id']}/activities", token["zh_north"], json={"remarks": "Another note"})
    told = {str(row[0]) for row in sql("select distinct user_id from notifications where module = 'sales_order' and entity_id = :i", i=handed["id"])}
    check("nor is told about it - the person it is assigned to is", r.status_code == 200 and str(am1_id) not in told and str(am2_id) in told, f"{r.status_code} {sorted(told)}")
    api("put", f"/orders/{handed['id']}", token["zh_north"], json={"assigned_to": NAME["zh_north"]})  # move it off that name, so the name is chosen afresh
    r = api("put", f"/orders/{handed['id']}", token["zh_north"], json={"assigned_to": "Deepa Iyer"})
    check("and a name two active people now share cannot be assigned to", r.status_code == 400 and "More than one person" in r.text, f"{r.status_code} {r.text[:120]}")
    sql("update users set first_name = :f, last_name = :l where id = :u", f=first, l=last, u=am1_id)
    undo.pop()

    # --- what working an order does not give the assignee
    banner("8b. The assignee fills it in as a draft - not to delete, not to sign off, not once it has gone on")

    # Every way an order is given its assignee records the person.
    for label, order in (
        ("left to the default", make_order("am_north_1", "Default Id")),
        ("sent as null", None),
    ):
        if order is None:
            r = api("post", "/orders", owner, json={**order_body("Null Id"), "assigned_to": None})
            order = r.json()["data"]
            created_orders.append(order["id"])
        check(f"an order whose Assigned To was {label} records the person, not only the name", order.get("assigned_to_id") == str(am1_id), str(order.get("assigned_to_id")))

    # Delete: the creator and those above, not the person it was handed to.
    gone = make_order("zh_north", "Handed To Delete", assigned=NAME["am_north_1"])
    r = api("delete", f"/orders/{gone['id']}", token["am_north_1"])
    check("the assignee cannot delete the order", r.status_code == 403 and "created this order" in r.text, f"{r.status_code} {r.text[:140]}")
    check("and it is still there", api("get", f"/orders/{gone['id']}", token["zh_north"]).status_code == 200)
    r = api("delete", f"/orders/{gone['id']}", token["am_north_2"])
    check("nor can anybody else outside its line", r.status_code == 403, f"{r.status_code} {r.text[:140]}")
    r = api("delete", f"/orders/{gone['id']}", token["zh_north"])
    check("the Zonal Head who raised it can", r.status_code in (200, 204), f"{r.status_code} {r.text[:140]}")
    check("and it is gone", api("get", f"/orders/{gone['id']}", admin).status_code == 404)

    # Calling an order off is final: not for the assignee.
    called_off = make_order("zh_north", "Handed To Cancel", assigned=NAME["am_north_1"])
    r = api("put", f"/orders/{called_off['id']}/status", token["am_north_1"], json={"status": "CANCELLED"})
    check("the assignee cannot cancel the order", r.status_code == 403 and "cancel" in r.text and status_of(called_off["id"]) == "DRAFT", f"{r.status_code} {r.text[:140]}")
    r = api("post", f"/orders/{called_off['id']}/activities", token["am_north_1"], json={"remarks": "Calling it off", "status": "CANCELLED"})
    check("nor by logging it as an activity", r.status_code == 403 and status_of(called_off["id"]) == "DRAFT", f"{r.status_code} {r.text[:140]}")
    r = api("put", f"/orders/{called_off['id']}/status", token["zh_north"], json={"status": "CANCELLED"})
    check("the Zonal Head who raised it can", r.status_code == 200 and status_of(called_off["id"]) == "CANCELLED", f"{r.status_code} {r.text[:140]}")

    # Signatures: the assignee is held to what their own authority needs, never to
    # less than the creator's.
    def steps(approval):
        return [step["role"] for step in approval["steps"]] if approval else None

    boss = make_order("founder", "Founder Order", advance=30, assigned=NAME["am_north_1"])
    r = send_up(boss, "founder")
    check("a Founder sending their own order up is within their own authority (no chain)",
          r.status_code == 200 and (r.json() or {}).get("data") is None, f"{r.status_code} {r.text[:140]}")
    r = send_up(boss, "am_north_1")
    sent = (r.json() or {}).get("data") if r.status_code == 200 else None
    check("the Area Manager it is assigned to cannot use that: it asks for the AVP then the CEO",
          sent is not None and steps(sent) == ["AVP", "CEO"], f"{r.status_code} {r.text[:200]}")
    check("and recorded as the Area Manager's own request, so it is found up their line (and theirs to withdraw)",
          sent is not None and sent["requested_by_name"] == NAME["am_north_1"], str(sent and sent["requested_by_name"]))

    if sent is not None:
        waiting_for = {n: [row["id"] for row in rows(api("get", "/approvals/pending", token[n]))] for n in ("avp", "ceo")}
        check("the AVP has it waiting, the CEO not yet", sent["id"] in waiting_for["avp"] and sent["id"] not in waiting_for["ceo"], str(waiting_for))
        step = None

        for who in ("avp", "ceo"):
            step = api("put", f"/approvals/{sent['id']}/decide", token[who], json={"approve": True, "remarks": "Signed for the test."})
            check(f"the {who.upper()} can sign it - it does not fall to a super admin", step.status_code == 200, f"{step.status_code} {step.text[:140]}")

        check("and the order is then confirmed", status_of(boss["id"]) == "CONFIRMED", status_of(boss["id"]))

    boss2 = make_order("founder", "Founder Order Two", advance=30, assigned=NAME["am_north_1"])
    r = api("put", f"/orders/{boss2['id']}/status", token["am_north_1"], json={"status": "CONFIRMED"})
    check("and the Area Manager cannot confirm it without that approval", r.status_code == 409 and "approved" in r.text, f"{r.status_code} {r.text[:160]}")
    check("it is still a draft", status_of(boss2["id"]) == "DRAFT", status_of(boss2["id"]))
    r = api("put", f"/orders/{boss2['id']}/status", token["founder"], json={"status": "CONFIRMED"})
    check("while the Founder, whose order it is, confirms it as before", r.status_code == 200 and status_of(boss2["id"]) == "CONFIRMED", f"{r.status_code} {r.text[:160]}")

    chief = make_order("avp", "Avp Order", advance=30, assigned=NAME["am_north_1"])
    r = send_up(chief, "avp")
    sent = (r.json() or {}).get("data") if r.status_code == 200 else None
    check("an AVP's own order goes to the CEO only", sent is not None and steps(sent) == ["CEO"], f"{r.status_code} {r.text[:160]}")
    chief2 = make_order("avp", "Avp Order Two", advance=30, assigned=NAME["am_north_1"])
    r = send_up(chief2, "am_north_1")
    sent = (r.json() or {}).get("data") if r.status_code == 200 else None
    check("the same order sent up by the Area Manager it is assigned to asks for the AVP as well",
          sent is not None and steps(sent) == ["AVP", "CEO"], f"{r.status_code} {r.text[:160]}")

    # The order an assignee did raise themselves is unchanged: their own chain.
    r = send_up(make_order("am_north_1", "Own Order", advance=30), "am_north_1")
    check("an Area Manager's own order is still the AVP then the CEO", (r.json() or {}).get("data") and steps(r.json()["data"]) == ["AVP", "CEO"], f"{r.status_code} {r.text[:120]}")

    # Past the draft the assignee follows the order but does not work it.
    invoiced = make_order("zh_north", "Handed Then Confirmed", advance=30, assigned=NAME["am_north_1"])
    sign_off_order(invoiced, token["zh_north"])
    api("put", f"/orders/{invoiced['id']}/status", token["zh_north"], json={"status": "CONFIRMED"})
    check("the order is confirmed", status_of(invoiced["id"]) == "CONFIRMED", status_of(invoiced["id"]))
    r = api("get", f"/orders/{invoiced['id']}", token["am_north_1"])
    check("the assignee still opens it, and is told it is not theirs to change", r.status_code == 200 and r.json()["data"].get("can_edit") is False, f"{r.status_code} {r.text[:100]}")
    check("it is refused when they try to change it", api("put", f"/orders/{invoiced['id']}", token["am_north_1"], json={"technical_notes": "x"}).status_code == 403)
    made = api("post", "/proforma-invoices", token["am_north_1"], json={"sales_order_id": invoiced["id"], "status": "DRAFT", "advance_percent": 30})
    check("and refused when they try to raise its proforma invoice", made.status_code == 403, f"{made.status_code} {made.text[:140]}")
    made = api("post", "/proforma-invoices", token["zh_north"], json={"sales_order_id": invoiced["id"], "status": "DRAFT", "advance_percent": 30})
    check("which the Zonal Head who raised it can", made.status_code < 400, f"{made.status_code} {made.text[:140]}")
    if made.status_code < 400:
        created_invoices.append(made.json()["data"]["id"])

    # A coordinator reads an order from the moment it is confirmed; once it has gone
    # to accounts it is not theirs to change, and the page is told so.
    coordinator_view = api("get", f"/orders/{thirty['id']}", token["coordinator"])
    check("an order the coordinator may only read says so (can_edit false), as the server enforces",
          status_of(thirty["id"]) == "ORDER_PROCESSED"
          and coordinator_view.status_code == 200 and coordinator_view.json()["data"].get("can_edit") is False
          and api("put", f"/orders/{thirty['id']}", token["coordinator"], json={"technical_notes": "x"}).status_code == 403,
          f"{coordinator_view.status_code} {coordinator_view.text[:120]}")

    # An old order that carries only a name stays name-only until a person is chosen.
    legacy = make_order("zh_north", "Old Typed Name", assigned=NAME["am_north_1"])
    sql("update sales_order set assigned_to_id = null where id = :i", i=legacy["id"])
    r = api("put", f"/orders/{legacy['id']}", token["zh_north"], json={"assigned_to": NAME["am_north_1"], "technical_notes": "Saved as it is"})
    check("saving it as it is does not turn the typed name into access", r.status_code == 200 and r.json()["data"].get("assigned_to_id") is None, f"{r.status_code} {r.text[:140]}")
    check("so the person named still cannot open or change it", opens("am_north_1", legacy["id"]) == 403
          and api("put", f"/orders/{legacy['id']}", token["am_north_1"], json={"technical_notes": "By name"}).status_code == 403)

    # ============================================================ 9. the lookups
    banner("9. The user and role lookups are not open")

    some = str(uuid.uuid4())
    for label, path in (("users by role", f"/users/by-roles?role_ids={some}"),
                        ("a user's roles", f"/users/{some}/role-ids"),
                        ("user names", f"/users/names?user_ids={some}")):
        anonymous = requests.get(f"{BASE}{path}")
        check(f"{label}: nothing for somebody not signed in", anonymous.status_code != 200 and "user_ids" not in anonymous.text and "role_ids" not in anonymous.text and '"names"' not in anonymous.text,
              f"{anonymous.status_code} {anonymous.text[:80]}")
        signed_in = api("get", path, owner)
        check(f"{label}: and nothing for an Area Manager", signed_in.status_code != 200, f"{signed_in.status_code} {signed_in.text[:80]}")

    anonymous = requests.get(f"{BASE}/roles/")
    check("the role list needs a login", anonymous.status_code in (401, 403), str(anonymous.status_code))

    def role_names(who):
        r = api("get", "/roles/", token[who])
        return r.status_code, {row["role_name"] for row in rows(r)} if r.status_code == 200 else set()

    code, names = role_names("am_north_1")
    check("an Area Manager is not handed every role and its id", code == 200 and not ({"CEO", "Founder", "AVP", "Zonal Head", "Super Admin"} & names), f"{code} {sorted(names)}")
    code, names = role_names("zh_north")
    check("a Zonal Head sees the roles below theirs, and only those",
          code == 200 and "Area Manager" in names and not ({"CEO", "Founder", "AVP", "Zonal Head", "Super Admin"} & names), f"{code} {sorted(names)}")
    code, names = role_names("admin")
    check("a super admin sees them all", code == 200 and {"CEO", "Founder", "Area Manager"} <= names, f"{code} {sorted(names)}")

    # Holding role.read directly used to be enough, through an alias, to create roles.
    read_perm = sql("select id from permissions where permission_name = 'role.read'")
    am_role = role_id
    if read_perm and not sql("select 1 from role_permissions where role_id = :r and permission_id = :p", r=am_role, p=read_perm[0][0]):
        undo.append(("delete from role_permissions where role_id = :r and permission_id = :p", {"r": am_role, "p": read_perm[0][0]}))
        sql("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) values (cast(:i as uuid), :r, :p, now(), now())", i=str(uuid.uuid4()), r=am_role, p=read_perm[0][0])
    else:
        print("  NOTE  the Area Manager role already holds role.read (or it does not exist) - the alias check below runs as it stands")

    for who in ("am_north_1", "zh_north"):
        r = api("post", "/roles/", token[who], json={"role_name": f"Access Test Role {TAG}", "description": "must not be created"})
        if r.status_code == 200:
            created_roles.append(f"Access Test Role {TAG}")
        check(f"{who} cannot create a role, even holding role.read", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

    r = api("post", "/roles/", admin, json={"role_name": f"Access Test Role {TAG}", "description": "created by the access test"})
    created_roles.append(f"Access Test Role {TAG}")
    check("a super admin can", r.status_code == 200, f"{r.status_code} {r.text[:100]}")

    # ============================================================ 9b. names
    banner("9b. A person cannot take a colleague's name to be found as them")

    # Older orders and every proforma invoice carry the assignee only as a name, and the bell
    # finds a person by it. Anybody may rename themselves, so a name another active
    # person holds is refused, whether typed as the full name or as the first name alone.
    am2_first, am2_last = sql("select first_name, last_name from users where id = :u", u=am2_id)[0]
    undo.append(("update users set first_name = :f, last_name = :l where id = :u", {"f": am2_first, "l": am2_last, "u": am2_id}))

    def rename(first, last, who="am_north_2"):
        return api("put", "/profile/", token[who], json={"first_name": first, "last_name": last})

    def names_of(user_id):
        return tuple(sql("select first_name, last_name from users where id = :u", u=user_id)[0])

    r = rename("Anil", "Kumar")
    check("taking the full name of an active colleague is refused, saying why", r.status_code == 400 and "already a name on file" in r.text, f"{r.status_code} {r.text[:160]}")
    r = rename("  anil   KUMAR ", "")
    check("however it is spaced or cased", r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = rename("Anil Kumar", "Zed")
    check("and so is typing the colleague's whole name into the first-name box", r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    for label, first, last in (("a zero-width space", "Ani\u200bl", "Kumar"), ("full-width letters", "Ａｎｉｌ", "Ｋｕｍａｒ"), ("a no-break space", "Anil\u00a0", "Kumar")):
        r = rename(first, last)
        check(f"a name that only looks different is refused too ({label})", r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    check("nothing was changed by the refused tries", names_of(am2_id) == (am2_first, am2_last), str(names_of(am2_id)))

    r = rename(am2_first, am2_last)
    check("saving the name you already have is not refused (the form posts it back)", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    r = rename("Anil", "Mehra")
    check("sharing only a first name with somebody is not a clash", r.status_code == 200 and names_of(am2_id) == ("Anil", "Mehra"), f"{r.status_code} {r.text[:120]}")
    r = rename(am2_first, am2_last)
    check("and the name can be put back", r.status_code == 200 and names_of(am2_id) == (am2_first, am2_last), f"{r.status_code} {r.text[:120]}")

    # Two people taking the same free name in the same instant: one of them gets it.
    import threading

    south_id = sql("select id from users where email = :e", e=email_for("am_south_1"))[0][0]
    south_first, south_last = sql("select first_name, last_name from users where id = :u", u=south_id)[0]
    undo.append(("update users set first_name = :f, last_name = :l where id = :u", {"f": south_first, "l": south_last, "u": south_id}))
    both_won = []

    for round_no in range(8):
        wanted = (f"Racer{TAG}{round_no}", "Samename")
        answers, gate = [], threading.Barrier(2)

        def race(who):
            gate.wait()
            answers.append(rename(*wanted, who=who).status_code)

        threads = [threading.Thread(target=race, args=(who,)) for who in ("am_north_2", "am_south_1")]
        [t.start() for t in threads]
        [t.join() for t in threads]

        if answers.count(200) != 1:
            both_won.append((round_no, answers))

        rename(am2_first, am2_last, who="am_north_2")
        rename(south_first, south_last, who="am_south_1")

    check("when two people ask for the same free name at once, exactly one gets it - every time", not both_won, str(both_won))
    check("and both are put back as they were", names_of(am2_id) == (am2_first, am2_last) and names_of(south_id) == (south_first, south_last))

    # The Users routes are another door to the same name, open to roles that only read users.
    def new_person(who, first, last, tag):
        email = f"acc.{TAG.lower()}.{tag}@mailinator.com"
        undo.append(("delete from users where email = :e", {"e": email}))
        return api("post", "/users/", token[who], json={
            "first_name": first, "last_name": last, "email": email, "phone_number": "+91 9812345670",
            "employee_id": f"ACC-{TAG}-{tag.upper()}", "role_ids": [], "company_ids": [],
        })

    # Adding a person is its own permission: seeing Accounts is not enough.
    r = new_person("zh_north", "Zed", "Newcomer", "noperm")
    check("a Zonal Head, who can read users, cannot add one", r.status_code == 403 and "user.create" in r.text, f"{r.status_code} {r.text[:140]}")
    r = new_person("am_north_1", "Zed", "Newcomer", "noperm2")
    check("nor can an Area Manager", r.status_code == 403, f"{r.status_code} {r.text[:140]}")
    check("and no account was made", not sql("select 1 from users where email like :e", e=f"acc.{TAG.lower()}.noperm%@mailinator.com"))

    # Given that permission, they are still held to the name rule (a super admin is not).
    zh_role = sql("select role_id from user_roles where user_id = :u limit 1", u=zh_id)[0][0]
    create_perm = sql("select id from permissions where permission_name = 'user.create'")[0][0]
    had_it = bool(sql("select 1 from role_permissions where role_id = :r and permission_id = :p", r=zh_role, p=create_perm))

    if not had_it:
        undo.append(("delete from role_permissions where role_id = :r and permission_id = :p", {"r": zh_role, "p": create_perm}))
        sql("insert into role_permissions (id, role_id, permission_id, created_at, updated_at) values (cast(:i as uuid), :r, :p, now(), now())",
            i=str(uuid.uuid4()), r=zh_role, p=create_perm)

    r = new_person("zh_north", "Anil", "Kumar", "clash")
    check("somebody who may add users but is not a super admin cannot add a second 'Anil Kumar'",
          r.status_code == 400 and "already a name on file" in r.text, f"{r.status_code} {r.text[:160]}")
    check("and no account was made", not sql("select 1 from users where email = :e", e=f"acc.{TAG.lower()}.clash@mailinator.com"))
    r = new_person("zh_north", "Anil", "Verma", "share")
    check("sharing only a first name is fine there too", r.status_code in (200, 201), f"{r.status_code} {r.text[:160]}")
    r = new_person("admin", "Anil", "Kumar", "namesake")
    check("a super admin can set up a namesake when the business has one", r.status_code in (200, 201), f"{r.status_code} {r.text[:160]}")

    # What it protects: an order that carries only a name still tells that person, and nobody who tried to take it.
    sql("delete from notifications where module = 'sales_order' and entity_id = :i", i=legacy["id"])
    r = api("post", f"/orders/{legacy['id']}/activities", token["zh_north"], json={"remarks": "Name-only order"})
    told = {str(row[0]) for row in sql("select distinct user_id from notifications where module = 'sales_order' and entity_id = :i", i=legacy["id"])}
    check("an order carrying only the name 'Anil Kumar' still tells Anil Kumar, and not the person who tried to be him",
          r.status_code == 200 and str(am1_id) in told and str(am2_id) not in told, f"{r.status_code} {sorted(told)}")

    # ============================================================ 9c. stock on the desk's order view
    banner("9c. The desk's order view does not hand the shelf to whoever raised the order")

    def desk_view(who, order_id):
        r = api("get", f"/fulfilment/orders/{order_id}", token[who])
        return r.status_code, (r.json().get("data") if r.status_code == 200 else None)

    for who in ("am_north_1", "zh_north", "avp"):
        code, data = desk_view(who, over["id"])
        check(f"{who} may open it, and is told there is no stock for them", code == 200 and data["stock_visible"] is False, f"{code} {str(data)[:120]}")
        check(f"and is sent no stock, no movements - not even the keys ({who})", code == 200 and "stock" not in data and "stock_movements" not in data, str(list((data or {}).keys())))
        check(f"but still the order itself and its history ({who})", code == 200 and data["order"]["id"] == over["id"] and "activities" in data)

    for who in ("ceo", "founder", "admin"):
        code, data = desk_view(who, over["id"])
        check(f"{who} is shown the shelf behind the order", code == 200 and data["stock_visible"] is True and isinstance(data.get("stock"), list) and data["stock"], f"{code} {str(data)[:140]}")
        check(f"and what it has taken off it ({who})", code == 200 and isinstance(data.get("stock_movements"), list))

finally:
    banner("10. Putting everything back")

    try:
        from sqlalchemy import text

        from app.database.mongodb import sync_mongo_db
        from app.database.postgres import SessionLocal
        from app.services.inventory_service import InventoryService

        for statement, params in reversed(undo):
            sql(statement, **params)

        removed_units = InventoryService.items_col.delete_many({"serial_number": {"$in": SERIALS}}).deleted_count

        if created_orders:
            sync_mongo_db["inventory_movements"].delete_many({"order_id": {"$in": created_orders}})

        session = SessionLocal()

        def run(statement, **params):
            try:
                session.execute(text(statement), params)
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_invoices:
            run("delete from notifications where module = 'proforma_invoice' and entity_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice_activity where proforma_invoice_id = any(:ids)", ids=created_invoices)
            run("delete from sales_proforma_invoice where id = any(:ids)", ids=created_invoices)

        if created_roles:
            run("delete from roles where role_name = any(:names)", names=created_roles)

        if created_quotations:
            run("delete from notifications where module = 'quotation' and entity_id = any(:ids)", ids=created_quotations)
            run("delete from sales_approval where document_type = 'QUOTATION' and document_id = any(:ids)", ids=created_quotations)
            run("delete from sales_quotation_activity where quotation_id = any(:ids)", ids=created_quotations)
            run("delete from sales_quotation where id = any(:ids)", ids=created_quotations)

        if created_orders:
            run("delete from notifications where module = 'sales_order' and entity_id = any(:ids)", ids=created_orders)
            run("delete from sales_approval where document_type = 'SALES_ORDER' and document_id = any(:ids)", ids=created_orders)
            run("delete from sales_order_activity where sales_order_id = any(:ids)", ids=created_orders)
            from seed_sales_team import drop_customers_from

            drop_customers_from(created_orders)
            run("delete from sales_order where id = any(:ids)", ids=created_orders)

        session.commit()

        left = session.execute(text("select count(*) from sales_order where id = any(:ids)"), {"ids": created_orders or [0]}).scalar()
        admins = session.execute(text("select count(*) from users where is_super_admin and email = :e"), {"e": email_for("am_north_2")}).scalar()
        granted = session.execute(text("select count(*) from role_permissions rp join permissions p on p.id = rp.permission_id where p.permission_name = :p"), {"p": MANAGE}).scalar()
        session.close()

        print(f"   removed {len(created_orders)} orders, {removed_units} catalogue units")
        check("every order it made is gone", left == 0, str(left))
        check("Deepa Iyer is not left a super admin", admins == 0, str(admins))
        check("the Masters permission is held by exactly the roles that held it before", granted == (granted_before or 0), f"{granted} vs {granted_before}")
    except Exception as exc:  # noqa: BLE001
        print("   cleanup failed:", exc)
        failed.append("cleanup")

print(f"\n{len(passed)} passed, {len(failed)} failed")

for name in failed:
    print("  FAILED:", name)

sys.exit(1 if failed else 0)
