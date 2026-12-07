"""fill_sales_companies.py: old sales records get their company, and the
switcher then shows each under its own company only. It says who would stop
seeing records, and a run can be taken back.

Everything happens in one transaction that is rolled back; nothing is saved.

    docker exec -w /app backend_app python test_fill_sales_companies.py
"""

import sys
import uuid

from sqlalchemy import text

from app.core import active_company
from app.database.postgres import SessionLocal
from app.models.company import Company
from app.models.lead import Lead
from app.models.opportunity import Opportunity
from app.models.quotation import Quotation
from app.models.sales_order import SalesOrder
from app.models.user import User
from app.models.user_company import UserCompany
from app.services.lead_service import LeadService
from fill_sales_companies import fill, hidden_from_people, remember, share, undo

passed, failed = [], []


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


db = SessionLocal()
tag = uuid.uuid4().hex[:8]


def add(row):
    db.add(row)
    db.flush()
    return row


def lead(name, owner, company=None):
    return add(Lead(title=f"{tag} {name}", organization_name=f"{tag} {name}", contact_name="Fill Test",
                    status="NEW", creator_id=owner, assigned_to_id=owner, company_id=company))


def opportunity(of):
    return add(Opportunity(lead_id=of.id, title=of.title, creator_id=of.creator_id))


def proposal(of, company, number):
    return add(Quotation(quote_number=f"T{tag}{number}", opportunity_id=of.id, creator_id=of.creator_id, company_id=company))


def shown(company):
    """The test's leads a super admin sees with ``company`` picked."""
    token = active_company.set_for_request(str(company))
    try:
        return {r.id for r in LeadService.visible_query(str(nobody), True, db).filter(Lead.title.like(f"{tag}%"))}
    finally:
        active_company.reset(token)


try:
    first, second = [r[0] for r in db.execute(text("select id from companies order by company_name limit 2"))]
    # Someone with no company on their profile.
    nobody = db.execute(text("select id from users u where not exists "
                             "(select 1 from user_companies where user_id = u.id) limit 1")).scalar_one()
    one = db.execute(text("select user_id, min(company_id::text) as company_id from user_companies "
                          "group by user_id having count(distinct company_id) = 1 limit 1")).one()
    several = db.execute(text("select user_id from user_companies group by user_id "
                              "having count(distinct company_id) > 1 limit 1")).scalar()

    by_proposal = lead("from proposal", nobody)
    opp = opportunity(by_proposal)
    quote = proposal(opp, first, 1)
    order = add(SalesOrder(order_number=f"SO{tag}", quotation_id=quote.quote_number, customer_name="Fill Test", creator_id=nobody))
    by_owner = lead("from owner", one.user_id)
    undecided = lead("two proposals", nobody)
    split = opportunity(undecided)
    proposal(split, first, 2)
    proposal(split, second, 3)
    already = lead("already set", one.user_id, second)
    unknown = lead("nobody", nobody)
    plain_lead = lead("plain proposal", one.user_id)
    plain = proposal(opportunity(plain_lead), None, 4)
    chosen = lead("chosen", one.user_id)
    chosen_opp = opportunity(chosen)
    many = lead("two companies", several) if several else None

    check("before: an old lead shows under both companies",
          by_proposal.id in shown(first) and by_proposal.id in shown(second))

    fill(db, second, [chosen.id, already.id])
    db.expire_all()
    check("--leads: that lead and its opportunity get the company named",
          chosen.company_id == second and chosen_opp.company_id == second, (chosen.company_id, chosen_opp.company_id))
    check("a lead takes its proposal's company", by_proposal.company_id == first, by_proposal.company_id)
    check("so do the opportunity and the order", opp.company_id == first and order.company_id == first,
          (opp.company_id, order.company_id))
    check("else the owner's only company", str(by_owner.company_id) == one.company_id, by_owner.company_id)
    check("proposals of two companies decide nothing", undecided.company_id is None, undecided.company_id)
    check("a company already set is kept", already.company_id == second, already.company_id)
    check("nothing to go by: left empty", unknown.company_id is None, unknown.company_id)
    if many:
        check("an owner with several companies decides nothing", many.company_id is None, many.company_id)
    check("after: the lead shows under its own company only",
          by_proposal.id in shown(first) and by_proposal.id not in shown(second))
    check("a proposal is never written: its company is its letterhead", plain.company_id is None, plain.company_id)
    check("a second run changes nothing", fill(db) == [])

    fill(db, second)
    db.expire_all()
    check("--company does not write proposals either", plain.company_id is None, plain.company_id)
    check("--company fills the rest, and only the rest",
          unknown.company_id == second and by_proposal.company_id == first,
          (unknown.company_id, by_proposal.company_id))

    print("\nWho would stop seeing records")

    def company(name):
        return add(Company(company_name=f"{tag} {name}", company_code=f"{tag}{name}", phone_number="9800000000",
                           email=f"{tag}{name}@mailinator.com".lower(), address_line_1="Test", city="Noida",
                           state="UP", country="India", postal_code="201301"))

    def person(name, works_for, manager=None):
        user = add(User(first_name=name, last_name=tag, email=f"{tag}.{name}@mailinator.com".lower(), password="x",
                        employee_id=f"{tag}{name}", phone_number="9800000000",
                        reports_to_id=manager.id if manager else None))
        add(UserCompany(user_id=user.id, company_id=works_for.id))
        return user

    here, there = company("HERE"), company("THERE")
    boss = person("Boss", here)
    seller = person("Seller", there, boss)
    lead("of the team", seller.id, there.id)

    def listed(email):
        return [(c, lost) for who, c, lost in hidden_from_people(db) if who == email]

    check("a manager without the company is listed", listed(boss.email) == [(there.id, {"sales_lead": 1})], listed(boss.email))
    check("the owner is not: their own records stay", listed(seller.email) == [], listed(seller.email))
    add(UserCompany(user_id=boss.id, company_id=there.id))
    check("once the company is theirs, they are not listed", listed(boss.email) == [], listed(boss.email))

    print("\nTaking a run back")
    db.execute(text("delete from app_setting where key like 'sales_company_fill:%'"))  # rolled back below
    first_back = lead("undo me", one.user_id)
    moved = lead("moved since", one.user_id)
    set_before = lead("had one", one.user_id, second)
    remember(db, fill(db), {})
    db.execute(text("update sales_lead set company_id = :c where id = :i"), {"c": str(there.id), "i": moved.id})
    undo(db)
    db.expire_all()
    check("what the run set is cleared", first_back.company_id is None, first_back.company_id)
    check("a company changed since is left alone", moved.company_id == there.id, moved.company_id)
    check("one that was there before is left alone", set_before.company_id == second, set_before.company_id)
    check("with nothing left to take back, it says so", undo(db) is None)

    group = share(db, [here.id, there.id])
    remember(db, [], {str(here.id): None, str(there.id): None})
    undo(db)
    db.expire_all()
    check("a sales group made by the run is removed",
          group and here.sales_group is None and there.sales_group is None, (here.sales_group, there.sales_group))
finally:
    db.rollback()
    db.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
