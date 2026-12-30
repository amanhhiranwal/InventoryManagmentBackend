"""A sales order is assigned to somebody, always: yourself, or someone below you.

The New Sales Order screen offers "Assigned To" as a required choice that starts
on the person raising the order, from the people they may assign to: themselves
and everyone below them in the reporting line (everyone, for a super admin).
The server holds the same line - it is the list the screen reads, and a posted
name is checked against it - so an order cannot be assigned upwards, sideways or
to nobody by posting it directly.

This checks, on a throwaway in-memory database (the office database is never
touched):

  * who each role may assign to - and that people above, beside and inactive
    are not on it;
  * the rule a posted name is held to: required, matched without regard to case
    or spaces, and refused for anyone outside the list;
  * a name that two active people share is refused for somebody else (the
    rest of the app finds a person by name, so it would point at the wrong one);
  * the person an order is assigned to can open it - found by their account,
    never by a name, so renaming yourself or sharing a name gives nothing - in
    the list and on the page alike - and fills it in while it is a draft: edits it,
    sends it for approval; once it has gone on it is read-only to them, it is
    never theirs to delete or cancel, and who signs is never less than their own
    authority needs - while somebody who only shares its name, or only reads it
    to decide on it, cannot;
  * whose order it is: editing an order and sending it for approval ask one
    question, and differ only in that a desk holding the order may edit it
    but may not send it up;
  * the deploy step that gives orders raised with nobody assigned to the person
    who raised them, once, and never over somebody's choice - and its dry run;
  * a person cannot rename themselves to a colleague's name (or put it in the
    first-name box), which is how a record that carries only a name would find
    them instead.

The create and update routes themselves, end to end, are in test_access_rules.py
section 1 (live).

Run with:
    docker exec -w /app backend_app python test_order_assignee.py
"""

import contextlib
import io
import sys

from fastapi import HTTPException

import apply_release_setup as release
from app.models.app_setting import AppSetting
from app.models.sales_order import SalesOrder
from types import SimpleNamespace

from app.controllers.sales_order_controller import SalesOrderController
from app.models.company import Company
from app.models.user import User
from app.routes.customer import _order_owner
from app.services.notification_service import NotificationService
from app.services.sales_order_service import SalesOrderService
from test_email_recipients import World

FAILURES: list[str] = []

NAMES = {
    "founder": "Nina Kapoor", "ceo": "Arjun Sethi", "avp": "Meera Rao", "zonal": "Zoya Khan", "am": "Amit Verma",
    "coordinator": "Chitra Das", "accounts": "Anil Gupta", "accounts2": "Asha Iyer",
    "production": "Pooja Nair", "logistics": "Lakshmi Pillai", "admin": "Super Admin",
}


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


class _IdText(str):
    """A user id as the token carries it (text) that the in-memory database,
    stricter than Postgres about UUID columns, will also accept in a query."""

    @property
    def hex(self) -> str:
        return self.replace("-", "")


def actor(world: World, key: str) -> dict:
    # The token carries the id as text and Postgres reads it as such; the
    # in-memory database wants the UUID itself, which changes nothing here.
    return {"user_id": world.id_of(key), "is_super_admin": key == "admin"}


def names_for(world: World, key: str) -> list[str]:
    return [p["name"] for p in SalesOrderService.assignees(actor(world, key), world.db)]


def refusal(world: World, key: str, name):
    """The name the order would be assigned to, or (status, text) of the refusal."""

    try:
        return SalesOrderService.resolve_assignee(name, actor(world, key), world.db)["name"]
    except HTTPException as failure:
        return failure.status_code, str(failure.detail)


def who_may_be_assigned() -> None:
    banner("1. Who each role may assign an order to")

    world = World()

    check("an Area Manager: only themselves", names_for(world, "am") == [NAMES["am"]], str(names_for(world, "am")))
    check("a Zonal Head: themselves, then the Area Manager under them",
          names_for(world, "zonal") == [NAMES["zonal"], NAMES["am"]], str(names_for(world, "zonal")))
    check("an AVP: themselves, then everyone below them",
          names_for(world, "avp") == [NAMES["avp"], NAMES["am"], NAMES["zonal"]], str(names_for(world, "avp")))

    ceo = names_for(world, "ceo")
    check("the CEO: themselves first", ceo[0] == NAMES["ceo"], str(ceo))
    check("then everyone below, however many steps down",
          set(ceo[1:]) == {NAMES[k] for k in ("avp", "zonal", "am", "coordinator", "accounts", "accounts2", "production", "logistics")}, str(ceo))
    check("and the rest in name order", ceo[1:] == sorted(ceo[1:], key=str.lower), str(ceo))

    founder = names_for(world, "founder")
    check("the Founder: themselves first and everyone under them, not the super admin who stands outside the line",
          founder[0] == NAMES["founder"] and NAMES["ceo"] in founder and NAMES["admin"] not in founder, str(founder))

    everyone = names_for(world, "admin")
    check("a super admin: everyone, themselves first", everyone[0] == NAMES["admin"] and len(everyone) == len(NAMES), str(everyone))

    check("nobody above, nobody beside: the Zonal Head's list has neither the AVP nor the coordinator",
          NAMES["avp"] not in names_for(world, "zonal") and NAMES["coordinator"] not in names_for(world, "zonal"))

    check("each entry says whether it is the person asking",
          [p["is_me"] for p in SalesOrderService.assignees(actor(world, "zonal"), world.db)] == [True, False])

    gone = World(inactive=("am",))
    check("a deactivated person is not offered", NAMES["am"] not in names_for(gone, "zonal"), str(names_for(gone, "zonal")))

    nobody = SalesOrderService.assignees({"user_id": "", "is_super_admin": False}, world.db)
    check("somebody with no account behind the token is offered nobody", nobody == [], str(nobody))


def what_a_posted_name_is_held_to() -> None:
    banner("2. A posted name is required, and has to be somebody they may assign to")

    world = World()

    check("themselves is accepted", refusal(world, "zonal", NAMES["zonal"]) == NAMES["zonal"])
    check("somebody below them is accepted", refusal(world, "zonal", NAMES["am"]) == NAMES["am"])
    check("however many steps down", refusal(world, "ceo", NAMES["am"]) == NAMES["am"])

    check("case and spacing do not matter, and the name is returned as recorded",
          refusal(world, "zonal", "  amit   VERMA ") == NAMES["am"], str(refusal(world, "zonal", "  amit   VERMA ")))

    for label, key, name in (
        ("the person above them", "am", NAMES["zonal"]),
        ("two levels above them", "am", NAMES["ceo"]),
        ("the Founder, from an Area Manager", "am", NAMES["founder"]),
        ("somebody beside them (a desk under the same CEO)", "zonal", NAMES["coordinator"]),
        ("somebody who is not in the CRM", "zonal", "Wizard Merlin"),
        ("the super admin, who stands outside the line", "ceo", NAMES["admin"]),
    ):
        got = refusal(world, key, name)
        check(f"{label} is refused with a 400 that says what to do",
              isinstance(got, tuple) and got[0] == 400 and "Choose yourself or somebody below you" in got[1], str(got))

    for label, blank in (("nothing", None), ("an empty string", ""), ("only spaces", "   ")):
        got = refusal(world, "zonal", blank)
        check(f"{label} is refused: Assigned To is required",
              isinstance(got, tuple) and got[0] == 400 and "required" in got[1], str(got))

    check("a super admin may assign to anyone", refusal(world, "admin", NAMES["logistics"]) == NAMES["logistics"])
    check("and the Founder to the CEO under them", refusal(world, "founder", NAMES["ceo"]) == NAMES["ceo"])

    gone = World(inactive=("am",))
    got = refusal(gone, "zonal", NAMES["am"])
    check("a deactivated person cannot be assigned an order", isinstance(got, tuple) and got[0] == 400, str(got))


def orders_raised_with_nobody_assigned() -> None:
    banner("3. Orders raised before this have nobody assigned: the deploy step gives them to their creator, once")

    world = World()

    def order(assigned, creator, number):
        row = SalesOrder(order_number=number, customer_name="Probe", status="CONFIRMED", assigned_to=assigned, creator_name=creator)
        world.db.add(row)
        return row

    empty = order(None, "Amit Verma", "SO-A1")
    blank = order("   ", "Zoya Khan", "SO-A2")
    chosen = order("Meera Rao", "Amit Verma", "SO-A3")
    legacy = order("Rohit S.", "Amit Verma", "SO-A4")
    no_creator = order(None, None, "SO-A5")
    spaces_creator = order("", "  ", "SO-A6")
    world.db.commit()

    first = release.unassigned_orders(world.db)
    for row in (empty, blank, chosen, legacy, no_creator, spaces_creator):
        world.db.refresh(row)

    check("an order with nothing assigned goes to whoever raised it", empty.assigned_to == "Amit Verma", str(empty.assigned_to))
    check("so does one with only spaces", blank.assigned_to == "Zoya Khan", str(blank.assigned_to))
    check("somebody's choice is never overwritten", chosen.assigned_to == "Meera Rao")
    check("nor a name typed in the old free-text field", legacy.assigned_to == "Rohit S.")
    check("an order whose creator is not known is left alone, not given a made-up name",
          no_creator.assigned_to is None and spaces_creator.assigned_to == "")
    check("and the step says how many", "2 order(s)" in first, first)

    later = order(None, "Amit Verma", "SO-A7")
    world.db.commit()
    check("it runs once: a later deploy does not touch an order raised afterwards",
          release.unassigned_orders(world.db) == "already done"
          and world.db.refresh(later) is None and later.assigned_to is None)
    check("the marker is the only thing it leaves behind",
          world.db.query(AppSetting).filter(AppSetting.key == "unassigned_orders_given_to_their_creator").count() == 1)


def names_two_people_share() -> None:
    banner("3. A name two active people share cannot be assigned to somebody else")

    world = World()
    twin = User(first_name="Amit", last_name="Verma", email="amit.verma.other@example.test", password="x",
                employee_id="EMP-twin", is_active=True, is_super_admin=False, reports_to_id=world.users["founder"].id)
    world.db.add(twin)
    world.db.commit()

    got = refusal(world, "zonal", NAMES["am"])
    check("the Zonal Head cannot assign to an Area Manager whose name another active person also has",
          isinstance(got, tuple) and got[0] == 400 and "More than one person is called Amit Verma" in got[1], str(got))
    check("yourself is still yours: the name an order has always carried", refusal(world, "am", NAMES["am"]) == NAMES["am"])
    check("somebody else on the list is unaffected", refusal(world, "avp", NAMES["zonal"]) == NAMES["zonal"])

    twin.is_active = False
    world.db.commit()
    check("once the other person is deactivated the name is unambiguous again", refusal(world, "zonal", NAMES["am"]) == NAMES["am"])


def one_question_about_whose_order_it_is() -> None:
    banner("4. Editing an order and sending it for approval share one reach")

    world = World()

    def reader(key):
        return {**actor(world, key), "user_id": _IdText(str(world.id_of(key)))}

    def order(creator):
        row = SalesOrder(order_number=f"SO-R-{creator}", customer_name="Probe", status="CONFIRMED",
                         creator_id=world.users[creator].id if creator else None, items=[])
        world.db.add(row)
        world.db.commit()
        world.db.refresh(row)
        return row

    def outcome(check_fn, row, key):
        try:
            check_fn(row, reader(key), world.db)
            return "allowed"
        except HTTPException as refused:
            return refused.status_code

    mine = order("am")

    for key, expect_edit, expect_send in (
        ("am", "allowed", "allowed"),            # the creator
        ("zonal", "allowed", "allowed"),         # above them
        ("avp", "allowed", "allowed"),
        ("ceo", "allowed", "allowed"),
        ("founder", "allowed", "allowed"),
        ("admin", "allowed", "allowed"),         # super admin
        ("accounts", 403, 403),                  # a desk that does not hold it yet (order is CONFIRMED: coordinator's)
        ("production", 403, 403),
        ("coordinator", "allowed", 403),         # the desk holding it may edit, never send it up
    ):
        edit_result = outcome(SalesOrderService.assert_can_edit, mine, key)
        send_result = outcome(SalesOrderService.assert_can_send_for_approval, mine, key)
        check(f"{key}: edit {edit_result}, send {send_result}", edit_result == expect_edit and send_result == expect_send,
              f"expected edit {expect_edit}, send {expect_send}")
        check(f"{key}: the page's yes/no for editing is the server's answer",
              SalesOrderService.may_edit(mine, reader(key), world.db) == (edit_result == "allowed"))

    # Somebody beside the creator, and somebody below them.
    peer = World()
    other = User(first_name="Pia", last_name="Peer", email="pia.peer@example.test", password="x", employee_id="EMP-peer",
                 is_active=True, is_super_admin=False, reports_to_id=peer.users["zonal"].id)
    peer.db.add(other)
    peer.db.commit()
    peer.db.refresh(other)
    row = SalesOrder(order_number="SO-R-peer", customer_name="Probe", status="DRAFT", creator_id=peer.users["am"].id, items=[])
    peer.db.add(row)
    peer.db.commit()
    peer.db.refresh(row)

    def peer_outcome(check_fn, who_id):
        try:
            check_fn(row, {"user_id": _IdText(str(who_id)), "is_super_admin": False}, peer.db)
            return "allowed"
        except HTTPException as refused:
            return refused.status_code

    check("a peer under the same Zonal Head can do neither",
          peer_outcome(SalesOrderService.assert_can_edit, other.id) == 403 and peer_outcome(SalesOrderService.assert_can_send_for_approval, other.id) == 403)

    # An order from before creators were recorded.
    nobody = order(None)
    check("an order with no creator recorded is not held to either, as before",
          outcome(SalesOrderService.assert_can_edit, nobody, "avp") == "allowed"
          and outcome(SalesOrderService.assert_can_send_for_approval, nobody, "avp") == "allowed")


def the_assigned_person() -> None:
    banner("5. The person an order is assigned to can open it - by their account, not their name")

    world = World()
    twin = User(first_name="Amit", last_name="Verma", email="amit.twin@example.test", password="x", employee_id="EMP-twin2",
                is_active=True, is_super_admin=False, reports_to_id=world.users["founder"].id)
    world.db.add(twin)
    world.db.commit()
    world.db.refresh(twin)

    def reader(user_id, **extra):
        return {"user_id": _IdText(str(user_id)), "is_super_admin": False, **extra}

    def order(creator, *, assigned_to_id=None, assigned_to=None, company_id=None, status="DRAFT", number="SO-AS"):
        row = SalesOrder(order_number=number, customer_name="Probe", status=status, items=[],
                         creator_id=world.users[creator].id, assigned_to=assigned_to,
                         assigned_to_id=assigned_to_id, company_id=company_id)
        world.db.add(row)
        world.db.commit()
        world.db.refresh(row)
        return row

    def may(check_fn, row, user_id):
        try:
            check_fn(row, reader(user_id), world.db)
            return True
        except HTTPException as refused:
            return refused.status_code

    am, zonal, avp = world.id_of("am"), world.id_of("zonal"), world.id_of("avp")
    given = order("zonal", assigned_to_id=am, assigned_to="Amit Verma", number="SO-AS-1")
    other = order("zonal", assigned_to_id=world.id_of("avp"), assigned_to="Meera Rao", number="SO-AS-2")
    unassigned = order("zonal", number="SO-AS-3")

    check("the Zonal Head's order, assigned to the Area Manager, opens for the Area Manager",
          may(SalesOrderService.assert_can_view, given, am) is True)
    check("and they can change it - it is theirs to work", may(SalesOrderService.assert_can_edit, given, am) is True)
    check("and send it up for approval", may(SalesOrderService.assert_can_send_for_approval, given, am) is True)
    check("an order assigned to somebody else does not open for them", may(SalesOrderService.assert_can_view, other, am) == 403)
    check("nor can they change it, nor send it up",
          may(SalesOrderService.assert_can_edit, other, am) == 403 and may(SalesOrderService.assert_can_send_for_approval, other, am) == 403)
    check("nor one assigned to nobody", may(SalesOrderService.assert_can_view, unassigned, am) == 403)
    check("the creator still opens it", may(SalesOrderService.assert_can_view, given, zonal) is True)
    check("so does somebody above the creator", may(SalesOrderService.assert_can_view, given, avp) is True)
    check("a desk with no business with a draft does not",
          may(SalesOrderService.assert_can_view, given, world.id_of("production")) == 403)

    # What the page is told, so it can leave its Edit controls off for a reader.
    def page_can_edit(user_id):
        return SalesOrderController.get_by_id(given.id, world.db, reader(user_id))["data"]["can_edit"]

    check("the page tells the assignee they may edit it, so its Edit controls show", page_can_edit(am) is True)
    check("and the creator, and somebody above them, the same", page_can_edit(zonal) is True and page_can_edit(avp) is True)

    # The form is the assignee's only while the order is a draft: once it has gone
    # for approval, or is past it, they still open it but no longer change it.
    for stage in ("PENDING_APPROVAL", "CONFIRMED", "ORDER_PROCESSED"):
        given.status = stage
        world.db.commit()
        check(f"at {stage} the assignee still opens it", may(SalesOrderService.assert_can_view, given, am) is True)
        check(f"but cannot change it, or send it up, and the page is told so ({stage})",
              may(SalesOrderService.assert_can_edit, given, am) == 403
              and may(SalesOrderService.assert_can_send_for_approval, given, am) == 403
              and page_can_edit(am) is False, str(page_can_edit(am)))
        check(f"while the creator and somebody above them still may ({stage})",
              may(SalesOrderService.assert_can_edit, given, zonal) is True and may(SalesOrderService.assert_can_edit, given, avp) is True
              and page_can_edit(zonal) is True)
        check(f"and the list still carries it for the assignee ({stage})",
              given.order_number in {o.order_number for o in SalesOrderService.visible_query(reader(am), world.db).all()})

    try:
        SalesOrderService.assert_can_edit(given, reader(am), world.db)
        said = ""
    except HTTPException as refused:
        said = str(refused.detail)
    check("the refusal tells the assignee why: it is no longer a draft", "no longer a draft" in said, said)
    given.status = "DRAFT"
    world.db.commit()
    check("sent back to Draft, the assignee fills it in again", may(SalesOrderService.assert_can_edit, given, am) is True)

    # A name is not a person.
    legacy = order("zonal", assigned_to="Amit Verma", number="SO-AS-4")
    check("an order that only carries the name (raised before the id) does not open, or change, for that person",
          may(SalesOrderService.assert_can_view, legacy, am) == 403 and may(SalesOrderService.assert_can_edit, legacy, am) == 403)
    check("nor does an order assigned to the Area Manager open - or change, or go up - for somebody with the same name",
          may(SalesOrderService.assert_can_view, given, twin.id) == 403
          and may(SalesOrderService.assert_can_edit, given, twin.id) == 403
          and may(SalesOrderService.assert_can_send_for_approval, given, twin.id) == 403)

    accounts = world.users["accounts"]
    first, last = accounts.first_name, accounts.last_name
    accounts.first_name, accounts.last_name = "Amit", "Verma"
    world.db.commit()
    check("or for somebody who renames themselves to it - to open it, change it or send it up",
          may(SalesOrderService.assert_can_view, given, world.id_of("accounts")) == 403
          and may(SalesOrderService.assert_can_edit, given, world.id_of("accounts")) == 403
          and may(SalesOrderService.assert_can_send_for_approval, given, world.id_of("accounts")) == 403)
    accounts.first_name, accounts.last_name = first, last
    world.db.commit()

    # The list, summaries and exports all ask one function.
    def listed(user_id):
        return {o.order_number for o in SalesOrderService.visible_query(reader(user_id), world.db).all()}

    check("the Area Manager's list has the order assigned to them, and not the others",
          {"SO-AS-1"} <= listed(am) and not ({"SO-AS-2", "SO-AS-3", "SO-AS-4"} & listed(am)), str(sorted(listed(am))))
    check("the namesake's list has none of them", not ({"SO-AS-1", "SO-AS-2", "SO-AS-3", "SO-AS-4"} & listed(twin.id)), str(sorted(listed(twin.id))))
    check("the creator's list still has all of them", {"SO-AS-1", "SO-AS-2", "SO-AS-3", "SO-AS-4"} <= listed(zonal))

    given.assigned_to_id = world.id_of("avp")
    world.db.commit()
    check("reassigned, the first person loses it - to open or to change - and the new one gains it",
          may(SalesOrderService.assert_can_view, given, am) == 403 and may(SalesOrderService.assert_can_edit, given, am) == 403
          and may(SalesOrderService.assert_can_view, given, avp) is True)
    given.assigned_to_id = am
    world.db.commit()

    # Like any record assigned to somebody, whichever company it is filed under:
    # the sales lists already let through what is "assigned to" the caller.
    company = Company(company_name="Probe Co", company_code="PRB", email="probe.co@example.test", phone_number="9000000000",
                      address_line_1="1 Test Road", city="Noida", state="UP", country="India", postal_code="201301")
    world.db.add(company)
    world.db.commit()
    world.db.refresh(company)
    in_company = order("zonal", assigned_to_id=am, assigned_to="Amit Verma", company_id=company.id, number="SO-AS-5")

    check("an order of a company the assignee does not work for opens for them, in the page and in the list",
          may(SalesOrderService.assert_can_view, in_company, am) is True and "SO-AS-5" in listed(am))
    check("but not for somebody else outside that company, who is not assigned it",
          may(SalesOrderService.assert_can_view, in_company, twin.id) == 403 and "SO-AS-5" not in listed(twin.id))

    # Who is told, and who owns the customer: the person, not a name.
    told = NotificationService._recipients(world.db, SimpleNamespace(assigned_to="Amit Verma", assigned_to_id=am, creator_id=zonal))
    check("an order with an assignee id tells that person, the creator and the super admin - not a namesake",
          am in told and zonal in told and world.id_of("admin") in told and twin.id not in told and world.id_of("accounts") not in told,
          str(world.keys_of(told)))
    legacy_told = NotificationService._recipients(world.db, SimpleNamespace(assigned_to="Amit Verma", assigned_to_id=None, creator_id=zonal))
    check("one raised before the id is still found by its name, as it always was", am in legacy_told and twin.id in legacy_told)

    check("the customer's owner is the assigned person even when somebody else has the same name",
          _order_owner(given, world.db)[0] == str(am), str(_order_owner(given, world.db)))
    renamed = order("zonal", assigned_to_id=am, assigned_to="Zoya Khan", number="SO-AS-7")
    check("it follows the account, not the name the order carries (the name here is somebody else's)",
          _order_owner(renamed, world.db)[0] == str(am), str(_order_owner(renamed, world.db)))
    nameless = order("zonal", assigned_to_id=None, assigned_to=None, number="SO-AS-6")
    check("with nobody assigned it is the creator", _order_owner(nameless, world.db)[0] == str(zonal))

    # Somebody who has since left is not replaced by whoever carries their name.
    world.users["am"].is_active = False
    world.db.commit()
    check("an assignee who is no longer active does not hand the customer to a namesake: it falls to the creator",
          _order_owner(given, world.db)[0] == str(zonal), str(_order_owner(given, world.db)))
    world.users["am"].is_active = True
    world.db.commit()

    # Having the order by assignment alone, and what that does and does not carry.
    check("the Area Manager has the order by assignment alone",
          SalesOrderService.acts_as_assignee(given, reader(am), world.db) is True)
    check("the creator, somebody above them, and a super admin do not - they have it in their own right",
          SalesOrderService.acts_as_assignee(given, reader(zonal), world.db) is False
          and SalesOrderService.acts_as_assignee(given, reader(avp), world.db) is False
          and SalesOrderService.acts_as_assignee(given, reader(world.id_of("admin")), world.db) is False)
    check("and somebody it is not assigned to does not either",
          SalesOrderService.acts_as_assignee(other, reader(am), world.db) is False)

    try:
        SalesOrderService.delete(given.id, reader(am), world.db)
        deleted_by_assignee = None
    except HTTPException as refused:
        deleted_by_assignee = refused.status_code
    check("the assignee cannot delete it", deleted_by_assignee == 403 and SalesOrderService.get_by_id(given.id, world.db) is not None, str(deleted_by_assignee))

    def may_move(target, user_id):
        try:
            SalesOrderService.assert_may_move_to(given, target, reader(user_id), world.db)
            return True
        except HTTPException as refused:
            return refused.status_code

    check("the assignee cannot call the order off; the creator, somebody above and a super admin can; any other move is not this rule's",
          may_move("CANCELLED", am) == 403 and may_move("CANCELLED", zonal) is True and may_move("CANCELLED", avp) is True
          and may_move("CANCELLED", world.id_of("admin")) is True and may_move("PENDING_APPROVAL", am) is True and may_move("ON_HOLD", am) is True)

    from app.services.approval_service import ApprovalService

    def chain(actor_id, creators_chain):
        return ApprovalService.chain_if_assignee_acts(
            creators_chain, "SALES_ORDER", given.id, reader(actor_id) if actor_id else None, world.db,
            "ECP", 0.0, advance_percent=30,
        )

    check("an order whose creator needs nobody still asks the assignee for their own chain (AVP then CEO)",
          chain(am, []) == ["AVP", "CEO"], str(chain(am, [])))
    check("but not when the creator, somebody above, or a super admin is the one acting - theirs stands",
          chain(zonal, []) == [] and chain(avp, []) == [] and chain(world.id_of("admin"), []) == [] and chain(None, []) == [])
    check("and the longer chain is never shortened",
          chain(am, ["AVP", "CEO"]) == ["AVP", "CEO"] and chain(am, ["Founder", "CEO", "AVP"]) == ["Founder", "CEO", "AVP"])
    check("another document type is left alone",
          ApprovalService.chain_if_assignee_acts([], "QUOTATION", given.id, reader(am), world.db, "ECP", 0.0, advance_percent=30) == [])

    # With the namesake out of the way the name is unambiguous again.
    twin.is_active = False
    world.db.commit()
    person = SalesOrderService.resolve_assignee("  amit VERMA", actor(world, "zonal"), world.db)
    check("choosing somebody returns their id with their name (the order stores both)",
          person["id"] == str(am) and person["name"] == "Amit Verma" and person["is_me"] is False, str(person))


def the_release_step() -> None:
    banner("5. The deploy step is registered, and its dry run looks without changing")

    names = [name for name, _ in release.STEPS]
    check("it is one of the release steps", ("Unassigned orders", release.unassigned_orders) in release.STEPS, str(names))
    check("and runs before the step that writes to approvers",
          names.index("Unassigned orders") < names.index("Pending orders"), str(names))

    world = World()

    def row(number, assigned, creator, creator_key=None):
        order = SalesOrder(order_number=number, customer_name="Probe", status="CONFIRMED", assigned_to=assigned, creator_name=creator,
                           creator_id=world.users[creator_key].id if creator_key else None, items=[])
        world.db.add(order)
        return order

    empty, spaces, chosen, no_creator = row("SO-P1", None, "Amit Verma", "am"), row("SO-P2", "  ", "Zoya Khan", "zonal"), row("SO-P3", "Meera Rao", "Amit Verma", "am"), row("SO-P4", "", None)
    world.db.commit()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = release.preview_unassigned(world.db)

    printed = out.getvalue()
    check("the dry run says how many would be given to their creator", "would be given to their creator: 2" in printed, printed)
    check("and how many are left (no creator recorded)", "left as they are (no creator recorded): 1" in printed, printed)
    check("and says that nothing was changed", "Nothing was changed" in printed and code == 0)

    for order in (empty, spaces, chosen, no_creator):
        world.db.refresh(order)

    check("and it changed nothing: no order was given a name, no marker was written",
          empty.assigned_to is None and spaces.assigned_to == "  " and no_creator.assigned_to == ""
          and world.db.query(AppSetting).filter(AppSetting.key == release.UNASSIGNED_MARKER).count() == 0)

    first = release.unassigned_orders(world.db)
    world.db.refresh(empty)
    world.db.refresh(spaces)
    check("the real step then does what the dry run said", "2 order(s)" in first and empty.assigned_to == "Amit Verma" and spaces.assigned_to == "Zoya Khan", first)
    world.db.refresh(chosen)
    check("and gives each the creator as a person too, so notifications follow the account",
          empty.assigned_to_id == world.users["am"].id and spaces.assigned_to_id == world.users["zonal"].id,
          f"{empty.assigned_to_id} {spaces.assigned_to_id}")
    check("a name somebody typed is not turned into an id", chosen.assigned_to_id is None and no_creator.assigned_to_id is None)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        release.preview_unassigned(world.db)
    check("afterwards the dry run says the step has already run", "yes - it will not run again" in out.getvalue(), out.getvalue())


def a_name_cannot_be_taken() -> None:
    banner("6. A person cannot rename themselves to a colleague's name")

    from app.services.user_service import UserService

    world = World()
    am = world.users["am"]
    accounts = world.users["accounts"]
    taken = (accounts.first_name, accounts.last_name)

    def refused(first, last, user=am):
        try:
            UserService.assert_name_not_taken(world.db, user, first, last)
            return None
        except HTTPException as error:
            return error.status_code

    check("the full name of an active colleague is refused", refused(*taken) == 400, str(refused(*taken)))
    check("however it is spaced or cased", refused(f"  {taken[0].upper()} ", f" {taken[1].lower()}") == 400)
    check("the whole name typed into the first-name box is refused too",
          refused(f"{taken[0]} {taken[1]}", "Zed") == 400)
    check("and so is the whole name with no surname at all", refused(f"{taken[0]} {taken[1]}", "") == 400)
    check("sharing only a first name is not a clash", refused(taken[0], "Zed") is None, str(refused(taken[0], "Zed")))
    check("nor sharing only a surname", refused("Zed", taken[1]) is None)
    check("a name nobody has is fine", refused("Amit", "Verma-Singh") is None)
    check("saving the name you already hold is not refused", refused(am.first_name, am.last_name) is None)

    # The two accounts that already share a name can still save their profile.
    twin = User(first_name=am.first_name, last_name=am.last_name, email="am.twin.name@example.test", password="x",
                employee_id="EMP-twin3", is_active=True, is_super_admin=False, reports_to_id=world.users["founder"].id)
    world.db.add(twin)
    world.db.commit()
    check("an account that already shares its name with another can save it back (the phone number changes)",
          refused(am.first_name, am.last_name, user=twin) is None and refused(am.first_name, am.last_name) is None)

    accounts.is_active = False
    world.db.commit()
    check("the name of somebody who has left is still theirs: an older record may name them", refused(*taken) == 400, str(refused(*taken)))
    accounts.is_active = True
    world.db.commit()

    # However a name is written, it is the same name - and the bell and the customer's
    # owner read it the same way, so nothing passes the guard that they then match.
    for label, first, last in (
        ("a zero-width space inside it", "Ani\u200bl", taken[1]),
        ("full-width letters", "Ａｎｉｌ", "Ｇｕｐｔａ"),
        ("a no-break space", f"{taken[0]}\u00a0", taken[1]),
        ("the surname with an invisible character", taken[0], f"{taken[1]}\u200d"),
        ("a Hangul filler", f"{taken[0]}\u3164", taken[1]),
        ("a variation selector", f"{taken[0]}\ufe0f", taken[1]),
        ("a combining grapheme joiner", f"{taken[0]}\u034f", taken[1]),
    ):
        check(f"a name that only looks different is refused ({label})", refused(first, last) == 400, f"{first!r} {last!r}")

    dotted = ("An\u0130l", taken[1])
    check("a different letter is a different name (the Turkish dotted capital I)", refused(*dotted) is None)
    from app.routes.customer import _order_owner
    from app.services.notification_service import NotificationService

    legacy_record = SimpleNamespace(assigned_to=f"{taken[0]} {taken[1]}", assigned_to_id=None, creator_id=world.id_of("zonal"))
    legacy_order = SalesOrder(order_number="SO-N-1", customer_name="Probe", status="DRAFT", items=[],
                              assigned_to=f"{taken[0]} {taken[1]}", creator_id=world.users["zonal"].id)
    world.db.add(legacy_order)
    world.db.commit()
    world.db.refresh(legacy_order)
    am.first_name, am.last_name = dotted
    world.db.commit()
    check("so the bell, which reads names the same way, does not hand that person the colleague's notifications",
          world.id_of("accounts") in NotificationService._recipients(world.db, legacy_record)
          and world.id_of("am") not in NotificationService._recipients(world.db, legacy_record))
    check("nor does the customer's owner", _order_owner(legacy_order, world.db)[0] == str(world.id_of("accounts")), str(_order_owner(legacy_order, world.db)))
    am.first_name, am.last_name = "Amit", "Verma"
    world.db.commit()

    try:
        UserService.assert_name_not_taken(world.db, am, *taken)
        said = ""
    except HTTPException as error:
        said = str(error.detail)
    check("the refusal says why and what to do, and names what was typed, not who else has it",
          "already" in said and "super admin" in said and " ".join(taken) in said, said)

    from app.core.names import name_key

    check("a character removed from the middle of a name does not leave it written differently from the same name typed plainly",
          name_key("Rene\u200b\u0301") == name_key("René") and name_key("Ａｎｉｌ  ＧＵＰＴＡ") == name_key("anil gupta"))

    # The Users routes: creating, editing and switching back on.
    def free_for(current_user, user, first, last, **kw):
        try:
            UserService.assert_name_free_for(current_user, world.db, user, first, last, **kw)
            return None
        except HTTPException as error:
            return error.status_code

    ordinary = {"user_id": str(world.id_of("zonal")), "is_super_admin": False}
    admin = {"user_id": str(world.id_of("admin")), "is_super_admin": True}

    check("somebody who is not a super admin cannot create an account under a colleague's name", free_for(ordinary, None, *taken) == 400)
    check("nor edit one into it", free_for(ordinary, am, *taken) == 400)
    check("but can create or edit under a name nobody has", free_for(ordinary, None, "Zed", "Zorro") is None and free_for(ordinary, am, "Zed", "Zorro") is None)
    check("and saving an account's own name back unchanged is not refused", free_for(ordinary, am, am.first_name, am.last_name) is None)
    check("a super admin may set up a namesake", free_for(admin, None, *taken) is None and free_for(admin, am, *taken) is None)
    zonal = world.users["zonal"]
    check("switching somebody back on is refused when another active person now has their name, though it is unchanged",
          free_for(ordinary, am, am.first_name, am.last_name, reactivating=True) == 400
          and free_for(ordinary, twin, twin.first_name, twin.last_name, reactivating=True) == 400)
    check("and fine when nobody else does", free_for(ordinary, zonal, zonal.first_name, zonal.last_name, reactivating=True) is None)
    check("a super admin switching them on is never asked", free_for(admin, am, am.first_name, am.last_name, reactivating=True) is None)

    am.is_active = False
    twin.is_active = False
    world.db.commit()
    check("somebody who has left does not clash with another who has left when one comes back",
          free_for(ordinary, twin, twin.first_name, twin.last_name, reactivating=True) is None)
    am.is_active = True
    world.db.commit()
    check("but does when the other one is back on and active",
          free_for(ordinary, twin, twin.first_name, twin.last_name, reactivating=True) == 400)
    twin.is_active = True
    world.db.commit()

    # The bulk upload is held to the same rule, in the preview and again when applied.
    from app.services.user_import_service import Person, _plan_names

    def sheet_row(action, first, last, user=None, changes=()):
        return Person(row=2, cells={}, action=action, user=user, first_name=first, last_name=last, changes=list(changes))

    clash = sheet_row("create", *taken)
    own = sheet_row("update", "Zed", "Zorro", user=am, changes=["name"])
    taking = sheet_row("update", *taken, user=am, changes=["name"])
    unchanged = sheet_row("update", am.first_name, am.last_name, user=am, changes=["phone"])
    namesake = sheet_row("create", *taken)
    _plan_names([clash, own, taking, unchanged], world.db, ordinary)
    _plan_names([namesake], world.db, admin)
    check("a sheet row adding a colleague's name is turned into an error, saying why, by anyone who is not a super admin",
          clash.action == "error" and any("already a name on file" in issue for issue in clash.issues), f"{clash.action} {clash.issues}")
    check("so is a row renaming somebody to it", taking.action == "error")
    check("a row renaming somebody to a free name, or changing something else, is left alone", own.action == "update" and unchanged.action == "update")
    check("a super admin's sheet may carry a real namesake", namesake.action == "create")


def main() -> int:
    who_may_be_assigned()
    what_a_posted_name_is_held_to()
    names_two_people_share()
    one_question_about_whose_order_it_is()
    orders_raised_with_nobody_assigned()
    the_assigned_person()
    the_release_step()
    a_name_cannot_be_taken()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All assignee checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
