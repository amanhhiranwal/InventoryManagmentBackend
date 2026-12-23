"""The "no serial number" and "no ECP rate" ticks on Category Groups and Product Types.

A product type can be ticked, and so can its category group; the Inventory
form acts on the effective answer (the type's own tick, or its group's).
This checks, over the API:

  * a new group or type is ticked for nothing, as before
  * a type under a ticked group reads as optional without being ticked itself
  * a type's own tick works, and a group's untick takes only the group's share away
  * an edit that leaves the ticks out keeps them
  * only a super admin may change them
  * the inventory API takes a product of a ticked type with no serial number
    and no ECP rate, keeps its stock when it is edited without serials, and
    a type with no ticks behaves exactly as before
  * the Excel upload takes a blank ECP rate on a ticked type (as 0), still
    refuses one on a type with no tick, still checks anything typed, and its
    template says which types are ticked
  * two category groups cannot share a name, whatever the case or spacing,
    because a type finds its group (and so its ticks) by name

Everything it creates is removed again in the finally block.

Run inside the backend container:  python test_stock_requirement_ticks.py
"""

import sys
import uuid

import requests

sys.path.insert(0, "/app")

BASE = "http://localhost:8000/api/v1"
ADMIN = ("superadmin@mailinator.com", "password123")
PASSWORD = "Password@123"
TAG = uuid.uuid4().hex[:6].upper()

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   {detail}" if detail and not condition else ""))


def login(email, password):
    r = requests.post(f"{BASE}/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    body = r.json()
    return body.get("data", body)["access_token"]


def api(method, path, token, **kw):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return requests.request(method, f"{BASE}{path}", headers=headers, **kw)


def data(response):
    body = response.json()
    return body.get("data", body) if isinstance(body, dict) else body


made = {"groups": [], "types": [], "items": [], "users": []}

try:
    admin = login(*ADMIN)

    def group(label, **ticks):
        r = api("post", "/category-groups/", admin, json={"name": f"Ticks {label} {TAG}", "code": f"TK{label}{TAG}", **ticks})
        assert r.status_code < 400, (r.status_code, r.text)
        g = data(r)
        made["groups"].append(g["id"])
        return g

    def ptype(label, group_name, **ticks):
        r = api("post", "/product-types/", admin, json={
            "name": f"Ticks Type {label} {TAG}", "code": f"TKT{label}{TAG}", "category": group_name, **ticks,
        })
        assert r.status_code < 400, (r.status_code, r.text)
        t = data(r)
        made["types"].append(t["id"])
        return t

    def type_row(type_id):
        rows = data(api("get", "/product-types/", admin))
        return next(t for t in rows if t["id"] == type_id)

    # ------------------------------------------------------------ defaults
    print("1. Nothing is ticked unless somebody ticks it")
    plain_group = group("A")
    check("a new group is ticked for neither", plain_group["serial_not_required"] is False and plain_group["ecp_not_required"] is False, str(plain_group))
    plain_type = ptype("A", plain_group["name"])
    check(
        "a new type under it is ticked for neither, own or effective",
        [plain_type[k] for k in ("serial_not_required", "ecp_not_required", "serial_optional", "ecp_optional")] == [False] * 4,
        str(plain_type),
    )
    every = data(api("get", "/product-types/", admin))
    check("every type in the list carries the four keys", all({"serial_not_required", "ecp_not_required", "serial_optional", "ecp_optional"} <= set(t) for t in every))
    groups = data(api("get", "/category-groups/", admin))
    check("and every group carries its two", all({"serial_not_required", "ecp_not_required"} <= set(g) for g in groups))

    # ----------------------------------------------------------- the group
    print("\n2. A ticked group makes its types optional")
    led = group("B", serial_not_required=True)
    under_led = ptype("B", led["name"])
    check("the group is ticked for serial only", led["serial_not_required"] is True and led["ecp_not_required"] is False)
    check(
        "its type has no tick of its own but reads as serial-optional",
        under_led["serial_not_required"] is False and under_led["serial_optional"] is True and under_led["ecp_optional"] is False,
        str(under_led),
    )

    # -------------------------------------------------------------- the type
    print("\n3. A type's own tick")
    own = ptype("C", plain_group["name"], ecp_not_required=True)
    check("the type is ticked for ECP only", own["ecp_not_required"] is True and own["serial_not_required"] is False)
    check("and reads as ECP-optional, serial still required", own["ecp_optional"] is True and own["serial_optional"] is False, str(own))
    check("its group is untouched by it", [g for g in data(api("get", "/category-groups/", admin)) if g["id"] == plain_group["id"]][0]["ecp_not_required"] is False)

    # ---------------------------------------------------------- editing it
    print("\n4. Editing")
    r = api("put", f"/category-groups/{plain_group['id']}", admin, json={"serial_not_required": True, "ecp_not_required": True})
    check("a super admin can tick both on a group", r.status_code == 200 and data(r)["serial_not_required"] and data(r)["ecp_not_required"], f"{r.status_code} {r.text[:120]}")
    row = type_row(plain_type["id"])
    check("its type now reads as optional for both, with no tick of its own", row["serial_optional"] and row["ecp_optional"] and not row["serial_not_required"] and not row["ecp_not_required"], str(row))

    r = api("put", f"/product-types/{own['id']}", admin, json={"name": own["name"], "code": own["code"], "category": own["category"]})
    check("saving a type without the ticks in the request keeps them", r.status_code == 200 and data(r)["ecp_not_required"] is True, f"{r.status_code} {r.text[:120]}")

    r = api("put", f"/product-types/{own['id']}", admin, json={"name": own["name"], "code": own["code"], "category": own["category"], "serial_not_required": True, "ecp_not_required": False})
    row = data(r)
    check("a type's own ticks can be changed", r.status_code == 200 and row["serial_not_required"] is True and row["ecp_not_required"] is False, f"{r.status_code} {r.text[:160]}")

    r = api("put", f"/category-groups/{plain_group['id']}", admin, json={"serial_not_required": False, "ecp_not_required": False})
    row = type_row(plain_type["id"])
    check("unticking the group makes its un-ticked type required again", r.status_code == 200 and not row["serial_optional"] and not row["ecp_optional"], str(row))
    row = type_row(own["id"])
    check("but not a type with its own tick", row["serial_optional"] is True, str(row))

    # --------------------------------------------------------- the rules
    print("\n5. Who may change them, and bad input")
    roles = {x["role_name"]: x for x in data(api("get", "/rbac/roles", admin))}
    email = f"ticks.{TAG.lower()}@mailinator.com"
    r = api("post", "/users/", admin, json={
        "first_name": "Ticks", "last_name": TAG, "email": email, "password": PASSWORD,
        "phone_number": "9000000001", "employee_id": f"EMP-TK-{TAG}",
        "role_ids": [roles["Area Manager"]["id"]], "company_ids": [],
    })
    assert r.status_code < 400, (r.status_code, r.text)
    made["users"].append(data(r)["id"])

    from app.database.postgres import SessionLocal
    from app.models.user import User

    session = SessionLocal()
    try:
        u = session.query(User).filter(User.id == made["users"][0]).first()
        u.must_change_password = False
        session.commit()
    finally:
        session.close()

    person = login(email, PASSWORD)
    r = api("put", f"/category-groups/{plain_group['id']}", person, json={"serial_not_required": True, "ecp_not_required": True})
    check("someone who is not a super admin cannot tick a group", r.status_code == 403, f"got {r.status_code}")
    r = api("put", f"/product-types/{own['id']}", person, json={"name": own["name"], "code": own["code"], "category": own["category"], "ecp_not_required": True})
    check("nor a type", r.status_code == 403, f"got {r.status_code}")
    check("and the group is still unticked", [g for g in data(api("get", "/category-groups/", admin)) if g["id"] == plain_group["id"]][0]["serial_not_required"] is False)
    r = api("put", f"/category-groups/{plain_group['id']}", None, json={"serial_not_required": True, "ecp_not_required": True})
    check("signed out is refused", r.status_code in (401, 403), f"got {r.status_code}")
    r = api("put", f"/category-groups/{uuid.uuid4()}", admin, json={"serial_not_required": True, "ecp_not_required": True})
    check("a group that does not exist is a 404", r.status_code == 404, f"got {r.status_code}")
    r = api("put", "/category-groups/not-a-uuid", admin, json={"serial_not_required": True, "ecp_not_required": True})
    check("a malformed id is a 400", r.status_code == 400, f"got {r.status_code}")
    r = api("put", f"/category-groups/{plain_group['id']}", admin, json={"serial_not_required": True})
    check("leaving one tick out of a group edit is refused, not guessed", r.status_code == 422, f"got {r.status_code}")

    # ------------------------------------------------------------ inventory
    print("\n6. Inventory takes a product with no serial and no ECP rate")

    def item(label, code, category, serial="", rate=None, instock=5):
        attrs = {"model_number": f"TK-{label}-{TAG}", "specification": "Ticks test", "unit": "Nos",
                 "instock": instock, "stock": instock, "case_size": 1}
        if rate is not None:
            attrs["rate"] = rate
        return api("post", "/inventory/items", admin, json={
            "name": f"Ticks Product {label} {TAG}", "serial_number": serial, "product_type_code": code,
            "category": category, "attributes": attrs,
        })

    # Make the second type's group ticked for both again, so its type is optional on both.
    api("put", f"/category-groups/{plain_group['id']}", admin, json={"serial_not_required": True, "ecp_not_required": True})
    r = item("N", plain_type["code"], plain_type["category"])
    check("a product with no serial number and no ECP rate is saved", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    created = data(r)
    made["items"].append(created["_id"])
    check("kept as one record with its stock and no serial", created["serial_number"] == "" and float(created["attributes"]["instock"]) == 5.0, str(created)[:200])
    check("with an ECP rate of nothing, as the form will send", float(created["attributes"].get("rate", 0) or 0) == 0.0)

    r = api("put", f"/inventory/items/{created['_id']}", admin, json={
        "name": created["name"], "serial_number": "", "product_type_code": plain_type["code"], "category": plain_type["category"],
        "attributes": {**created["attributes"], "instock": 8, "stock": 8},
    })
    check("it can be edited without a serial list, which keeps its stock", r.status_code == 200 and float(data(r)["attributes"]["instock"]) == 8.0, f"{r.status_code} {r.text[:200]}")

    r = api("put", f"/inventory/items/{created['_id']}", admin, json={
        "name": created["name"], "serial_number": "", "serial_numbers": [], "product_type_code": plain_type["code"], "category": plain_type["category"],
        "attributes": {**created["attributes"], "instock": 8, "stock": 8},
    })
    check("while sending an empty serial list with stock still behaves as it always did (refused)", r.status_code == 400, f"{r.status_code} {r.text[:200]}")

    r = item("S", under_led["code"], under_led["category"], serial=f"SN-{TAG}-1 / SN-{TAG}-2", rate=100, instock=2)
    check("a serialised product of a ticked type is still saved with its serials", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    if r.status_code == 200:
        made["items"].append(data(r)["_id"])

    # --------------------------------------------------------- Excel upload
    print("\n7. The Excel upload follows the same ticks")

    strict_group = group("D")
    strict_type = ptype("D", strict_group["name"])
    ticked_code, strict_code = plain_type["code"], strict_type["code"]

    def sheet(*rows, headers="Model Number,Product Name,Specification,Product Type Code,Unit,ECP Rate,In-Stock Qty,Case Size"):
        body = "\n".join([headers, *rows]).encode("utf-8")
        r = requests.post(
            f"{BASE}/inventory/items/bulk",
            headers={"Authorization": f"Bearer {admin}"},
            files={"file": ("ticks.csv", body, "text/csv")},
        )
        return r, (r.json().get("data") or {}) if r.headers.get("content-type", "").startswith("application/json") else {}

    r, out = sheet(f"TKX-1-{TAG},Ticks Import 1 {TAG},Spec,{ticked_code},Nos,,4,1")
    check("a blank ECP rate on a ticked type is accepted", r.status_code == 200 and not out.get("errors"), str(out.get("errors")))
    check("and previewed as an ECP rate of 0", out.get("items") and float(out["items"][0]["rate"]) == 0.0, str(out.get("items"))[:200])

    r, out = sheet(f"TKX-2-{TAG},Ticks Import 2 {TAG},Spec,{strict_code},Nos,,4,1")
    check("a blank ECP rate on a type with no tick is refused, as before", bool(out.get("errors")) and "ECP Rate is missing" in " ".join(out["errors"]), str(out.get("errors")))

    r, out = sheet(f"TKX-3-{TAG},Ticks Import 3 {TAG},Spec,{ticked_code},Nos,250,4,1")
    check("a rate typed on a ticked type is still used", not out.get("errors") and float(out["items"][0]["rate"]) == 250.0, str(out.get("errors") or out.get("items"))[:200])

    r, out = sheet(f"TKX-4-{TAG},Ticks Import 4 {TAG},Spec,{ticked_code},Nos,abc,4,1")
    # The sheet reader drops letters, so "abc" reads as nothing typed and is
    # reported the way it is on any type: ECP Rate is missing.
    check("a rate typed as letters is still refused on a ticked type", bool(out.get("errors")) and "ECP Rate" in " ".join(out["errors"]), str(out.get("errors")))
    r, strict = sheet(f"TKX-4b-{TAG},Ticks Import 4b {TAG},Spec,{strict_code},Nos,abc,4,1")
    check("with the same message a type with no tick gives", strict.get("errors") == out.get("errors"), f"{strict.get('errors')} vs {out.get('errors')}")

    r, out = sheet(f"TKX-5-{TAG},Ticks Import 5 {TAG},Spec,{ticked_code},Nos,-5,4,1")
    check("and so is a negative one", bool(out.get("errors")) and "less than" in " ".join(out["errors"]), str(out.get("errors")))

    r, out = sheet(
        f"TKX-6-{TAG},Ticks Import 6 {TAG},Spec,{ticked_code},Nos,,4,1",
        f"TKX-7-{TAG},Ticks Import 7 {TAG},Spec,{strict_code},Nos,,4,1",
    )
    check("one sheet with both loads nothing, naming only the row that needs a rate", len(out.get("errors", [])) == 1 and "Row 3" in out["errors"][0], str(out.get("errors")))

    from app.database.mongodb import sync_mongo_db as mongo

    check(
        "none of those previews wrote a product",
        mongo["inventory_items"].count_documents({"name": {"$regex": f"Ticks Import .* {TAG}"}}) == 0,
    )

    import io

    from openpyxl import load_workbook

    r = api("get", "/inventory/items/bulk/template", admin)
    check("the template downloads", r.status_code == 200, f"got {r.status_code}")
    reference = load_workbook(io.BytesIO(r.content))["Reference"]
    marked = {row[0].value: row[2].value for row in reference.iter_rows(min_row=2) if row[0].value}
    check("its Reference tab says Yes beside the ticked type", marked.get(ticked_code) == "Yes", str({k: v for k, v in marked.items() if TAG in str(k)}))
    check("and nothing beside a type with no tick", not marked.get(strict_code), str({k: v for k, v in marked.items() if TAG in str(k)}))
    check("the column is headed", reference.cell(row=1, column=3).value == "ECP Rate Not Needed")

    # ----------------------------------------------------- one name, one group
    print("\n8. Two groups cannot share a name (a type finds its group, and its ticks, by name)")

    def try_group(name, code):
        return api("post", "/category-groups/", admin, json={"name": name, "code": code, "serial_not_required": True})

    r = try_group(plain_group["name"], f"DUPA{TAG}")
    check("the same name under another code is refused", r.status_code == 400 and "already exists" in r.text, f"{r.status_code} {r.text[:160]}")
    r = try_group(plain_group["name"].upper(), f"DUPB{TAG}")
    check("so is the same name in capitals", r.status_code == 400, f"{r.status_code} {r.text[:160]}")
    r = try_group(f"   {plain_group['name']}   ", f"DUPC{TAG}")
    check("and with spaces round it", r.status_code == 400, f"{r.status_code} {r.text[:160]}")
    r = api("post", "/category-groups/", admin, json={"name": plain_group["name"], "code": plain_group["code"]})
    check("the same code is still refused as before", r.status_code == 400 and "code" in r.text.lower(), f"{r.status_code} {r.text[:160]}")

    groups_now = data(api("get", "/category-groups/", admin))
    same = [g for g in groups_now if g["name"].strip().lower() == plain_group["name"].lower()]
    check("only the original group carries the name", len(same) == 1 and same[0]["id"] == plain_group["id"], str(same))

    r = try_group(f"Ticks Distinct {TAG}", f"DUPD{TAG}")
    check("a different name is accepted", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    if r.status_code == 200:
        made["groups"].append(data(r)["id"])

finally:
    print("\n7. Clearing the test data")
    try:
        admin = login(*ADMIN)
        from app.database.mongodb import sync_mongo_db
        from app.database.postgres import SessionLocal
        from sqlalchemy import text

        sync_mongo_db["inventory_items"].delete_many({"name": {"$regex": f"Ticks Product .* {TAG}"}})

        for type_id in made["types"]:
            api("delete", f"/product-types/{type_id}", admin)
        for group_id in made["groups"]:
            api("delete", f"/category-groups/{group_id}", admin)

        if made["users"]:
            session = SessionLocal()
            try:
                ids = made["users"]
                for sql in (
                    "delete from notifications where user_id = any(cast(:ids as uuid[]))",
                    "delete from user_roles where user_id = any(cast(:ids as uuid[]))",
                    "delete from user_companies where user_id = any(cast(:ids as uuid[]))",
                    "delete from users where id = any(cast(:ids as uuid[]))",
                ):
                    session.execute(text(sql), {"ids": ids})
                session.commit()
            finally:
                session.close()

        left_types = [t for t in data(api("get", "/product-types/", admin)) if TAG in t["code"]]
        left_groups = [g for g in data(api("get", "/category-groups/", admin)) if TAG in g["code"]]
        left_items = sync_mongo_db["inventory_items"].count_documents({"name": {"$regex": TAG}})
        print("   left behind:", {"types": len(left_types), "groups": len(left_groups), "items": left_items})
    except Exception as exc:
        print("   cleanup problem:", exc)

print(f"\n{len(passed)} passed, {len(failed)} failed")
for name in failed:
    print("  failed:", name)
sys.exit(1 if failed else 0)
