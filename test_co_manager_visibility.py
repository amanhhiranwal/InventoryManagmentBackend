"""Someone who reports to two managers: both see the work, the list names both.

Builds a throwaway team under the seeded sales chart:

    CEO -> AVP 1, AVP 2, AVP 3 (a bystander)
    AVP 1 -> Zonal Head A, Zonal Head B
    Zonal Head A   also reports to AVP 2        (two AVPs over one Zonal Head)
    Area Manager A reports to Zonal Head A
    Area Manager B reports to Zonal Head B and also to AVP 2
                                                (a Zonal Head and an AVP - two
                                                 different roles - over one person)

and checks that a lead and an opportunity raised by each of them shows up
for *both* of their managers, whatever the managers' roles, for everyone
above, and for nobody else. Then that the Users list names both managers,
that a second manager is held to the Reports To rules, and that taking the
second manager off takes their view of the person's work away again.

Everything it creates is removed again in the finally block.

Run inside the backend container:  python test_co_manager_visibility.py
"""

import sys
import uuid

import requests

sys.path.insert(0, "/app")

BASE = "http://localhost:8000/api/v1"
ADMIN = ("superadmin@mailinator.com", "password123")
PASSWORD = "Password@123"
TAG = uuid.uuid4().hex[:6]

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   {detail}" if detail and not condition else ""))


def login(email, password):
    r = requests.post(f"{BASE}/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    body = r.json()
    return body.get("data", body)["access_token"]


def settled(user_id):
    """Treat a freshly made account as one whose owner has signed in.

    A new account may do nothing but change its temporary password (see
    test_first_login.py). This suite is about who sees whose work.
    """

    from app.database.postgres import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user is not None:
            user.must_change_password = False
            db.commit()
    finally:
        db.close()


def api(method, path, token, **kw):
    return requests.request(method, f"{BASE}{path}", headers={"Authorization": f"Bearer {token}"}, **kw)


def rows(response):
    body = response.json()
    return body if isinstance(body, list) else body.get("data", [])


created_users, created_leads, created_opportunities, created_companies = [], [], [], []

try:
    admin = login(*ADMIN)
    print("Signed in as the super admin.\n")

    by_name = {r["role_name"]: r for r in rows(api("get", "/rbac/roles", admin))}

    # --------------------------------------------------------------- company
    r = api("post", "/companies/", admin, json={
        "company_name": f"Twomanagers {TAG}",
        "company_code": f"TWM{TAG}",
        "email": f"twomanagers.{TAG}@mailinator.com",
        "phone_number": "9000000000",
        "address_line_1": "1 Test Street",
        "city": "Pune",
        "state": "Maharashtra",
        "country": "India",
        "postal_code": "411001",
    })
    r.raise_for_status()
    company = r.json().get("data", r.json())["id"]
    created_companies.append(company)

    # ----------------------------------------------------------------- team
    print("1. The team, with two managers over two of them")

    def make_user(label, role, manager_id=None, also=()):
        r = api("post", "/users/", admin, json={
            "first_name": label,
            "last_name": TAG,
            "email": f"{label.lower()}.{TAG}@mailinator.com",
            "password": PASSWORD,
            "phone_number": "9000000001",
            "employee_id": f"EMP-{label.upper()}-{TAG}",
            "role_ids": [by_name[role]["id"]],
            "company_ids": [company],
            "reports_to_id": manager_id,
            "also_reports_to_ids": list(also),
        })
        if r.status_code >= 400:
            raise RuntimeError(f"{label}: {r.status_code} {r.text}")
        data = r.json().get("data", r.json())
        created_users.append(data["id"])
        settled(data["id"])
        return data

    ceo = make_user("Ceo", "CEO")
    avp1 = make_user("Avpone", "AVP", ceo["id"])
    avp2 = make_user("Avptwo", "AVP", ceo["id"])
    avp3 = make_user("Avpthree", "AVP", ceo["id"])
    zh_a = make_user("Zonala", "Zonal Head", avp1["id"], also=[avp2["id"]])
    zh_b = make_user("Zonalb", "Zonal Head", avp1["id"])
    am_a = make_user("Areaa", "Area Manager", zh_a["id"])
    am_b = make_user("Areab", "Area Manager", zh_b["id"], also=[avp2["id"]])

    check("the whole team was created", len(created_users) == 8)
    check(
        "the answer to creating Zonal Head A names both managers",
        zh_a["reports_to_name"] == f"Avpone {TAG}" and zh_a["also_reports_to_names"] == [f"Avptwo {TAG}"],
        str((zh_a.get("reports_to_name"), zh_a.get("also_reports_to_names"))),
    )
    check("a person with one manager has no second name", am_a["also_reports_to_names"] == [])

    emails = {
        "CEO": ceo, "AVP 1": avp1, "AVP 2": avp2, "AVP 3": avp3,
        "ZH A": zh_a, "ZH B": zh_b, "AM A": am_a, "AM B": am_b,
    }
    tokens = {who: login(u["email"], PASSWORD) for who, u in emails.items()}
    print("   everyone can sign in")

    # ---------------------------------------------------------------- leads
    print("\n2. A lead each from the three people under two managers or beneath them")

    def make_lead(who, label):
        r = api("post", "/leads/", tokens[who], json={
            "title": f"{label} {TAG}",
            "organization_name": f"{label} Org {TAG}",
            "contact_name": label,
            "email": f"{label.lower().replace(' ', '')}.{TAG}@mailinator.com",
            "mobile_number": "+91 9000000003",
        })
        if r.status_code >= 400:
            raise RuntimeError(f"{who} lead: {r.status_code} {r.text}")
        lead = r.json().get("data", r.json())
        created_leads.append(lead["id"])
        return lead["id"]

    lead_zh_a = make_lead("ZH A", "Lead Zonal A")
    lead_am_a = make_lead("AM A", "Lead Area A")
    lead_am_b = make_lead("AM B", "Lead Area B")

    def lead_ids(who):
        r = api("get", "/leads/", tokens[who])
        check(f"{who} can open the leads list", r.status_code == 200, f"got {r.status_code}")
        return {row["id"] for row in rows(r)}

    seen = {who: lead_ids(who) for who in tokens}

    print("   Zonal Head A - main manager AVP 1, also AVP 2 (the same role)")
    check("AVP 1 (main) sees it", lead_zh_a in seen["AVP 1"])
    check("AVP 2 (also) sees it", lead_zh_a in seen["AVP 2"])
    check("the CEO above both sees it", lead_zh_a in seen["CEO"])
    check("AVP 3, in neither line, does not", lead_zh_a not in seen["AVP 3"])
    check("Zonal Head B, a peer, does not", lead_zh_a not in seen["ZH B"])

    print("   Area Manager A - under Zonal Head A, so AVP 2 reaches them through that line")
    check("Zonal Head A sees it", lead_am_a in seen["ZH A"])
    check("AVP 1 sees it", lead_am_a in seen["AVP 1"])
    check("AVP 2, who is only Zonal Head A's second manager, sees it", lead_am_a in seen["AVP 2"])
    check("AVP 3 does not", lead_am_a not in seen["AVP 3"])
    check("Zonal Head B does not", lead_am_a not in seen["ZH B"])

    print("   Area Manager B - main manager a Zonal Head, also an AVP (different roles)")
    check("the Zonal Head (main) sees it", lead_am_b in seen["ZH B"])
    check("the AVP (also), a different role, sees it", lead_am_b in seen["AVP 2"])
    check("AVP 1, above the Zonal Head, sees it", lead_am_b in seen["AVP 1"])
    check("the CEO sees it", lead_am_b in seen["CEO"])
    check("AVP 3 does not", lead_am_b not in seen["AVP 3"])
    check("Zonal Head A does not", lead_am_b not in seen["ZH A"])

    # Opening one by its id follows the same line as the list.
    r = api("get", f"/leads/{lead_am_b}", tokens["AVP 2"])
    check("the second manager can open the lead by its id", r.status_code == 200, f"got {r.status_code}")
    r = api("get", f"/leads/{lead_am_b}", tokens["AVP 3"])
    check("a bystander is refused the same lead", r.status_code == 403, f"got {r.status_code}")

    # -------------------------------------------------------- opportunities
    print("\n3. The same line once a lead becomes an opportunity")

    def make_opportunity(who, lead_id, label):
        for status in ("CONTACTED", "QUALIFIED"):
            step = api("put", f"/leads/{lead_id}/progress", tokens[who], json={"stage": "lead", "status": status})
            if step.status_code >= 400:
                raise RuntimeError(f"{who} lead to {status}: {step.status_code} {step.text[:200]}")
        r = api("post", "/opportunities/", tokens[who], json={
            "lead_id": lead_id,
            "title": f"{label} {TAG}",
            "expected_value": 50000,
        })
        if r.status_code >= 400:
            raise RuntimeError(f"{who} opportunity: {r.status_code} {r.text[:200]}")
        opp = r.json().get("data", r.json())["id"]
        created_opportunities.append(opp)
        return opp

    opp_am_b = make_opportunity("AM B", lead_am_b, "Opportunity Area B")
    opp_zh_a = make_opportunity("ZH A", lead_zh_a, "Opportunity Zonal A")

    def opp_ids(who):
        r = api("get", "/opportunities/", tokens[who])
        check(f"{who} can open the opportunities list", r.status_code == 200, f"got {r.status_code}")
        return {row["id"] for row in rows(r)}

    opps = {who: opp_ids(who) for who in ("ZH A", "ZH B", "AVP 1", "AVP 2", "AVP 3", "CEO")}
    check("Area Manager B's opportunity: the Zonal Head sees it", opp_am_b in opps["ZH B"])
    check("... and so does the AVP who is the second manager", opp_am_b in opps["AVP 2"])
    check("... and AVP 1 and the CEO", opp_am_b in opps["AVP 1"] and opp_am_b in opps["CEO"])
    check("... and AVP 3 does not", opp_am_b not in opps["AVP 3"])
    check("Zonal Head A's opportunity: both AVPs see it",
          opp_zh_a in opps["AVP 1"] and opp_zh_a in opps["AVP 2"])
    check("... and AVP 3 and Zonal Head B do not",
          opp_zh_a not in opps["AVP 3"] and opp_zh_a not in opps["ZH B"])

    # The rest of the dashboard and the other sales screens ask for their
    # lists through the same visibility helper, so they open for a second
    # manager as they do for a main one.
    for path in ("/orders", "/quotations/", "/proforma-invoices/"):
        r = api("get", path, tokens["AVP 2"])
        check(f"AVP 2 can open {path}", r.status_code == 200, f"got {r.status_code}")

    from app.database.postgres import SessionLocal
    from app.services.lead_service import get_visible_creator_user_ids

    session = SessionLocal()
    try:
        def scope(who):
            return set(get_visible_creator_user_ids({"user_id": emails[who]["id"], "is_super_admin": False}, session))

        everything = {
            "Zonal Head A": zh_a["id"], "Area Manager A": am_a["id"], "Area Manager B": am_b["id"],
        }
        check(
            "the helper every sales list asks puts all three in AVP 2's scope",
            set(everything.values()) <= scope("AVP 2"),
        )
        check(
            "and in AVP 1's scope",
            set(everything.values()) <= scope("AVP 1"),
        )
        check(
            "and none of the three in AVP 3's scope",
            not (set(everything.values()) & scope("AVP 3")),
        )
    finally:
        session.close()

    # ---------------------------------------------------------- Users list
    print("\n4. The Users list names both managers")

    listed = {
        row["id"]: row
        for row in rows(api("get", "/users/", admin, params={"search": TAG, "size": 50}))
    }
    row = listed.get(zh_a["id"], {})
    check("Zonal Head A's row has the main manager", row.get("reports_to_name") == f"Avpone {TAG}", str(row.get("reports_to_name")))
    check(
        "and the second manager's name",
        row.get("also_reports_to_names") == [f"Avptwo {TAG}"],
        str(row.get("also_reports_to_names")),
    )
    check("and the second manager's id", row.get("also_reports_to_ids") == [avp2["id"]], str(row.get("also_reports_to_ids")))
    row = listed.get(am_b["id"], {})
    check(
        "Area Manager B's row: a Zonal Head and an AVP",
        row.get("reports_to_name") == f"Zonalb {TAG}" and row.get("also_reports_to_names") == [f"Avptwo {TAG}"],
        str((row.get("reports_to_name"), row.get("also_reports_to_names"))),
    )
    check("a person with one manager has no second name in the list", listed.get(am_a["id"], {}).get("also_reports_to_names") == [])

    # --------------------------------------------------------- the rules
    print("\n5. A second manager is held to the Reports To rules")

    def update(user, **changes):
        body = {
            "first_name": user["first_name"], "last_name": user["last_name"],
            "phone_number": user["phone_number"], "employee_id": user["employee_id"],
            "role_ids": user["role_ids"], "company_ids": user["company_ids"],
            "reports_to_id": user["reports_to_id"],
        }
        body.update(changes)
        return api("put", f"/users/{user['id']}", admin, json=body)

    r = update(zh_a, also_reports_to_ids=[am_a["id"]])
    check("a second manager from a role below is refused", r.status_code == 400, f"got {r.status_code} {r.text[:120]}")
    r = update(zh_a, also_reports_to_ids=[str(uuid.uuid4())])
    check("a second manager who does not exist is refused", r.status_code == 404, f"got {r.status_code}")
    r = update(zh_a, also_reports_to_ids=[zh_a["id"]])
    check("a person cannot be their own second manager", r.status_code == 400, f"got {r.status_code}")
    r = update(zh_a, also_reports_to_ids=[avp1["id"], avp2["id"]])
    body = r.json().get("data", {}) if r.status_code < 400 else {}
    check(
        "naming the main manager again is ignored, the other stays",
        r.status_code == 200 and body.get("also_reports_to_ids") == [avp2["id"]],
        f"got {r.status_code} {body.get('also_reports_to_ids')}",
    )

    # --------------------------------------------------------- taking off
    print("\n6. Taking the second manager off takes the view away")

    r = update(am_b, also_reports_to_ids=[])
    body = r.json().get("data", {}) if r.status_code < 400 else {}
    check(
        "Area Manager B saved with no second manager",
        r.status_code == 200 and body.get("also_reports_to_ids") == [] and body.get("also_reports_to_names") == [],
        f"got {r.status_code} {body}",
    )
    check("AVP 2 no longer sees Area Manager B's lead", lead_am_b not in lead_ids("AVP 2"))
    check("AVP 2 no longer sees their opportunity", opp_am_b not in opp_ids("AVP 2"))
    check("the main line still does", lead_am_b in lead_ids("ZH B") and lead_am_b in lead_ids("AVP 1"))
    check("AVP 2 still sees Zonal Head A's lead, who still has them as second manager", lead_zh_a in lead_ids("AVP 2"))

    # ------------------------------------------------------ not signed in
    print("\n7. Nobody gets in without signing in")
    r = requests.get(f"{BASE}/users/")
    check("the Users list refuses a request with no token", r.status_code in (401, 403), f"got {r.status_code}")

finally:
    print("\n8. Clearing the test data")
    try:
        from sqlalchemy import text

        from app.database.postgres import SessionLocal

        session = SessionLocal()

        def run(sql, **params):
            try:
                session.execute(text(sql), params)
            except Exception as exc:
                session.rollback()
                print("   could not clear:", str(exc).split("\n")[0][:90])

        if created_opportunities:
            run("delete from sales_opportunity_activity where opportunity_id = any(:ids)", ids=created_opportunities)
            run("delete from sales_opportunity where id = any(:ids)", ids=created_opportunities)
        if created_leads:
            run("delete from sales_lead_activity where lead_id = any(:ids)", ids=created_leads)
            run("delete from sales_lead where id = any(:ids)", ids=created_leads)
        if created_users:
            run("delete from user_co_managers where user_id = any(cast(:ids as uuid[])) or manager_id = any(cast(:ids as uuid[]))", ids=created_users)
            run("delete from notifications where user_id = any(cast(:ids as uuid[]))", ids=created_users)
            run("delete from user_roles where user_id = any(cast(:ids as uuid[]))", ids=created_users)
            run("delete from user_companies where user_id = any(cast(:ids as uuid[]))", ids=created_users)
            run("update users set reports_to_id = null where reports_to_id = any(cast(:ids as uuid[]))", ids=created_users)
            run("delete from users where id = any(cast(:ids as uuid[]))", ids=created_users)
        if created_companies:
            run("delete from user_companies where company_id = any(cast(:ids as uuid[]))", ids=created_companies)
            run("delete from companies where id = any(cast(:ids as uuid[]))", ids=created_companies)
        session.commit()

        left = {
            "users": session.execute(
                text("select count(*) from users where id = any(cast(:ids as uuid[]))"),
                {"ids": created_users or ["00000000-0000-0000-0000-000000000000"]},
            ).scalar(),
            "leads": session.execute(
                text("select count(*) from sales_lead where id = any(:ids)"),
                {"ids": created_leads or [-1]},
            ).scalar(),
        }
        session.close()

        print("   removed", len(created_leads), "leads,", len(created_opportunities), "opportunities,",
              len(created_users), "users,", len(created_companies), "company")
        print("   left behind:", left)
    except Exception as exc:
        print("   cleanup problem:", exc)

print(f"\n{len(passed)} passed, {len(failed)} failed")
for name in failed:
    print("  failed:", name)
sys.exit(1 if failed else 0)
