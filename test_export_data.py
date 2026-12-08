"""Export Data: every record of a list, for those allowed to download it.

Checks that the file holds all the records the person sees on the list (not
one page of them) and nobody else's, that downloading needs its own tick,
and that text from a record can never run as a formula in Excel.

Everything happens in one transaction that is rolled back; nothing is saved.

    docker exec -w /app backend_app python test_export_data.py
"""

import json
import sys
import uuid
from io import BytesIO

from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy.orm import Session

from app.core import active_company
from app.database.postgres import engine
from app.middleware.permission_middleware import require_granted
from app.models.company import Company
from app.models.lead import Lead
from app.models.opportunity import Opportunity
from app.models.permission import Permission
from app.models.quotation import Quotation
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.sales_order import SalesOrder
from app.models.user import User
from app.models.user_company import UserCompany
from app.models.user_role import UserRole
from app.services import export_service

passed, failed = [], []
tag = uuid.uuid4().hex[:8]
connection = engine.connect()
outer = connection.begin()
db = Session(bind=connection, join_transaction_mode="create_savepoint")


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def add(row):
    db.add(row)
    db.commit()
    return row


def company(name):
    return add(Company(company_name=f"{tag} {name}", company_code=f"{tag}{name}",
                       email=f"{tag}{name}@mailinator.com".lower(), phone_number="9800000000",
                       address_line_1="Test", city="Noida", state="UP", country="India", postal_code="201301"))


def person(name, *companies, manager=None):
    user = add(User(first_name=name, last_name=tag, email=f"{tag}.{name}@mailinator.com".lower(), password="x",
                    employee_id=f"{tag}{name}", phone_number="9800000000",
                    reports_to_id=manager.id if manager else None))
    for c in companies:
        add(UserCompany(user_id=user.id, company_id=c.id))
    return user


def who(user, admin=False):
    return {"user_id": str(user.id), "is_super_admin": admin}


def sheet(content):
    """The file as a list of {header: value}, and the raw cells."""
    page = load_workbook(BytesIO(content)).active
    cells = list(page.iter_rows())
    headers = [c.value for c in cells[0]]
    return [dict(zip(headers, [c.value for c in row])) for row in cells[1:]], cells


def allowed(user, key):
    try:
        require_granted(key)(current_user=who(user), db=db)
        return True
    except HTTPException as error:
        if error.status_code != 403:
            raise
        return False


try:
    alpha, beta = company("Alpha"), company("Beta")
    manager = person("Manager", alpha, beta)
    rep = person("Rep", alpha, beta, manager=manager)
    outsider = person("Outsider", alpha)

    formula = '=HYPERLINK("http://example.com","click")'
    for n in range(24):
        add(Lead(title=f"{tag} {n}", organization_name=f"{tag} Org {n}", contact_name="T", status="NEW",
                 creator_id=rep.id, assigned_to_id=rep.id, company_id=alpha.id))
    add(Lead(title=f"{tag} formula", organization_name=formula, remarks="bell\x07 remark", status="NEW",
             creator_id=rep.id, company_id=alpha.id))
    old = "CRM_META:" + json.dumps({"organizationName": f"{tag} Legacy Org", "email": "old@mailinator.com",
                                   "website": ["a.example", "b.example"]})
    add(Lead(title=f"{tag} legacy", description=old, status="CONVERTED", creator_id=rep.id, company_id=beta.id))
    add(Lead(title=f"{tag} not theirs", organization_name=f"{tag} Hidden", status="NEW",
             creator_id=outsider.id, company_id=alpha.id))

    opp = add(Opportunity(title=f"Contact ({tag} deal)", creator_id=rep.id, company_id=alpha.id, status="DEMO", deal_value=1500))
    add(Quotation(quote_number=f"Q{tag}", opportunity_id=opp.id, creator_id=rep.id, company_id=alpha.id,
                  status="SENT", total_payable=99.5))
    add(SalesOrder(order_number=f"S{tag}", customer_name=f"{tag} customer", creator_id=rep.id, company_id=alpha.id,
                   status="ORDER_PROCESSED", grand_total=250, customer_information={"primary_contact": {"phone": "98"}}))

    print("\nLeads")
    rows, cells = sheet(export_service.leads(who(manager), db))
    mine = [r for r in rows if tag in str(r["Title"])]
    check("every lead of the team, not one page", len(mine) == 26, len(mine))
    check("none of anyone outside the team", not any(r["Organization Name"] == f"{tag} Hidden" for r in rows))
    legacy = next(r for r in mine if r["Title"] == f"{tag} legacy")
    check("an old lead's details come from its description",
          legacy["Organization Name"] == f"{tag} Legacy Org" and legacy["Email"] == "old@mailinator.com", str(legacy)[:200])
    check("an odd stored value is written as text", "a.example" in str(legacy["Website"]), str(legacy["Website"]))
    check("the lead ID reads as on screen", str(legacy["Lead ID"]).startswith("#LD-"), str(legacy["Lead ID"]))
    check("with the screen's wording and the company",
          legacy["Status"] == "Converted" and legacy["Company"] == f"{tag} Beta", str(legacy)[:200])
    column = [c.value for c in cells[0]].index("Organization Name")
    bad = next(row[column] for row in cells[1:] if row[column].value == formula)
    check("a name starting with = stays text", bad.data_type == "s", bad.data_type)
    check("control characters are dropped",
          next(r for r in mine if r["Title"] == f"{tag} formula")["Remarks"] == "bell remark")

    token = active_company.set_for_request(str(beta.id))
    picked, _ = sheet(export_service.leads(who(manager), db))
    active_company.reset(token)
    check("the company picked at the top is kept to",
          [r["Title"] for r in picked if tag in str(r["Title"])] == [f"{tag} legacy"], len(picked))

    admin_rows, _ = sheet(export_service.leads(who(person("Admin"), admin=True), db))
    check("a super admin gets everyone's", len([r for r in admin_rows if tag in str(r["Title"])]) == 27)

    print("\nOpportunities, proposals and sales orders")
    rows, _ = sheet(export_service.opportunities(who(manager), db))
    deal = next((r for r in rows if r["Opportunity Name"] == f"{tag} deal"), {})
    check("the opportunity, with stage and value",
          deal.get("Status") == "Demo Scheduled" and deal.get("Est. Deal Value") == 1500, str(deal)[:200])
    rows, _ = sheet(export_service.proposals(who(manager), db))
    quote = next((r for r in rows if r["Proposal ID"] == f"Q{tag}"), {})
    check("the proposal, with status and value", quote.get("Status") == "Sent" and quote.get("Order Value") == 99.5,
          str(quote)[:200])
    rows, _ = sheet(export_service.sales_orders(who(manager), db))
    order = next((r for r in rows if r["Order ID"] == f"S{tag}"), {})
    check("the sales order, with status and contact",
          order.get("Status") == "With Accounts" and order.get("Contact Phone") == "98", str(order)[:200])
    for name, build in (("opportunities", export_service.opportunities), ("proposals", export_service.proposals),
                        ("sales orders", export_service.sales_orders)):
        rows, _ = sheet(build(who(outsider), db))
        check(f"someone outside the team gets none of these {name}", not any(tag in str(r) for r in rows))

    print("\nWho may download")
    role = add(Role(role_name=f"{tag} Reader"))
    add(UserRole(user_id=manager.id, role_id=role.id))
    permissions = {}
    for key in ("lead.read", "lead.create", "lead.export"):
        permissions[key] = db.query(Permission).filter(Permission.permission_name == key).first() \
            or add(Permission(permission_name=key, module=key.split(".")[0]))
    for key in ("lead.read", "lead.create"):
        add(RolePermission(role_id=role.id, permission_id=permissions[key].id))
    db.expire_all()
    check("seeing and creating leads does not allow downloading", not allowed(manager, "lead.export"))
    add(RolePermission(role_id=role.id, permission_id=permissions["lead.export"].id))
    db.expire_all()
    check("the Export tick allows it", allowed(manager, "lead.export"))
    check("only for that list", not allowed(manager, "opportunity.export") and not allowed(manager, "order.export"))
    check("a super admin needs no tick",
          require_granted("lead.export")(current_user=who(manager, admin=True), db=db) is not None)
finally:
    db.close()
    outer.rollback()
    connection.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
