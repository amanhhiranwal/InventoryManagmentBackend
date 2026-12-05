"""The company switcher at the top right (X-Company-Id).

It lists the person's companies and narrows leads, opportunities, proposals
and sales orders to the company picked (records from before records had a
company show under every one). Every other screen - stock, production,
accounts, logistics - is unchanged. A company that is not the person's is
refused. A new lead is filed under the company chosen on the form, and its
opportunity follows it. A person with two companies can switch between
them, and a person with two roles gets the permissions of both.

    docker exec -w /app backend_app python test_company_switch.py
"""

import sys
import uuid

import requests

from seed_sales_team import ADMIN_EMAIL, ADMIN_PASSWORD, BASE, TEAM_PASSWORD, email_for, login

passed, failed = [], []
made_leads, made_opportunities = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def headers(token, company=None):
    h = {"Authorization": f"Bearer {token}"}
    if company:
        h["X-Company-Id"] = company
    return h


def get(token, path, company=None, **params):
    return requests.get(f"{BASE}{path}", headers=headers(token, company), params=params, timeout=60)


def post(token, path, body, company=None):
    return requests.post(f"{BASE}{path}", headers=headers(token, company), json=body, timeout=60)


def new_lead(token, name, company_id=None, picked=None):
    body = {"title": name, "organization_name": name, "contact_name": "Switch Test", "status": "NEW"}
    if company_id:
        body["company_id"] = company_id
    r = post(token, "/leads/", body, company=picked)
    if r.status_code == 200:
        made_leads.append(r.json()["data"]["id"])
    return r


def names_in(token, path, tag, company=None):
    rows = get(token, path, company, search=tag, page=1, size=50).json()
    rows = rows.get("data", rows) if isinstance(rows, dict) else rows
    return {row.get("organization_name") or row.get("title") for row in rows}


admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
am = login(email_for("am_north_1"), TEAM_PASSWORD)
tag = f"SwitchTest{uuid.uuid4().hex[:6]}"
am_email = email_for("am_north_1")
am_user = next(u for u in get(admin, "/users/", search=am_email, page=1, size=5).json()["data"] if u["email"] == am_email)
am_saved = {"role_ids": am_user["role_ids"], "company_ids": am_user["company_ids"]}

try:
    print("\nWhat the switcher offers")
    everything = get(admin, "/profile/companies").json()["data"]
    names = {c["name"]: c["id"] for c in everything}
    noida = next(cid for name, cid in names.items() if "Noida" in name)
    north = next(cid for name, cid in names.items() if "North" in name)
    check("a super admin may pick any company", len(everything) >= 3, str(list(names)))
    mine = get(am, "/profile/companies").json()["data"]
    check("an area manager is offered only their own", [c["id"] for c in mine] == [north], str(mine))
    check("the list is not narrowed by the current pick",
          len(get(admin, "/profile/companies", company=north).json()["data"]) == len(everything))

    print("\nA new lead is filed under a company")
    r = new_lead(admin, f"{tag} Noida", company_id=noida)
    check("chosen on the form: that company", r.status_code == 200 and r.json()["data"]["company_id"] == noida,
          f"{r.status_code} {r.text[:160]}")
    noida_lead = r.json()["data"]["id"] if r.status_code == 200 else None
    r = new_lead(am, f"{tag} North")
    check("nothing chosen, one company: their only one", r.status_code == 200 and r.json()["data"]["company_id"] == north,
          f"{r.status_code} {r.text[:160]}")
    r = new_lead(am, f"{tag} Refused", company_id=noida)
    check("a company that is not theirs is refused", r.status_code == 403, f"{r.status_code} {r.text[:160]}")
    r = new_lead(admin, f"{tag} Picked", picked=north)
    check("nothing chosen, one picked at the top: the picked one",
          r.status_code == 200 and r.json()["data"]["company_id"] == north, f"{r.status_code} {r.text[:160]}")
    r = new_lead(admin, f"{tag} Shared")
    check("nothing chosen by a super admin outside the form: no company, as before",
          r.status_code == 200 and r.json()["data"]["company_id"] is None, f"{r.status_code} {r.text[:160]}")

    print("\nThe leads list follows the pick")
    every = names_in(admin, "/leads/", tag)
    at_noida = names_in(admin, "/leads/", tag, noida)
    at_north = names_in(admin, "/leads/", tag, north)
    check("nothing picked: every lead, as before",
          {f"{tag} Noida", f"{tag} North", f"{tag} Picked", f"{tag} Shared"} <= every, str(every))
    check("Noida picked: Noida's and the company-less, not North's",
          f"{tag} Noida" in at_noida and f"{tag} Shared" in at_noida and f"{tag} North" not in at_noida, str(at_noida))
    check("North picked: North's and the company-less, not Noida's",
          f"{tag} North" in at_north and f"{tag} Shared" in at_north and f"{tag} Noida" not in at_north, str(at_north))

    print("\nAn opportunity follows its lead's company")
    r = post(admin, f"/leads/{noida_lead}/convert", {})
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    opportunity = (body.get("data") or body) if r.status_code == 200 else {}
    if opportunity.get("id"):
        made_opportunities.append(opportunity["id"])
    check("converted", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    at_noida = names_in(admin, "/opportunities/", tag, noida)
    at_north = names_in(admin, "/opportunities/", tag, north)
    check("it shows under Noida and not under North",
          any(tag in (n or "") for n in at_noida) and not any(tag in (n or "") for n in at_north),
          f"{at_noida} / {at_north}")

    print("\nOther screens do not follow the pick")
    stock_all = get(admin, "/stock/balances", size=200).json()
    stock_north = get(admin, "/stock/balances", company=north, size=200).json()
    check("stock is the same with or without a pick", stock_all.get("total") == stock_north.get("total"),
          f"{stock_all.get('total')} / {stock_north.get('total')}")

    print("\nProduct categories follow the lead's company")
    everyone = get(admin, "/leads/product-categories").json()["data"]
    at_noida = get(admin, "/leads/product-categories", company_id=noida).json()["data"]
    at_north = get(admin, "/leads/product-categories", company_id=north).json()["data"]
    check("a super admin with no company chosen sees more than one company's",
          len(everyone) > len(at_north) and set(at_north) <= set(everyone), f"{len(everyone)} vs North {len(at_north)}")
    check("each company shows its own categories", at_noida != at_north and set(at_noida) <= set(everyone),
          f"Noida {at_noida} / North {at_north}")
    r = get(am, "/leads/product-categories", company_id=north)
    check("an area manager gets their company's", r.status_code == 200 and r.json()["data"] == at_north,
          f"{r.status_code} {r.text[:120]}")
    r = get(am, "/leads/product-categories")
    check("and the same with no company chosen (their only one)", r.status_code == 200 and r.json()["data"] == at_north,
          f"{r.text[:120]}")

    print("\nA product type given to a company in Masters shows for its leads")
    types = get(admin, "/product-types/").json()["data"]
    spare = next(t for t in types if t["name"] not in at_north)
    body = {k: spare[k] for k in ("name", "code", "category")}
    body["description"] = spare.get("description")
    before = spare.get("company_ids") or []
    try:
        r = requests.put(f"{BASE}/product-types/{spare['id']}", headers=headers(admin), timeout=60,
                         json={**body, "company_ids": [*before, north]})
        check("the super admin gives it to North Agro", r.status_code == 200 and north in r.json()["data"]["company_ids"],
              f"{r.status_code} {r.text[:160]}")
        listed = next(t for t in get(admin, "/product-types/").json()["data"] if t["id"] == spare["id"])
        check("the list shows the company", "Synergy North Agro" in (listed.get("company_names") or []),
              str(listed.get("company_names")))
        r = get(am, "/leads/product-categories", company_id=north)
        check("North Agro's leads now list it", spare["name"] in r.json()["data"], str(r.json()["data"]))
        check("Noida's do not, unless its products are that type",
              (spare["name"] in get(admin, "/leads/product-categories", company_id=noida).json()["data"]) == (spare["name"] in at_noida))
        r = requests.put(f"{BASE}/product-types/{spare['id']}", headers=headers(am), timeout=60,
                         json={**body, "company_ids": [north]})
        check("an area manager cannot change it", r.status_code == 403, str(r.status_code))
        r = requests.put(f"{BASE}/product-types/{spare['id']}", headers=headers(admin), timeout=60,
                         json={**body, "company_ids": ["not-a-company"]})
        check("a garbled company is refused", r.status_code == 400, str(r.status_code))
        r = requests.put(f"{BASE}/product-types/{spare['id']}", headers=headers(admin), timeout=60, json=body)
        check("an edit without companies keeps them", north in r.json()["data"]["company_ids"], r.text[:160])
    finally:
        requests.put(f"{BASE}/product-types/{spare['id']}", headers=headers(admin), timeout=60,
                     json={**body, "company_ids": before})
    r = get(am, "/leads/product-categories", company_id=north)
    check("taken away again, it is gone", spare["name"] not in r.json()["data"], str(r.json()["data"]))

    r = get(am, "/leads/product-categories", company_id=noida)
    check("another company chosen is refused", r.status_code == 403, f"{r.status_code} {r.text[:120]}")

    print("\nA pick that is not yours")
    r = get(am, "/leads/", company=noida)
    check("an area manager picking another company is refused", r.status_code == 403 and "not on your profile" in r.text,
          f"{r.status_code} {r.text[:120]}")
    r = get(am, "/leads/", company="not-a-company")
    check("a garbled company is refused, not ignored", r.status_code in (400, 403), str(r.status_code))
    r = get(am, "/leads/")
    check("with nothing picked it works as before", r.status_code == 200)

    print("\nA person with two companies and two roles")
    roles = {x["role_name"]: x["id"] for x in get(admin, "/rbac/roles").json()}
    extra_role = roles["Accounts"]
    r = requests.put(f"{BASE}/users/{am_user['id']}/role", headers=headers(admin), timeout=60,
                     json={"role_ids": am_saved["role_ids"] + [extra_role], "company_ids": [north, noida]})
    check("saved with two roles and two companies", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    am2 = login(am_email, TEAM_PASSWORD)
    offered = {c["id"] for c in get(am2, "/profile/companies").json()["data"]}
    check("the switcher offers both companies", offered == {north, noida}, str(offered))
    check("they may pick either", get(am2, "/leads/", company=noida).status_code == 200
          and get(am2, "/leads/", company=north).status_code == 200)
    me = get(am2, "/auth/me").json()["data"]
    granted = {p["name"] for p in me["permissions"]}
    accounts_only = {p["permission_name"] for p in get(admin, f"/rbac/roles/{extra_role}/permissions").json()}
    check("they get the second role's permissions too", accounts_only and accounts_only <= granted,
          str(sorted(accounts_only - granted))[:200])
    check("and keep the first role's", "lead.read" in granted, str(sorted(granted))[:200])
    r = new_lead(am2, f"{tag} Second", company_id=noida)
    check("a lead for the second company is filed under it",
          r.status_code == 200 and r.json()["data"]["company_id"] == noida, f"{r.status_code} {r.text[:160]}")
finally:
    requests.put(f"{BASE}/users/{am_user['id']}/role", headers=headers(admin), timeout=60, json=am_saved)
    for oid in made_opportunities:
        requests.delete(f"{BASE}/opportunities/{oid}", headers=headers(admin), timeout=60)
    for lid in made_leads:
        requests.delete(f"{BASE}/leads/{lid}", headers=headers(admin), timeout=60)

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
