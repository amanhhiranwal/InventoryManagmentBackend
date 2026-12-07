"""Who sees a company's sales records.

Companies in one sales group share leads, opportunities, proposals, sales
orders and their proforma invoices. A company outside it does not: a manager
whose profile lacks the company does not see their team's records of it, in
the lists or by opening one, until the company is assigned to them.

Everything happens in one transaction that is rolled back; nothing is saved.

    docker exec -w /app backend_app python test_sales_company_sharing.py
"""

import sys
import uuid

from fastapi import HTTPException

from app.core import active_company
from app.database.postgres import SessionLocal
from app.models.company import Company
from app.models.lead import Lead
from app.models.opportunity import Opportunity
from app.models.proforma_invoice import ProformaInvoice
from app.models.quotation import Quotation
from app.models.sales_order import SalesOrder
from app.models.user import User
from app.models.user_company import UserCompany
from app.services.approval_service import ApprovalService
from app.services.lead_service import LeadService
from app.services.opportunity_service import OpportunityService
from app.services.proforma_invoice_service import ProformaInvoiceService
from app.services.quotation_service import QuotationService
from app.services.sales_order_service import SalesOrderService

passed, failed = [], []
tag = uuid.uuid4().hex[:8]
db = SessionLocal()


def check(name, condition, detail=""):
    (passed if condition else failed).append(name)
    print(f"  {'PASS' if condition else 'FAIL'}  {name}" + ("" if condition else f"   [{detail}]"))


def add(row):
    db.add(row)
    db.flush()
    return row


def company(name, group=None):
    return add(Company(company_name=f"{tag} {name}", company_code=f"{tag}{name}", email=f"{tag}{name}@mailinator.com".lower(),
                       phone_number="9800000000", address_line_1="Test", city="Noida", state="UP", country="India",
                       postal_code="201301", sales_group=group))


def person(name, manager=None, *companies):
    user = add(User(first_name=name, last_name=tag, email=f"{tag}.{name}@mailinator.com".lower(), password="x",
                    employee_id=f"{tag}{name}", phone_number="9800000000", reports_to_id=manager.id if manager else None))
    for c in companies:
        add(UserCompany(user_id=user.id, company_id=c.id))
    return user


def records(owner, c):
    """One of each, raised by ``owner`` for company ``c``."""
    name = f"{tag} {c.company_code if c else 'none'}"
    cid = c.id if c else None
    lead = add(Lead(title=name, contact_name="T", status="NEW", creator_id=owner.id, company_id=cid))
    opp = add(Opportunity(title=name, lead_id=lead.id, creator_id=owner.id, company_id=cid))
    quote = add(Quotation(quote_number=f"Q{uuid.uuid4().hex[:10]}", opportunity_id=opp.id, creator_id=owner.id, company_id=cid))
    order = add(SalesOrder(order_number=f"S{uuid.uuid4().hex[:10]}", customer_name=name, creator_id=owner.id, company_id=cid))
    invoice = add(ProformaInvoice(pi_number=f"P{uuid.uuid4().hex[:10]}", sales_order_id=order.id, customer_name=name, creator_id=owner.id))
    return lead, opp, quote, order, invoice


def listed(user, rows, picked=None, admin=False):
    """Which of ``rows`` the lists show: one True/False per kind."""
    who = {"user_id": str(user.id), "is_super_admin": admin}
    token = active_company.set_for_request(str(picked.id) if picked else None)
    try:
        lead, opp, quote, order, invoice = rows
        return [
            LeadService.visible_query(str(user.id), admin, db).filter(Lead.id == lead.id).count() == 1,
            OpportunityService.visible_query(who, db).filter(Opportunity.id == opp.id).count() == 1,
            QuotationService.visible_query(who, db).filter(Quotation.id == quote.id).count() == 1,
            SalesOrderService.visible_query(who, db).filter(SalesOrder.id == order.id).count() == 1,
            invoice.id in {i.id for i in ProformaInvoiceService.get_visible(who, db, order.id)},
        ]
    finally:
        active_company.reset(token)


def opens(user, rows):
    """Which of ``rows`` can be opened by id."""
    who = {"user_id": str(user.id), "is_super_admin": False}
    guards = (LeadService.assert_can_modify_lead, OpportunityService.assert_can_edit, QuotationService.assert_can_modify,
              SalesOrderService.assert_can_view, ProformaInvoiceService.assert_can_edit)
    answers = []
    for guard, row in zip(guards, rows):
        try:
            guard(row, who, db)
            answers.append(True)
        except HTTPException as refused:
            assert refused.status_code == 403
            answers.append(False)
    return answers


ALL, NONE = [True] * 5, [False] * 5

try:
    noida, bangalore, maker = company("NOI", f"{tag} Group"), company("BLR", f"{tag} group"), company("MSM")
    boss = person("Boss", None, noida)
    maker_boss = person("MakerBoss", None, maker)
    seller = person("Seller", boss, noida, bangalore, maker)
    at_noida, at_bangalore, at_maker, at_none = (records(seller, c) for c in (noida, bangalore, maker, None))

    print("\nA manager with Noida only")
    check("sees the team's Noida records", listed(boss, at_noida) == ALL and opens(boss, at_noida) == ALL,
          (listed(boss, at_noida), opens(boss, at_noida)))
    check("and Bangalore's, in the same sales group", listed(boss, at_bangalore) == ALL and opens(boss, at_bangalore) == ALL,
          (listed(boss, at_bangalore), opens(boss, at_bangalore)))
    check("not Makerspace's, in any list", listed(boss, at_maker) == NONE, listed(boss, at_maker))
    check("nor by opening one", opens(boss, at_maker) == NONE, opens(boss, at_maker))

    def may(guard, row, user):
        try:
            guard(row, {"user_id": str(user.id), "is_super_admin": False}, db)
            return True
        except HTTPException:
            return False

    proposal = at_maker[2]
    check("nor to read the proposal", not may(QuotationService.assert_can_view, proposal, boss))
    real = ApprovalService.is_approver_of
    ApprovalService.is_approver_of = staticmethod(lambda kind, document, who, session: document == proposal.id)
    try:
        check("asked to approve it, they can read the proposal", may(QuotationService.assert_can_view, proposal, boss))
        check("but still cannot change it", not may(QuotationService.assert_can_modify, proposal, boss))
    finally:
        ApprovalService.is_approver_of = real
    check("and still those with no company", listed(boss, at_none) == ALL and opens(boss, at_none) == ALL,
          (listed(boss, at_none), opens(boss, at_none)))

    print("\nA proposal with no company of its own")
    blank = records(seller, maker)
    blank[2].company_id = None
    db.flush()
    check("counts under its opportunity's: hidden from them", listed(boss, blank)[2] is False and opens(boss, blank)[2] is False,
          (listed(boss, blank)[2], opens(boss, blank)[2]))
    check("shown with that company picked, not another",
          [listed(seller, blank, c)[2] for c in (maker, noida)] == [True, False],
          [listed(seller, blank, c)[2] for c in (maker, noida)])

    print("\nOnce Makerspace is assigned to them")
    add(UserCompany(user_id=boss.id, company_id=maker.id))
    check("they see its records", listed(boss, at_maker) == ALL and opens(boss, at_maker) == ALL,
          (listed(boss, at_maker), opens(boss, at_maker)))

    print("\nA manager with Makerspace only")
    seller.reports_to_id = maker_boss.id
    db.flush()
    check("sees Makerspace's", listed(maker_boss, at_maker) == ALL and opens(maker_boss, at_maker) == ALL)
    check("not Noida's or Bangalore's",
          [listed(maker_boss, r) + opens(maker_boss, r) for r in (at_noida, at_bangalore)] == [NONE + NONE] * 2,
          [listed(maker_boss, r) + opens(maker_boss, r) for r in (at_noida, at_bangalore)])

    print("\nThe switcher (proforma invoices do not follow it)")
    four = slice(0, 4)
    for who, admin in ((seller, False), (boss, True)):
        label = "a super admin" if admin else "the seller"
        check(f"{label}, Noida picked: Noida and Bangalore, not Makerspace",
              [listed(who, r, noida, admin)[four] for r in (at_noida, at_bangalore, at_maker)] == [ALL[four], ALL[four], NONE[four]])
        check(f"{label}, Bangalore picked: the same",
              [listed(who, r, bangalore, admin)[four] for r in (at_noida, at_bangalore, at_maker)] == [ALL[four], ALL[four], NONE[four]])
        check(f"{label}, Makerspace picked: Makerspace only",
              [listed(who, r, maker, admin)[four] for r in (at_noida, at_bangalore, at_maker)] == [NONE[four], NONE[four], ALL[four]])
    try:
        listed(maker_boss, at_noida, noida)
        check("picking a company not on the profile is refused", False, "it was allowed")
    except HTTPException as refused:
        check("picking a company not on the profile is refused", refused.status_code == 403, refused.status_code)

    print("\nA person's own records")
    db.query(UserCompany).filter(UserCompany.user_id == seller.id).delete()
    check("stay with them without the company", listed(seller, at_maker) == ALL and opens(seller, at_maker) == ALL,
          (listed(seller, at_maker), opens(seller, at_maker)))
finally:
    db.rollback()
    db.close()

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
