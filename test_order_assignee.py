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
  * whose order it is: editing an order and sending it for approval ask one
    question, and differ only in that a desk holding the order may edit it
    but may not send it up;
  * the deploy step that gives orders raised with nobody assigned to the person
    who raised them, once, and never over somebody's choice - and its dry run.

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
from app.models.user import User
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
    try:
        return SalesOrderService.resolve_assignee(name, actor(world, key), world.db)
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


def the_release_step() -> None:
    banner("5. The deploy step is registered, and its dry run looks without changing")

    names = [name for name, _ in release.STEPS]
    check("it is one of the release steps", ("Unassigned orders", release.unassigned_orders) in release.STEPS, str(names))
    check("and runs before the step that writes to approvers",
          names.index("Unassigned orders") < names.index("Pending orders"), str(names))

    world = World()

    def row(number, assigned, creator):
        order = SalesOrder(order_number=number, customer_name="Probe", status="CONFIRMED", assigned_to=assigned, creator_name=creator, items=[])
        world.db.add(order)
        return order

    empty, spaces, chosen, no_creator = row("SO-P1", None, "Amit Verma"), row("SO-P2", "  ", "Zoya Khan"), row("SO-P3", "Meera Rao", "Amit Verma"), row("SO-P4", "", None)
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

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        release.preview_unassigned(world.db)
    check("afterwards the dry run says the step has already run", "yes - it will not run again" in out.getvalue(), out.getvalue())


def main() -> int:
    who_may_be_assigned()
    what_a_posted_name_is_held_to()
    names_two_people_share()
    one_question_about_whose_order_it_is()
    orders_raised_with_nobody_assigned()
    the_release_step()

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
