"""A delivered sales order makes its buyer a customer, and the Customers list
is searched, sorted and paged by the server.

Postgres changes are rolled back. Customers live in MongoDB, so the ones made
here are deleted at the end (their customer numbers are used up).

    docker exec -w /app -e SMTP_HOST= backend_app python test_customers_from_orders.py
"""

import re
import sys
import uuid
from types import SimpleNamespace

sys.path.insert(0, "/app")

from fastapi import HTTPException  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.database.mongodb import sync_mongo_db  # noqa: E402
from app.database.postgres import engine  # noqa: E402
from app.models.sales_order import SalesOrder  # noqa: E402
from app.models.sales_order_activity import SalesOrderActivity  # noqa: E402
from app.models.user import User  # noqa: E402
from app.routes import customer as customers  # noqa: E402
from app.services.fulfilment_desk_service import FulfilmentDeskService  # noqa: E402
from app.services.sales_order_service import SalesOrderService  # noqa: E402

# The discount sign-off every order needs before it can move is not what is
# tested here (test_approval_matrix.py covers it), so it is stood aside.
SalesOrderService._assert_discount_signed_off = staticmethod(lambda *_args: None)

passed, failed = [], []
tag = uuid.uuid4().hex[:8]
connection = engine.connect()
outer = connection.begin()
db = Session(bind=connection, join_transaction_mode="create_savepoint")
store, history = sync_mongo_db["customers"], sync_mongo_db["customer_activities"]


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name + ("" if condition else f"   [{detail}]"))


def refused(call):
    try:
        call()
    except HTTPException as error:
        return error.status_code
    return None


def who(user, admin=False):
    return {"user_id": str(user.id), "is_super_admin": admin, "first_name": user.first_name,
            "last_name": user.last_name}


try:
    admin = db.query(User).filter(User.is_super_admin.is_(True)).first()
    def person(first):
        user = User(id=uuid.uuid4(), first_name=first, last_name=tag, email=f"{first.lower()}.{tag}@mailinator.com",
                    password="x", phone_number=str(uuid.uuid4().int)[:10], employee_id=f"{first}-{tag}",
                    location="Delhi")
        db.add(user)
        db.flush()
        return user

    seller, stranger = person("Seller"), person("Stranger")
    counter = iter(range(1, 100))

    def order(company, *, status="OUT_FOR_DELIVERY", contact="Ramesh Gupta", phone="+91 9812345670", gst=""):
        row = SalesOrder(
            order_number=f"SOT-{tag}-{next(counter)}", status=status, customer_name=contact, company_name=company,
            customer_type="Dealer", assigned_to=f"{seller.first_name} {seller.last_name}",
            creator_id=seller.id, creator_name=f"{seller.first_name} {seller.last_name}",
            delivery_vehicle_number="DL01AB1234", delivery_driver_name="Driver",
            customer_information={"gst": gst, "pan": "BCHPH4794L", "cin": "U12345", "primary_contact": {
                "name": contact, "designation": "Owner", "email": f"{tag}@mailinator.com", "phone": phone}},
            billing_address={"street": "1 Farm Road", "city": "Delhi", "state": "Delhi", "pin": "110001",
                             "country": "India"},
        )
        db.add(row)
        db.flush()
        return row

    def move(row, status):
        return SalesOrderService.update_status(row.id, SimpleNamespace(status=status, remarks=None),
                                               who(admin, admin=True), db)

    def records(name):
        return list(store.find({"name": {"$regex": f"^{re.escape(name)}$", "$options": "i"}}))

    def listed(user, admin_=False, **params):
        query = dict(page=1, size=10, search=None, status=None, customer_type=None, assigned_to=None,
                     state=None, date_from=None, date_to=None, sort=None, direction=None)
        query.update(params)
        return customers.get_customers(db=db, current_user=who(user, admin_), **query)

    print("\nDelivery")
    name = f"Greenfield {tag}"
    first = order(name, phone="")
    check("an order on its way makes no customer yet", records(name) == [])
    move(first, "DELIVERED")
    made = records(name)
    check("delivered, the buyer is a customer", len(made) == 1, str(len(made)))
    doc = made[0]
    check("with the order's details",
          (doc["contact_name"], doc["city"], doc["pan"], doc["coi"], doc["customer_type"], doc["stage"])
          == ("Ramesh Gupta", "Delhi", "BCHPH4794L", "U12345", "Dealer", "CLOSED"), str(doc))
    check("followed up by the order's assignee", doc["assigned_to_id"] == str(seller.id), str(doc["assigned_to_id"]))
    move(first, "INSTALLED")
    check("moving on does not add them again",
          len(records(name)) == 1 and history.count_documents({"order_id": first.id}) == 1)

    store.update_one({"_id": doc["_id"]}, {"$set": {"city": "Gurugram"}})
    second = order(name.upper())
    move(second, "DELIVERED")
    again = records(name)
    check("a second delivery adds no second record", len(again) == 1, str(len(again)))
    check("fills what was missing and keeps what was there",
          again[0]["phone"] == "+91 9812345670" and again[0]["city"] == "Gurugram", str(again[0]))
    check("and notes the delivery", history.count_documents({"order_id": second.id, "action": "Order Delivered"}) == 1)

    at_desk = order(f"Desk {tag}")
    FulfilmentDeskService.decide(at_desk.id, True, "Handed over", who(admin, admin=True), db)
    check("delivered from the Logistics desk, they are a customer",
          db.get(SalesOrder, at_desk.id).status == "DELIVERED" and len(records(f"Desk {tag}")) == 1,
          db.get(SalesOrder, at_desk.id).status)
    logged = order(f"Logged {tag}")
    SalesOrderService.log_activity(logged.id, SimpleNamespace(status="DELIVERED", remarks="Signed for", action=None),
                                   who(admin, admin=True), db)
    check("and so is one marked delivered from the order's activity log", len(records(f"Logged {tag}")) == 1)

    broken = order(f"Broken {tag}")
    real = customers.add_customer_from_order

    def boom(*_args):
        raise RuntimeError("store is down")

    customers.add_customer_from_order = boom
    try:
        move(broken, "DELIVERED")
    finally:
        customers.add_customer_from_order = real
    db.expire_all()
    check("if the customer cannot be recorded, the delivery still stands",
          db.get(SalesOrder, broken.id).status == "DELIVERED")
    check("and the order's history says so", db.query(SalesOrderActivity).filter(
        SalesOrderActivity.sales_order_id == broken.id,
        SalesOrderActivity.action == "Customer Not Recorded").count() == 1)

    print("\nThe list")
    for n in range(12):
        move(order(f"Shop {tag} {n:02d}", contact=f"Buyer {n:02d}"), "DELIVERED")
    page_one = listed(admin, True, search=tag)
    check("a page holds ten of the fifteen", len(page_one["data"]) == 10 and page_one["total"] == 15,
          f"{len(page_one['data'])} {page_one['total']}")
    found = listed(admin, True, search=f"Greenfield {tag}")
    check("the search finds one that is not on the first page",
          [r["name"] for r in found["data"]] == [name] and found["total"] == 1
          and name not in [r["name"] for r in page_one["data"]], str(found["total"]))
    code = found["data"][0]["customer_code"]
    check("and by its customer number, with or without #",
          [r["name"] for r in listed(admin, True, search=f"#{code}")["data"]] == [name])
    check("characters a pattern would read are taken literally",
          listed(admin, True, search=f"{tag}.*")["total"] == 0)
    ascending = [r["name"] for r in listed(admin, True, search=f"Shop {tag}", sort="company")["data"]]
    descending = [r["name"] for r in listed(admin, True, search=f"Shop {tag}", sort="company", direction="desc")["data"]]
    check("sorted by company both ways",
          ascending[0] == f"Shop {tag} 00" and descending[0] == f"Shop {tag} 11", f"{ascending[:1]} {descending[:1]}")
    check("an unknown column or direction is refused",
          refused(lambda: listed(admin, True, sort="password")) == 400
          and refused(lambda: listed(admin, True, sort="company", direction="up")) == 400)
    store.update_one({"_id": doc["_id"]}, {"$set": {"status": "Inactive"}})
    dead = listed(admin, True, search=tag, status="Inactive")
    check("filtered by status, with the counts to match",
          dead["total"] == 1 and listed(admin, True, search=tag, status="Active")["total"] == 14
          and listed(admin, True, search=tag)["counts"] == {"Active": 14, "Inactive": 1}, str(dead["total"]))
    check("the export reads every match, not a page",
          len(customers.get_customers(db=db, current_user=who(admin, True), page=None, size=None, search=tag,
                                      status=None, customer_type=None, assigned_to=None, state=None,
                                      date_from=None, date_to=None, sort=None, direction=None)["data"]) == 15)
    check("someone outside the team sees none of them", listed(stranger, search=tag)["total"] == 0)

    print("\nThe order to copy")
    latest = order(name, status="CONFIRMED")
    order(name, status="CANCELLED")
    order(f"Another {tag}", status="CONFIRMED")  # also a Ramesh Gupta
    row = listed(admin, True, search=f"Greenfield {tag}")["data"][0]
    check("the latest order of that company, not a cancelled one or another company's",
          row["last_order"] == {"id": str(latest.id), "number": latest.order_number}, str(row["last_order"]))
finally:
    ids = [str(d["_id"]) for d in store.find({"name": {"$regex": tag, "$options": "i"}})]
    history.delete_many({"customer_id": {"$in": ids}})
    store.delete_many({"name": {"$regex": tag, "$options": "i"}})
    db.close()
    outer.rollback()
    connection.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
