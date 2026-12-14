"""The requisition form's rules, on the server.

Purchase type "Others", the three priorities, the cost centre from the
department, delivery to a warehouse or elsewhere (and so which company it is
for), the customers and sales orders a requisition can be raised against, and
whose requisitions the list shows.

Everything happens in one transaction that is rolled back; nothing is saved
and no mail is sent.

    docker exec -w /app -e SMTP_HOST= backend_app python test_requisition_form.py
"""

import sys
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core import active_company
from app.database.postgres import engine
from app.models.company import Company
from app.models.location import Location
from app.models.procurement import Department, PurchaseRequisition
from app.models.role import Role
from app.models.sales_order import SalesOrder
from app.models.user import User
from app.models.user_company import UserCompany
from app.models.user_role import UserRole
from app.routes import procurement as routes
from app.services.procurement import desk, masters, requisitions
from app.services.procurement.common import today

passed, failed = [], []
tag = uuid.uuid4().hex[:8]

# The services commit as they go; inside this outer transaction those commits
# only release savepoints, and the rollback at the end discards everything.
connection = engine.connect()
outer = connection.begin()
db = Session(bind=connection, join_transaction_mode="create_savepoint")


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def refused(call):
    """(status, message) of the refusal, or (None, result) if it went through."""
    try:
        return None, call()
    except HTTPException as error:
        db.rollback()
        return error.status_code, str(error.detail)


def add(row):
    db.add(row)
    db.commit()
    return row


def company(name):
    return add(Company(company_name=f"{tag} {name}", company_code=f"{tag}{name}",
                       email=f"{tag}{name}@mailinator.com".lower(), phone_number="9800000000",
                       address_line_1="Test", city="Noida", state="UP", country="India", postal_code="201301"))


def person(name, *companies, role=None, department=None, manager=None):
    user = add(User(first_name=name, last_name=tag, email=f"{tag}.{name}@mailinator.com".lower(), password="x",
                    employee_id=f"{tag}{name}", phone_number="9800000000",
                    department_id=department.id if department else None,
                    reports_to_id=manager.id if manager else None))
    for c in companies:
        add(UserCompany(user_id=user.id, company_id=c.id))
    if role:
        add(UserRole(user_id=user.id, role_id=db.query(Role.id).filter(Role.role_name == role).scalar()))
    db.refresh(user)
    return user


def who(user, admin=False):
    return {"user_id": str(user.id), "is_super_admin": admin}


def warehouse(c, name):
    return add(Location(company_id=c.id, location_name=f"{tag} {name}", location_code=f"{tag}{name}",
                        address_line_1=f"{name} Road", city="Noida", state="UP", postal_code="201301",
                        location_type="WAREHOUSE"))


def payload(**extra):
    return {
        "purchase_type": "STOCK", "priority": "NORMAL",
        "required_by": (today() + timedelta(days=7)).isoformat(),
        "delivery_location": "Site office", "delivery_address": "12 Test Lane, Noida 201301",
        "purpose": f"form test {tag}",
        "items": [{"product_name": "Chair", "quantity": 2, "uom": "Nos"}],
        **extra,
    }


def raise_pr(user, **extra):
    return refused(lambda: requisitions.create(payload(**extra), who(user), db))


def raise_direct(user, **extra):
    """Procurement's own purchase (New Procurement), which keeps every type
    and the delivery details."""
    return refused(lambda: requisitions.create_direct(payload(**extra), who(user), db))


try:
    alpha, beta, other = company("Alpha"), company("Beta"), company("Other")
    store = warehouse(alpha, "Alpha Store")
    beta_store = warehouse(beta, "Beta Store")
    foreign_store = warehouse(other, "Foreign Store")
    coded = add(Department(name=f"{tag} Design", code=f"D{tag}"))
    elsewhere = add(Department(name=f"{tag} Elsewhere", code=f"E{tag}"))

    manager = person("Manager", alpha)
    employee = person("Employee", alpha, department=coded, manager=manager)
    two = person("Two", alpha, beta, manager=manager)

    print("\nPurchase type and priority")
    status, detail = raise_pr(employee, purchase_type="OFFICE")
    check("an office purchase is not an employee's type", status == 400 and "Stock, Project, Production or Others" in detail, detail)
    status, detail = raise_pr(employee, purchase_type="OTHER", submit=True)
    check("an employee may choose Others, and says what", status == 400 and "Specify the requisition type" in detail, detail)
    status, detail = raise_direct(employee, purchase_type="OTHER")
    check("'Others' needs saying what", status == 400 and "Specify the purchase type" in detail, detail)
    status, pr = raise_direct(employee, purchase_type="OTHER", purchase_type_other="Repair work")
    check("and then reads as such", status is None and requisitions.type_label(pr) == "Others: Repair work", str(pr))
    status, pr = raise_pr(employee, purchase_type_other="ignored")
    check("the text is dropped for any other type", status is None and pr.purchase_type_other is None, str(pr))
    status, detail = raise_pr(employee, priority="URGENT")
    check("Urgent is no longer taken", status == 400 and "Low, Medium or High" in detail, detail)
    status, pr = raise_pr(employee, priority="NORMAL")
    check("NORMAL reads as Medium", requisitions.serialize(pr, db)["priority_label"] == "Medium")
    pr.priority = "URGENT"
    db.commit()
    check("an old Urgent one reads as High", requisitions.serialize(pr, db)["priority_label"] == "High")
    found = desk.queue(db, {"priority": "HIGH", "search": pr.pr_number}, page=1, size=5)["data"]
    pr.status, pr.procurement_status = "APPROVED", "AWAITING_PROCUREMENT"
    db.commit()
    found = desk.queue(db, {"priority": "HIGH", "search": pr.pr_number}, page=1, size=5)["data"]
    check("and the desk's High filter finds it", [r["id"] for r in found] == [pr.id], str(found)[:150])

    print("\nCost centre")
    status, pr = raise_pr(employee, department_id=elsewhere.id)
    check("it is the department's code", pr.cost_center_code == coded.code, str(pr.cost_center_code))
    check("their own department wins over one sent", pr.department_id == coded.id, str(pr.department_id))

    print("\nDelivery and the company")
    status, pr = raise_pr(two, delivery_location_id=str(beta_store.id), delivery_location="typed name",
                          delivery_address="", company_id=str(alpha.id), department_id=coded.id, submit=True)
    check("a warehouse gives its name, address and company",
          status is None and pr.delivery_location == beta_store.location_name
          and "Beta Store Road" in pr.delivery_address and pr.company_id == beta.id, str(pr))
    status, detail = raise_pr(two, delivery_location_id=str(foreign_store.id))
    check("another company's warehouse is refused", status == 400 and "warehouse from the list" in detail, detail)
    status, detail = raise_pr(two, company_id=str(other.id))
    check("nor can another company be named", status == 400 and "your companies" in detail, detail)
    status, detail = raise_pr(two, department_id=coded.id, submit=True)
    check("elsewhere, with two companies, one must be said", status == 400 and "company this purchase" in detail, detail)
    token = active_company.set_for_request(str(alpha.id))
    status, pr = raise_pr(two, department_id=coded.id, submit=True)
    active_company.reset(token)
    check("the company picked at the top is used", status is None and pr.company_id == alpha.id, str(pr))
    status, pr = raise_pr(employee)
    check("an only company needs no saying", pr.company_id == alpha.id, str(pr.company_id))
    status, detail = raise_direct(employee, delivery_address="")
    check("elsewhere needs the complete address", status == 400 and "complete delivery address" in detail, detail)
    offered = {w["id"] for w in masters.delivery_warehouses(who(two), db)}
    check("the form offers their companies' warehouses", offered == {str(store.id), str(beta_store.id)}, str(offered))

    print("\nCustomers and sales orders")
    seller = person("Seller", alpha, role="Area Manager")
    rep = person("Rep", alpha, manager=seller)
    items = [{"product": "Panel 75in", "sku": "P-75", "model": "SPX", "description": "With stand", "quantity_case": 3}]

    def order(c, customer, owner, status="CONFIRMED"):
        return add(SalesOrder(order_number=f"{tag}-{uuid.uuid4().hex[:6]}", customer_name=f"{tag} contact",
                              company_name=customer, creator_id=owner.id, company_id=c.id, status=status, items=items))

    live = order(alpha, f"{tag} Acme School", rep)
    order(alpha, f"{tag} Acme School", rep)
    draft = order(alpha, f"{tag} Draft Only", rep, status="DRAFT")
    foreign = order(other, f"{tag} Foreign Client", rep)

    customers = routes.sales_customer_options(search=tag, db=db, current_user=who(seller))["data"]
    check("customers who have ordered, each once",
          customers == [{"name": f"{tag} Acme School", "orders": 2}], str(customers))
    orders = routes.sales_order_options(search=tag, customer=f"{tag} Acme School", db=db, current_user=who(seller))["data"]
    numbers = {o["id"] for o in orders}
    check("their orders, not drafts or another company's",
          live.id in numbers and draft.id not in numbers and foreign.id not in numbers, str(numbers))
    line = orders[0]["lines"][0]
    check("an order's products come as requisition lines",
          (line["product_name"], line["sku"], line["model"], line["specification"], line["quantity"], line["uom"])
          == ("Panel 75in", "P-75", "SPX", "With stand", 3, "Nos"), str(line))
    check("with no prices on them", not any(k for k in line if "price" in k or "total" in k), str(line))
    status, detail = refused(lambda: routes.sales_order_options(db=db, current_user=who(employee)))
    check("only the sales chart is offered them", status == 403, f"{status} {detail}")
    status, detail = raise_direct(seller, purchase_type="SALES_ORDER", sales_order_id=foreign.id, company_id=str(alpha.id))
    check("an order they may not see cannot be linked", status == 403, f"{status} {detail}")

    print("\nWhose requisitions are listed")
    mine = requisitions.list_mine(who(employee), db, search=tag, size=100)
    check("an employee sees their own",
          mine["scope"] == "mine" and {r["requested_by"] for r in mine["data"]} == {str(employee.id)}, str(mine["total"]))
    admin = person("Admin")
    every = requisitions.list_mine(who(admin, admin=True), db, search=tag, size=100)
    check("a super admin sees everyone's",
          every["scope"] == "all" and {str(employee.id), str(two.id)} <= {r["requested_by"] for r in every["data"]},
          str(every["total"]))
    # Purchase requisitions procurement raised on its own are on the Purchase
    # Requisition list, not this one.
    total = db.query(PurchaseRequisition).filter(
        or_(PurchaseRequisition.purchase_number.is_(None),
            PurchaseRequisition.purchase_number != PurchaseRequisition.pr_number)).count()
    unsearched = requisitions.list_mine(who(admin, admin=True), db)
    check("and the All tab counts every one", unsearched["counts"]["ALL"] == total == unsearched["total"], f"{unsearched['counts']} {total}")
finally:
    db.close()
    outer.rollback()
    connection.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
