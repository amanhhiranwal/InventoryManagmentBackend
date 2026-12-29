"""The Add Product pickers: every product on the shelf, for every salesperson.

Inventory is filed under a company, and most profiles carry none - so a
zonal head reading /inventory/items saw nothing, and their pickers were
empty. /inventory/catalogue is what the pickers read instead:

  * a salesperson with no company on their profile gets the same products
    as a super admin, one row per model, with rates and no stock;
  * no serial numbers come with it;
  * stock comes only to the CEO, the Founder and a super admin, and only
    when they ask for the sales order page (purpose=order) - never to an
    Area Manager, a Zonal Head, an AVP or the desks, whatever they ask for;
  * an issued unit is not counted;
  * the Inventory page's own list is not where the pickers read from: it takes
    the Inventory tick from Roles & Access, which a salesperson does not need
    to pick a product (how it is narrowed to a person's companies is checked in
    test_hierarchy_and_company_scope.py and test_full_sales_flow.py);
  * signed out, nothing.

Run seed_sales_team.py first.

    docker exec -w /app backend_app python test_picker_catalogue.py
"""

import sys

from seed_sales_team import ADMIN_EMAIL, ADMIN_PASSWORD, TEAM_PASSWORD, api, login, rows

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(
        ("  PASS  " if condition else "  FAIL  ")
        + name
        + (f"   [{detail}]" if detail and not condition else "")
    )


try:
    admin = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    zonal = login("zh.north@mailinator.com", TEAM_PASSWORD)
    sales_order_page = {"params": {"purpose": "order"}}

    from sqlalchemy import text

    from app.database.postgres import SessionLocal
    from app.services.company_scope_service import CompanyScopeService

    session = SessionLocal()
    zonal_id = session.execute(
        text("select id from users where email = :e"), {"e": "zh.north@mailinator.com"}
    ).scalar()
    companies = CompanyScopeService.assigned_company_ids(str(zonal_id), session)
    session.close()

    print("\nThe pickers' catalogue")

    check("the zonal head has no company on their profile", companies == [], str(companies))

    theirs = api("get", "/inventory/catalogue", zonal)
    everyone = api("get", "/inventory/catalogue", admin)

    check("the zonal head can read it", theirs.status_code == 200, f"{theirs.status_code} {theirs.text[:120]}")

    products = theirs.json().get("data") or []
    every = everyone.json().get("data") or []

    check("and gets products", len(products) > 0, str(len(products)))
    check(
        "the same products a super admin gets",
        [p["model_number"] for p in products] == [p["model_number"] for p in every],
        f"{len(products)} vs {len(every)}",
    )
    check(
        "one row per model",
        len({str(p["model_number"]).lower() for p in products}) == len(products),
    )
    check(
        "each with its rates, and no stock and no serial numbers",
        all(
            {"name", "model_number", "rate", "dtp_rate", "hsn_code"} <= set(p)
            and "instock" not in p
            and "serial_numbers" not in p and "serial_number" not in p
            for p in products
        ),
        str(products[:1]),
    )

    from app.database.mongodb import sync_mongo_db

    items = sync_mongo_db["inventory_items"]
    on_shelf = sum(
        float((d.get("attributes") or {}).get("instock") or 0)
        for d in items.find({"issued": {"$ne": True}})
    )
    counted = api("get", "/inventory/catalogue", admin, **sales_order_page).json().get("data") or []
    check(
        "issued units are not counted",
        abs(sum(float(p["instock"]) for p in counted) - on_shelf) < 0.001,
        f"{sum(float(p['instock']) for p in counted)} vs {on_shelf}",
    )

    # A product loaded with its Model Number left blank is still offered,
    # under its name.
    blank_name = "Picker Test Product No Model"
    added = items.insert_one({
        "name": blank_name, "serial_number": "PICKER-TEST-NO-MODEL", "product_type_code": "IFP",
        "category": "Test", "company_id": None,
        "attributes": {"model_number": "", "rate": 1000, "instock": 2},
    }).inserted_id
    try:
        offered = api("get", "/inventory/catalogue", zonal).json().get("data") or []
        check(
            "a product with a blank model number is offered under its name",
            any(p["name"] == blank_name for p in offered),
        )
        shown = api("get", "/inventory/catalogue", admin, **sales_order_page).json().get("data") or []
        check(
            "and a super admin on the sales order page is told what is on the shelf for it",
            any(p["name"] == blank_name and float(p["instock"]) == 2 for p in shown),
        )
    finally:
        items.delete_one({"_id": added})

    listing = api("get", "/inventory/items", zonal)
    check(
        "the Inventory page's own list is refused without the Inventory tick, while the pickers still work",
        listing.status_code == 403 and theirs.status_code == 200 and len(products) > 0,
        f"{listing.status_code} {listing.text[:100]}",
    )

    # A role that can only read leads is not let in by the inventory.read
    # aliases: the catalogue is for whoever adds products.
    from app.middleware.permission_middleware import ALIAS_MAP

    check(
        "reading leads alone is not enough to see the catalogue",
        not ({"lead.read", "lead.create", "sales.menu"} & ALIAS_MAP["product_picker.read"]),
    )

    inventory_desk = login("inventory@mailinator.com", TEAM_PASSWORD)
    check(
        "the inventory desk can read it",
        api("get", "/inventory/catalogue", inventory_desk).status_code == 200,
    )

    signed_out = api("get", "/inventory/catalogue", None)
    check("signed out, nothing", signed_out.status_code in (401, 403), str(signed_out.status_code))

    print("\nStock: the CEO, the Founder and a super admin, on the sales order page only")

    logins = {
        "ceo": login("ceo@mailinator.com", TEAM_PASSWORD),
        "founder": login("founder@mailinator.com", TEAM_PASSWORD),
        "admin": admin,
    }
    never = {
        "area manager": login("am.north.1@mailinator.com", TEAM_PASSWORD),
        "zonal head": zonal,
        "avp": login("avp@mailinator.com", TEAM_PASSWORD),
        "inventory desk": inventory_desk,
    }
    every_model = [p["model_number"] for p in every]

    def leaks(response) -> bool:
        return "instock" in response.text or "stock_visible\": true" in response.text.replace(" ", "")

    for who, token in {**logins, **never}.items():
        plain = api("get", "/inventory/catalogue", token)
        check(f"{who}: the opportunity and proposal pickers get no stock",
              plain.status_code == 200 and not leaks(plain) and plain.json().get("stock_visible") is False,
              plain.text[:160])
        check(f"{who}: and every product, so any can be picked",
              [p["model_number"] for p in plain.json().get("data") or []] == every_model)

    for who, token in never.items():
        asked = api("get", "/inventory/catalogue", token, **sales_order_page)
        check(f"{who}: asking for the sales order page directly still gets no stock",
              asked.status_code == 200 and not leaks(asked) and asked.json().get("stock_visible") is False,
              asked.text[:160])
        check(f"{who}: ... and every product",
              [p["model_number"] for p in asked.json().get("data") or []] == every_model)

    for who, token in logins.items():
        asked = api("get", "/inventory/catalogue", token, **sales_order_page)
        data = asked.json().get("data") or []
        check(f"{who}: the sales order page gets stock",
              asked.status_code == 200 and asked.json().get("stock_visible") is True
              and data and all("instock" in p for p in data), asked.text[:160])
        check(f"{who}: and it is the shelf's stock",
              abs(sum(float(p["instock"]) for p in data) - on_shelf) < 0.001)

    for who, token in {**logins, **never}.items():
        odd = api("get", "/inventory/catalogue", token, params={"purpose": "everything"})
        check(f"{who}: a purpose it does not know is refused, not guessed at",
              odd.status_code == 422 and "instock" not in odd.text, f"{odd.status_code} {odd.text[:100]}")

except Exception as exc:  # noqa: BLE001 - the report below still has to print
    failed.append(f"the run stopped - {exc}")
    print(f"\n  STOPPED  {exc}")

finally:
    print(f"\n{len(passed)} passed, {len(failed)} failed")

    for name in failed:
        print(f"  FAILED  {name}")

    sys.exit(1 if failed else 0)
