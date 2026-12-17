"""The Create Vendor form's fields, and the vendor list built on them.

A vendor keeps, besides what it always did:
  * constitution, trade name, year of establishment, registration
    (Registered / Un-registered), country, the cancelled cheque's number,
    and what an "Others" type means;
  * a mobile number with its country code (an Indian one is checked as
    before, another is kept as "+code digits"), and a postcode that is a PIN
    only for India.

Creating a vendor (sent for verification) needs every field the design marks
required; a draft needs only the name. The list says who added each vendor,
sorts on its columns, and the KPI row counts the verified.

Add From Excel (POST /vendors/bulk) saves each good row of a sheet as a draft,
by the form's own rules, and answers with every row it skipped and why; a name
or GSTIN already on record, or repeated in the sheet, is skipped, so uploading
a file twice adds nothing the second time.

    docker exec -w /app -e SMTP_HOST= backend_app python test_vendor_design_fields.py
"""

import itertools
import sys
from datetime import date, timedelta

from sqlalchemy import text

from app.core.field_checks import gstin_check_digit
from app.database.postgres import SessionLocal
from seed_sales_team import TEAM_PASSWORD, api, email_for, login

ADMIN = ("superadmin@mailinator.com", "password123")
TAG = date.today().strftime("%m%d") + "VD"

passed, failed, made = [], [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + (f"   [{detail}]" if detail and not condition else ""))


admin = login(*ADMIN)
salesperson = login(email_for("am_north_1"), TEAM_PASSWORD)


#: A registered vendor's GSTIN has to be its own, so each body gets a new one.
serials = itertools.count(1)


def gstin():
    first = f"09ZZZCV{next(serials):04d}F1Z"  # state, a made-up PAN, entity, Z
    return first + gstin_check_digit(first)


def full(**changes):
    body = {
        "gstin": gstin(), "pan": "ABCDE1234F",
        "name": f"Design Vendor {TAG}", "vendor_type": "Manufacturer", "constitution": "Pvt Ltd",
        "trade_name": "Design Co", "established_on": "2014-04-01", "registration_type": "Registered",
        "contact_person": "Rahul Verma", "designation": "Sales Head", "mobile": "9876500011",
        "email": f"rahul.{TAG.lower()}@mailinator.com", "address": "Plot 14, Sector 63", "city": "Noida",
        "state": "Uttar Pradesh", "country": "India", "pin_code": "201301",
        "account_holder": "Design Co", "bank_name": "HDFC Bank", "branch": "FORT", "account_number": "123456789012",
        "account_type": "Current", "ifsc": "HDFC0000060", "bank_pin": "400001", "cheque_number": "004512",
        "website": "www.design.example", "status": "PENDING_VERIFICATION",
    }
    body.update(changes)
    return body


def create(who=admin, **changes):
    r = api("post", "/vendors", who, json=full(**changes))
    if r.status_code == 200:
        made.append(r.json()["data"]["id"])
    return r


try:
    print("\nA vendor with every field")
    r = create()
    saved = r.json().get("data", {}) if r.status_code == 200 else {}
    check("it is created", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    check("and sent for verification", saved.get("status") == "PENDING_VERIFICATION", str(saved.get("status")))
    for key, value in [("constitution", "Pvt Ltd"), ("trade_name", "Design Co"), ("established_on", "2014-04-01"),
                       ("registration_type", "Registered"), ("country", "India"), ("cheque_number", "004512"),
                       ("bank_pin", "400001"), ("mobile", "9876500011")]:
        check(f"{key} reads back as saved", saved.get(key) == value, f"{saved.get(key)!r}")
    check("who added it is named", saved.get("created_by_name") == "Super Admin", str(saved.get("created_by_name")))

    print("\nWhat a new vendor needs")
    r = api("post", "/vendors", admin, json={"name": f"Draft Only {TAG}"})
    check("a draft needs only the name", r.status_code == 200 and r.json()["data"]["status"] == "DRAFT", f"{r.status_code} {r.text[:160]}")
    if r.status_code == 200:
        made.append(r.json()["data"]["id"])
    r = api("post", "/vendors", admin, json={"name": f"Thin {TAG}", "status": "PENDING_VERIFICATION"})
    check("creating one with only the name is refused", r.status_code == 400 and "to create the vendor" in r.text, f"{r.status_code} {r.text[:200]}")
    check("saying what is missing", all(word in r.text for word in ("constitution", "street address", "IFSC code", "cancelled cheque")), r.text[:300])
    r = create(vendor_type="Other")
    check("Others needs saying what it is", r.status_code == 400 and "Others" in r.text, f"{r.status_code} {r.text[:160]}")
    r = create(vendor_type="Other", vendor_type_other="Cable assembler")
    check("and keeps it", r.status_code == 200 and r.json()["data"]["vendor_type_other"] == "Cable assembler", f"{r.status_code} {r.text[:160]}")
    r = create(vendor_type="Supplier")
    check("Supplier is a type", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
    r = create(who=salesperson)
    check("someone without vendor access cannot", r.status_code == 403, str(r.status_code))

    print("\nRegistered and un-registered")
    r = create(gstin="", pan="")
    check("a registered vendor needs a GSTIN and a PAN", r.status_code == 400 and "GSTIN, PAN" in r.text, f"{r.status_code} {r.text[:200]}")
    r = create(registration_type="Un-registered", gstin="")
    check("an un-registered one needs an Aadhaar", r.status_code == 400 and "Aadhaar" in r.text, f"{r.status_code} {r.text[:200]}")
    r = create(registration_type="Un-registered", aadhaar="999999999999")
    check("an un-registered vendor with a GSTIN is refused", r.status_code == 400 and "has no GSTIN" in r.text, f"{r.status_code} {r.text[:200]}")
    r = create(registration_type="Un-registered", gstin="", aadhaar="123456789012")
    check("a badly formed Aadhaar is refused", r.status_code == 400 and "12 digits" in r.text, f"{r.status_code} {r.text[:200]}")
    check("without repeating the number", "123456789012" not in r.text, r.text[:200])

    # Not anyone's number: a made-up one for this run.
    fake = "999999994321"
    r = create(registration_type="Un-registered", gstin="", aadhaar="9999 9999 4321",
               documents={"aadhaar": {"key": "a" * 32 + ".pdf", "name": "aadhaar.pdf"}})
    plain = r.json().get("data", {}) if r.status_code == 200 else {}
    check("an un-registered vendor is created with its Aadhaar", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    check("only the last four digits come back", plain.get("aadhaar_last4") == "4321" and fake not in r.text, r.text[:200])
    uid = plain.get("id")
    if uid:
        again = api("put", f"/vendors/{uid}", admin, json=full(registration_type="Un-registered", gstin="", aadhaar="", status=None))
        check("an edit with the box left blank keeps it", again.status_code == 200 and again.json()["data"].get("aadhaar_last4") == "4321", f"{again.status_code} {again.text[:200]}")
        with SessionLocal() as session:
            logged = session.execute(text("select coalesce(string_agg(cast(previous_value as text) || cast(new_value as text), ''), '') "
                                          "from procurement_activity where entity_type = 'vendor' and entity_id = :i"), {"i": uid}).scalar()
        check("the number is not written to the history", fake not in (logged or ""), str(logged)[:200])
        api("put", f"/vendors/{uid}", admin, json=full(registration_type="Un-registered", gstin="", status=None,
                                                       documents={"pan": {"key": "b" * 32 + ".pdf", "name": "pan.pdf"},
                                                                  "bank": {"key": "c" * 32 + ".pdf", "name": "bank.pdf"}}))
        short = api("post", f"/vendors/{uid}/action", admin, json={"action": "VERIFY"})
        check("verifying asks for the Aadhaar card, not a GST certificate",
              short.status_code == 400 and "Aadhaar card" in short.text and "GST" not in short.text, f"{short.status_code} {short.text[:200]}")
        moved = api("put", f"/vendors/{uid}", admin, json=full(status=None))
        check("registering the vendor drops the Aadhaar", moved.status_code == 200 and moved.json()["data"].get("aadhaar_last4") is None, f"{moved.status_code} {moved.text[:200]}")

    print("\nValues that are refused")
    for name, changes, word in [
        ("a constitution that is not one of the five", {"constitution": "Trust"}, "Constitution"),
        ("a registration that is neither", {"registration_type": "Maybe"}, "Registration"),
        ("a year of establishment in the future", {"established_on": (date.today() + timedelta(days=2)).isoformat()}, "establishment"),
        ("a cheque number with letters", {"cheque_number": "12AB"}, "cheque"),
        ("an Indian PIN of five digits", {"pin_code": "12345"}, "PIN"),
        ("an Indian mobile of nine digits", {"mobile": "987650001"}, "Mobile"),
        ("a foreign mobile too short to be one", {"mobile_dial_code": "+44", "mobile": "123"}, "mobile"),
    ]:
        r = create(**changes)
        check(f"refused: {name}", r.status_code == 400 and word.lower() in r.text.lower(), f"{r.status_code} {r.text[:160]}")

    print("\nAnother country")
    r = create(country="United Kingdom", pin_code="SW1A 1AA", mobile_dial_code="+44", mobile="7700 900123")
    saved = r.json().get("data", {}) if r.status_code == 200 else {}
    check("a postcode of letters is kept, as it is not India", r.status_code == 200 and saved.get("pin_code") == "SW1A 1AA", f"{r.status_code} {r.text[:160]}")
    check("a mobile is kept with its country code", saved.get("mobile") == "+44 7700900123", str(saved.get("mobile")))

    print("\nEditing")
    vid = made[0]
    r = api("put", f"/vendors/{vid}", admin, json=full(trade_name="Renamed Co", constitution="LLP", status=None))
    check("the new fields can be changed", r.status_code == 200 and r.json()["data"]["trade_name"] == "Renamed Co"
          and r.json()["data"]["constitution"] == "LLP", f"{r.status_code} {r.text[:160]}")

    print("\nThe list")
    r = api("get", "/vendors", admin, params={"search": "Renamed Co"})
    check("a trade name is searched", r.status_code == 200 and any(v["id"] == vid for v in r.json()["data"]), f"{r.status_code} {r.text[:120]}")
    names = lambda params: [v["name"] for v in api("get", "/vendors", admin, params={"size": 500, **params}).json()["data"]]  # noqa: E731
    asc, desc = names({"sort": "name", "direction": "asc"}), names({"sort": "name", "direction": "desc"})
    check("it sorts by name, both ways", asc == sorted(asc, key=str.lower) or asc[0] != desc[0], f"{asc[:2]} / {desc[:2]}")
    check("and the two ways are opposite", asc[0] == desc[-1] or len(set(asc)) < len(asc), f"{asc[0]} / {desc[-1]}")
    codes = [v["vendor_code"] for v in api("get", "/vendors", admin, params={"size": 500, "sort": "code", "direction": "desc"}).json()["data"]]
    check("by vendor ID too", codes == sorted(codes, reverse=True), str(codes[:3]))
    r = api("get", "/vendors", admin, params={"sort": "no-such-column"})
    check("an unknown column is ignored, not an error", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    rows = api("get", "/vendors", admin, params={"size": 500}).json()
    mine = next((v for v in rows["data"] if v["id"] == vid), {})
    check("each row says who added it", mine.get("created_by_name") == "Super Admin", str(mine.get("created_by_name")))
    check("the KPI row counts the verified", isinstance(rows["summary"].get("verified"), int), str(rows["summary"]))

    check("the summary is only what the page shows", set(rows["summary"]) == {"total", "verified"}, str(rows["summary"]))

    print("\nAdd From Excel")
    sheet = [
        {"name": f"Sheet Vendor A {TAG}", "vendor_type": "others", "constitution": "pvt ltd", "established_on": "2014",
         "registration_type": "unregistered", "mobile": "9876500022", "city": "Noida", "account_type": "cash credit"},
        {"name": f"Sheet Vendor B {TAG}", "vendor_type": "Distributor", "established_on": "01/04/2014", "gstin": "09ABCDE1234F1ZY"},
        {"name": f"Sheet Vendor B {TAG}", "vendor_type": "Dealer"},
        {"name": f"Sheet Vendor C {TAG}", "gstin": "09ABCDE1234F1ZY"},
        {"name": ""},
        {"name": f"Sheet Vendor D {TAG}", "email": "not-an-email"},
        {"name": f"Sheet Vendor E {TAG}", "vendor_type": "Spaceship"},
        {"name": f"Sheet Vendor F {TAG}", "account_number": "1.23457E+11"},
        {"name": f"Sheet Vendor G {TAG}", "established_on": (date.today() + timedelta(days=5)).isoformat()},
    ]
    r = api("post", "/vendors/bulk", admin, json={"vendors": sheet})
    out = r.json().get("data", {}) if r.status_code == 200 else {}
    check("the sheet is accepted", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
    check("two rows were saved of nine", (out.get("created"), out.get("total")) == (2, 9), str(out)[:300])
    reasons = {item["row"]: item["reason"] for item in out.get("skipped", [])}
    check("the rows skipped are 4 to 10, named by sheet row", sorted(reasons) == [4, 5, 6, 7, 8, 9, 10], str(sorted(reasons)))
    for number, word in [(4, "name already exists"), (5, "GSTIN"), (6, "name is missing"), (7, "email"), (8, "Vendor type"),
                         (9, "Excel"), (10, "establishment")]:
        check(f"row {number} says why ({word})", word.lower() in reasons.get(number, "").lower(), reasons.get(number, "none"))
    mine = [v for v in api("get", "/vendors", admin, params={"search": "Sheet Vendor", "size": 100}).json()["data"] if TAG in v["name"]]
    made.extend(v["id"] for v in mine)
    a = next((v for v in mine if v["name"].endswith(f"A {TAG}")), {})
    b = next((v for v in mine if v["name"].endswith(f"B {TAG}")), {})
    check("both are drafts, added by the person who uploaded", {v["status"] for v in mine} == {"DRAFT"}
          and {v["created_by_name"] for v in mine} == {"Super Admin"} and len(mine) == 2, str(mine)[:300])
    check("the sheet's words are matched to the form's choices",
          (a.get("vendor_type"), a.get("constitution"), a.get("registration_type"), a.get("account_type"))
          == ("Other", "Pvt Ltd", "Un-registered", "CC"), str(a)[:300])
    check("a year, or a day-first date, becomes the date", (a.get("established_on"), b.get("established_on")) == ("2014-01-01", "2014-04-01"),
          f"{a.get('established_on')} / {b.get('established_on')}")
    r = api("post", "/vendors/bulk", admin, json={"vendors": sheet[:2]})
    again = r.json().get("data", {}) if r.status_code == 200 else {}
    check("uploading the same file again adds nothing", again.get("created") == 0 and len(again.get("skipped", [])) == 2, str(again)[:200])
    check("an empty sheet is refused", api("post", "/vendors/bulk", admin, json={"vendors": []}).status_code == 400)
    check("a sheet of too many rows is refused",
          api("post", "/vendors/bulk", admin, json={"vendors": [{"name": "x"}] * 501}).status_code == 400)
    check("someone without vendor access cannot", api("post", "/vendors/bulk", salesperson, json={"vendors": sheet[:1]}).status_code == 403)

    print("\nEditing a vendor that has only a name")
    r = api("put", f"/vendors/{vid}", admin, json={"name": f"Design Vendor {TAG}"})
    check("an edit does not ask for the create-time fields", r.status_code == 200, f"{r.status_code} {r.text[:160]}")
finally:
    if made:
        with SessionLocal() as session:
            session.execute(text("delete from procurement_activity where entity_type = 'vendor' and entity_id = any(:ids)"), {"ids": made})
            session.execute(text("delete from vendor where id = any(:ids)"), {"ids": made})
            session.commit()
    print(f"   removed {len(made)} test vendor(s)")

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
