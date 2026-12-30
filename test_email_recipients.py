"""Who each approval and workflow email is addressed to.

An approval email goes only to the person whose turn it is, and the
founder is written to on the founder's step and on no other. The same goes
for the fulfilment letters that follow once an order is confirmed: each is
addressed to the desk the order has just landed on, or to its owner where
it is nobody's desk. The rest of the reporting line is told through the
in-app bell, which these checks also hold in place.

Everything here runs against a throwaway in-memory database that is built
and dropped inside the test, so the office database is never touched and
nothing needs cleaning up. The mailer is replaced, and the SMTP client is
made to fail loudly if anything reaches for it, so no real email can leave.
All the addresses are mailinator ones.

Run with:
    docker exec -w /app backend_app python test_email_recipients.py
"""

import logging
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401 - registers every table
from app.core.fulfilment import DESKS
from app.core.workflow_status import SalesOrderStatus
from app.database.base import Base
from app.models.approval import ApprovalDocument, ApprovalStatus, SalesApproval
from app.models.role import Role
from app.models.user import User
from app.services import approval_service, fulfilment_notice
from app.services.approval_service import ApprovalService
from app.services.email_service import EmailService

FAILURES: list[str] = []

#: Everyone in the demo business: key -> (first, last, roles, reports to).
#: The chain runs Area Manager -> Zonal Head -> AVP -> CEO -> Founder, the
#: same shape seed_sales_team.py builds, and the four desks sit beside it.
PEOPLE = {
    "founder": ("Nina", "Kapoor", ["Founder"], None),
    "ceo": ("Arjun", "Sethi", ["CEO"], "founder"),
    "avp": ("Meera", "Rao", ["AVP"], "ceo"),
    "zonal": ("Zoya", "Khan", ["Zonal Head"], "avp"),
    "am": ("Amit", "Verma", ["Area Manager"], "zonal"),
    "coordinator": ("Chitra", "Das", ["Business Coordinator"], "ceo"),
    "accounts": ("Anil", "Gupta", ["Accounts"], "ceo"),
    "accounts2": ("Asha", "Iyer", ["Accounts"], "ceo"),
    "production": ("Pooja", "Nair", ["Production Tech Head"], "ceo"),
    "logistics": ("Lakshmi", "Pillai", ["Logistics"], "ceo"),
    "admin": ("Super", "Admin", [], None),
}

SALESPERSON = "am"
LINE_ABOVE = ["zonal", "avp", "ceo", "founder"]


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  - {detail}" if detail else ""))


def banner(title: str) -> None:
    print(f"\n{title}")


def mail(key: str) -> str:
    return f"{key}@mailinator.com"


# ----------------------------------------------------------------------
# A throwaway world
# ----------------------------------------------------------------------
class World:
    """The people above, in a database that exists only for one scenario."""

    def __init__(self, *, no_address=(), inactive=(), absent=(), super_admin=("admin",)):
        engine = create_engine("sqlite://")

        for table in Base.metadata.sorted_tables:
            try:
                table.create(engine)
            except Exception:  # noqa: BLE001 - a table that is Postgres-only is not needed here
                pass

        self.db = sessionmaker(bind=engine, expire_on_commit=False)()
        self.users: dict[str, User] = {}
        roles: dict[str, Role] = {}
        blank = 0

        for key, (first, last, held, boss) in PEOPLE.items():
            if key in absent:
                continue

            for name in held:
                if name not in roles:
                    roles[name] = Role(role_name=name)
                    self.db.add(roles[name])

            if key in no_address:
                blank += 1
                address = " " * blank  # unique, and nothing a mailer could use
            else:
                address = mail(key)

            user = User(
                first_name=first,
                last_name=last,
                email=address,
                password="x",
                employee_id=f"EMP-{key}",
                is_active=key not in inactive,
                is_super_admin=key in super_admin,
                reports_to_id=self.users[boss].id if boss in self.users else None,
            )
            user.roles = [roles[name] for name in held]
            self.db.add(user)
            self.db.flush()
            self.users[key] = user

        self.db.commit()

    def id_of(self, key: str):
        return self.users[key].id

    def keys_of(self, ids) -> set[str]:
        by_id = {str(u.id): k for k, u in self.users.items()}
        return {by_id.get(str(i), str(i)) for i in ids}

    def keys_for_addresses(self, addresses) -> set[str]:
        by_address = {u.email.strip(): k for k, u in self.users.items()}
        return {by_address.get(a, a) for a in addresses}

    def approval(self, chain: list[str]) -> SalesApproval:
        requester = self.users[SALESPERSON]
        row = SalesApproval(
            document_type=ApprovalDocument.SALES_ORDER,
            document_id=11,
            document_number="SO-TEST-11",
            price_type="ECP",
            discount_percent=25.0,
            discount_amount=25000.0,
            document_value=100000.0,
            above_list_price=False,
            status=ApprovalStatus.PENDING,
            current_step=0,
            steps=[
                {
                    "role": role,
                    "approver_id": None,
                    "approver_name": None,
                    "decision": None,
                    "remarks": None,
                    "decided_at": None,
                }
                for role in chain
            ],
            requested_by=requester.id,
            requested_by_name="Amit Verma",
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def order(self, status: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=7,
            order_number="SO-TEST-7",
            customer_name="Test Customer Pvt Ltd",
            grand_total=100000,
            outstanding_balance=50000,
            creator_id=self.users[SALESPERSON].id,
            status=status,
        )


class Tap:
    """What the code under test tried to send, and what it logged."""

    def __init__(self):
        self.mails: list[dict] = []
        self.bells: list[dict] = []
        self.logs: list[logging.LogRecord] = []

    def last_mail(self) -> dict | None:
        return self.mails[-1] if self.mails else None

    def addressed(self, mail_: dict | None = None) -> list[str]:
        mail_ = mail_ or self.last_mail() or {}
        return list(mail_.get("to") or []) + list(mail_.get("cc") or [])

    def warnings(self) -> list[str]:
        return [r.getMessage() for r in self.logs if r.levelno == logging.WARNING]

    def errors(self) -> list[str]:
        return [r.getMessage() for r in self.logs if r.levelno >= logging.ERROR]


class _Handler(logging.Handler):
    def __init__(self, tap: Tap):
        super().__init__(level=logging.WARNING)
        self.tap = tap

    def emit(self, record):
        self.tap.logs.append(record)


def _no_smtp(*args, **kwargs):
    raise AssertionError("a real SMTP connection was attempted")


@contextmanager
def tapped():
    """Replace the mailer and the bell, and fail if SMTP is touched."""

    tap = Tap()

    def fake_send(to, subject, text_body, html_body=None, cc=None, bcc=None, attachments=None):
        tap.mails.append({
            "to": [to] if isinstance(to, str) else list(to or []),
            "cc": list(cc or []),
            "subject": subject,
            "text": text_body,
        })
        return True

    def fake_notify(db, user_ids, **kwargs):
        tap.bells.append({"ids": list(user_ids or []), **kwargs})

    handler = _Handler(tap)
    loggers = [logging.getLogger(approval_service.__name__), logging.getLogger(fulfilment_notice.__name__)]

    for logger in loggers:
        logger.addHandler(handler)

    try:
        with patch.object(EmailService, "send", staticmethod(fake_send)), \
             patch("smtplib.SMTP", _no_smtp), \
             patch("smtplib.SMTP_SSL", _no_smtp), \
             patch.object(approval_service, "notify_users", fake_notify), \
             patch.object(fulfilment_notice, "notify_users", fake_notify), \
             patch("app.services.sales_order_pdf_service.sales_order_attachment", lambda *a, **k: None), \
             patch.object(ApprovalService, "_apply_to_document", staticmethod(lambda *a, **k: None)):
            yield tap
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def as_user(world: World, key: str) -> dict:
    return {"user_id": str(world.id_of(key))}


# ----------------------------------------------------------------------
# Approval emails
# ----------------------------------------------------------------------
def approval_walks_the_chain() -> None:
    banner("1. A sales order walks AVP -> CEO -> Founder, one letter to one person each time")

    world = World()
    approval = world.approval(["AVP", "CEO", "Founder"])

    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")

        sent = tap.last_mail()
        check("raised: one letter, to the AVP alone", world.keys_for_addresses(tap.addressed(sent)) == {"avp"}, str(tap.addressed(sent)))
        check("raised: nobody is copied", sent is not None and sent["cc"] == [])
        check("raised: the founder is not written to", mail("founder") not in tap.addressed(sent))
        check("raised: same subject as before", sent is not None and sent["subject"] == "Approval needed - Sales order SO-TEST-11", str(sent and sent["subject"]))
        check("raised: still opens 'Dear AVP,'", sent is not None and "Dear AVP," in sent["text"])
        check("raised: bell goes to the AVP", world.keys_of(tap.bells[-1]["ids"]) == {"avp"}, str(tap.bells[-1]["ids"]))

        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        sent = tap.last_mail()
        check("AVP approves: next letter to the CEO alone", world.keys_for_addresses(tap.addressed(sent)) == {"ceo"}, str(tap.addressed(sent)))
        check("AVP approves: the founder is NOT written to yet", mail("founder") not in tap.addressed(sent))
        check("AVP approves: still opens 'Dear CEO,'", "Dear CEO," in sent["text"])

        ApprovalService.decide(approval.id, True, None, as_user(world, "ceo"), world.db)
        sent = tap.last_mail()
        check("CEO approves: now the founder's step - letter to the founder alone", world.keys_for_addresses(tap.addressed(sent)) == {"founder"}, str(tap.addressed(sent)))
        check("CEO approves: still opens 'Dear Founder,'", "Dear Founder," in sent["text"])

        ApprovalService.decide(approval.id, True, None, as_user(world, "founder"), world.db)
        sent = tap.last_mail()
        check("fully approved: the letter goes back to whoever raised it, alone", world.keys_for_addresses(tap.addressed(sent)) == {"am"}, str(tap.addressed(sent)))
        check("fully approved: the founder is not copied on their own sign-off", mail("founder") not in tap.addressed(sent))
        check("fully approved: the bell still tells the raiser and the whole line", world.keys_of(tap.bells[-1]["ids"]) == {"am", *LINE_ABOVE}, str(world.keys_of(tap.bells[-1]["ids"])))
        check("four letters in all, one per step", len(tap.mails) == 4, str(len(tap.mails)))
        check("nothing went wrong behind the scenes", tap.errors() == [], str(tap.errors()))


def rejection_goes_to_the_raiser_only() -> None:
    banner("2. A rejection tells the person who raised it, and nobody else")

    world = World()
    approval = world.approval(["AVP", "CEO", "Founder"])

    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        ApprovalService.decide(approval.id, True, None, as_user(world, "avp"), world.db)
        ApprovalService.decide(approval.id, False, "Too deep", as_user(world, "ceo"), world.db)

        sent = tap.last_mail()
        check("rejected at the CEO: letter to the raiser alone", world.keys_for_addresses(tap.addressed(sent)) == {"am"}, str(tap.addressed(sent)))
        check("rejected: the founder and the AVP are not written to", not {mail("founder"), mail("avp")} & set(tap.addressed(sent)))
        check("rejected: wording is the same ('Not approved')", sent["subject"] == "Not approved - Sales order SO-TEST-11", sent["subject"])
        check("rejected: the bell still tells the line", "founder" in world.keys_of(tap.bells[-1]["ids"]))
        check("no founder letter was ever sent", all(mail("founder") not in tap.addressed(m) for m in tap.mails))


def approval_fallbacks() -> None:
    banner("3. A step with nobody to write to still reaches someone who can act - never the line")

    # 3a. The AVP has no address on file: the one super admin who can decide any step.
    world = World(no_address=("avp",))
    approval = world.approval(["AVP", "CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("AVP has no address: the ask goes to the super admin alone", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))
        check("AVP has no address: the founder, CEO and raiser are not written to", not {mail("founder"), mail("ceo"), mail("am")} & set(tap.addressed()))
        check("AVP has no address: the bell still rings for the AVP", world.keys_of(tap.bells[-1]["ids"]) == {"avp"}, str(tap.bells[-1]["ids"]))
        check("AVP has no address: no error behind the scenes", tap.errors() == [], str(tap.errors()))

    # 3b. Nobody holds the AVP role at all: the existing escalation to a super admin, mailed to them alone.
    world = World(absent=("avp",))
    approval = world.approval(["AVP", "CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("no AVP anywhere: the ask goes to the super admin alone", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))
        check("no AVP anywhere: the founder is not written to", mail("founder") not in tap.addressed())

    # 3c. An AVP who has left (inactive) is treated like no AVP.
    world = World(inactive=("avp",))
    approval = world.approval(["AVP", "CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("AVP inactive: the ask goes to the super admin alone", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))
        check("AVP inactive: the founder is not written to", mail("founder") not in tap.addressed())

    # 3d. The AVP cannot be written to and neither can any super admin: no letter and no bell, said in the log.
    world = World(no_address=("avp", "admin"))
    approval = world.approval(["AVP", "CEO", "Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("nobody can be written to: no letter goes - and certainly not to the founder", tap.mails == [], str(tap.mails))
        check("nobody can be written to: it is said in the log, not skipped quietly", any("No email or in-app notification sent for approval" in w for w in tap.warnings()), str(tap.warnings()))
        check("nobody can be written to: no bell either, exactly as before", tap.bells == [], str(tap.bells))
        check("nobody can be written to: nothing blew up", tap.errors() == [], str(tap.errors()))

    # 3e. The raiser has no address when it is fully approved: nobody to tell, said in the log, line not mailed.
    world = World(no_address=("am",))
    approval = world.approval(["Founder"])
    with tapped() as tap:
        ApprovalService.decide(approval.id, True, None, as_user(world, "founder"), world.db)
        check("raiser has no address: the founder and line are not mailed instead", tap.mails == [], str(tap.mails))
        check("raiser has no address: said in the log", any("No email or in-app notification sent for approval" in w for w in tap.warnings()), str(tap.warnings()))
        check("raiser has no address: no bell either, exactly as before", tap.bells == [], str(tap.bells))

    # 3f. A founder step with the founder reachable goes to the founder, not to the super admin.
    world = World()
    approval = world.approval(["Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("founder's own step: letter to the founder alone", world.keys_for_addresses(tap.addressed()) == {"founder"}, str(tap.addressed()))

    # 3g. The founder has no address on their own step: the super admin, who stands in for them.
    world = World(no_address=("founder",))
    approval = world.approval(["Founder"])
    with tapped() as tap:
        ApprovalService._announce(approval, world.db, event="raised")
        check("founder has no address on their step: the super admin is written to", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))


# ----------------------------------------------------------------------
# Fulfilment letters
# ----------------------------------------------------------------------
#: Every fulfilment letter opens as it always has, with the salesperson's name,
#: whoever it is now addressed to.
OWNER_GREETING = "Dear Amit Verma,"

#: stage the order has just reached -> who is written to.
EXPECTED_STAGE_RECIPIENTS = {
    SalesOrderStatus.CONFIRMED: ({"coordinator"}, OWNER_GREETING),
    SalesOrderStatus.ADVANCE_ACCEPTED: ({"coordinator"}, OWNER_GREETING),
    SalesOrderStatus.PAYMENT_VERIFIED: ({"production"}, OWNER_GREETING),
    SalesOrderStatus.PROCUREMENT: ({"production"}, OWNER_GREETING),
    SalesOrderStatus.READY: ({"logistics"}, OWNER_GREETING),
    SalesOrderStatus.DISPATCHED: ({"logistics"}, OWNER_GREETING),
    SalesOrderStatus.OUT_FOR_DELIVERY: ({"logistics"}, OWNER_GREETING),
    # Accounts has two people; both can act, both are told.
    SalesOrderStatus.INSTALLED: ({"accounts", "accounts2"}, OWNER_GREETING),
    # Nobody's desk: the salesperson's own.
    SalesOrderStatus.DELIVERED: ({"am"}, OWNER_GREETING),
    SalesOrderStatus.COMPLETED: ({"am"}, OWNER_GREETING),
    SalesOrderStatus.ON_HOLD: ({"am"}, OWNER_GREETING),
    SalesOrderStatus.CANCELLED: ({"am"}, OWNER_GREETING),
}


def fulfilment_stage_letters() -> None:
    banner("4. Each fulfilment stage is written to the desk it lands on, or the owner - not the line")

    world = World()

    check(
        "every stage that is mailed is covered by this test",
        set(EXPECTED_STAGE_RECIPIENTS) == set(fulfilment_notice.STAGE_NOTE),
        str(set(fulfilment_notice.STAGE_NOTE) ^ set(EXPECTED_STAGE_RECIPIENTS)),
    )

    for stage, (expected, greeting) in EXPECTED_STAGE_RECIPIENTS.items():
        with tapped() as tap:
            fulfilment_notice.announce_stage(
                world.order(stage), world.db, previous="SOMETHING_ELSE", actor_name="Test Actor"
            )

            sent = tap.last_mail()
            got = world.keys_for_addresses(tap.addressed(sent))
            line = stage.replace("_", " ").title()

            check(f"{line}: written to exactly {sorted(expected)}", got == expected, str(sorted(got)))
            check(
                f"{line}: the founder and the managers are not written to",
                not ({"founder", "ceo", "avp", "zonal"} - expected) & got,
                str(sorted(got)),
            )
            check(f"{line}: opens '{greeting}'", sent is not None and greeting in sent["text"])

            line_bell = world.keys_of(tap.bells[0]["ids"])
            check(f"{line}: the bell still tells the owner and the whole line", line_bell == {"am", *LINE_ABOVE}, str(sorted(line_bell)))
            check(f"{line}: nothing went wrong behind the scenes", tap.errors() == [], str(tap.errors()))

    with tapped() as tap:
        fulfilment_notice.announce_stage(
            world.order(SalesOrderStatus.CONFIRMED), world.db, previous=SalesOrderStatus.CONFIRMED
        )
        check("no change of stage: no letter", tap.mails == [])

    with tapped() as tap:
        fulfilment_notice.announce_stage(
            world.order(SalesOrderStatus.ORDER_PROCESSED), world.db, previous=SalesOrderStatus.ADVANCE_ACCEPTED
        )
        check("order processed is left to announce_processing: no letter here", tap.mails == [])

    check(
        "the desks this test expects are the desks the app defines",
        all(
            {PEOPLE[k][2][0] for k in EXPECTED_STAGE_RECIPIENTS[stage][0]} == {DESKS[stage].role}
            for stage in EXPECTED_STAGE_RECIPIENTS
            if stage in DESKS
        ),
    )


def stage_letters_and_the_shelf() -> None:
    banner("4b. The shelf figures in a stage letter go to the desks that work from the shelf, not to the owner")

    world = World()
    moved = [{"direction": "OUT", "product": "Shelf Probe Panel", "quantity": 2.0, "stock_before": 4721.0, "stock_after": 4719.0}]
    returned = [{"direction": "IN", "product": "Shelf Probe Panel", "quantity": 2.0, "stock_before": 4719.0, "stock_after": 4721.0}]

    def letter(stage, lines):
        with tapped() as tap:
            fulfilment_notice.announce_stage(
                world.order(stage), world.db, previous="SOMETHING_ELSE", actor_name="Test Actor", stock_moved=lines
            )
            return (tap.last_mail() or {}).get("text") or ""

    for stage in (SalesOrderStatus.PROCUREMENT, SalesOrderStatus.READY, SalesOrderStatus.DISPATCHED):
        check(f"{stage.replace('_', ' ').title()} goes to a desk that works from the shelf: it says what was issued and what is left",
              "left in stock" in letter(stage, moved) and "4719" in letter(stage, moved))

    for stage in (SalesOrderStatus.ON_HOLD, SalesOrderStatus.CANCELLED):
        text = letter(stage, returned)
        check(f"{stage.replace('_', ' ').title()} goes back to whoever raised the order: no shelf figure, however much was returned",
              "left in stock" not in text and "4721" not in text and "Shelf Probe Panel" not in text, text[:200])

    for stage in (SalesOrderStatus.CONFIRMED, SalesOrderStatus.ADVANCE_ACCEPTED, SalesOrderStatus.DELIVERED, SalesOrderStatus.INSTALLED):
        check(f"{stage.replace('_', ' ').title()} goes to the coordinator, the owner or accounts: no shelf figure",
              "left in stock" not in letter(stage, moved))

    check("the letter still goes out and still says where the order is", "Fulfilment" in letter(SalesOrderStatus.CANCELLED, returned))


def fulfilment_fallbacks() -> None:
    banner("5. A desk nobody can be written to on still reaches someone who can act")

    # 5a. Nobody staffs logistics: the existing fall back to the super admin, written to alone.
    world = World(absent=("logistics",))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.READY), world.db, previous="X")
        check("no logistics desk at all: the super admin alone", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))
        check("no logistics desk at all: not the founder", mail("founder") not in tap.addressed())

    # 5b. The desk has people but none with an address.
    world = World(no_address=("production",))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.PAYMENT_VERIFIED), world.db, previous="X")
        check("production has no address: the super admin alone", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))
        check("production has no address: not the founder or the owner", not {mail("founder"), mail("am")} & set(tap.addressed()))

    # 5c. One of two accounts people has no address: the other is still told, and only them.
    world = World(no_address=("accounts2",))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.INSTALLED), world.db, previous="X")
        check("one accounts person has no address: the other is told alone", world.keys_for_addresses(tap.addressed()) == {"accounts"}, str(tap.addressed()))

    # 5d. Nobody on the desk and no super admin address: no letter, in the log, bell rung.
    world = World(no_address=("logistics", "admin"))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.READY), world.db, previous="X")
        check("nobody to write to: no letter - and certainly not to the founder", tap.mails == [], str(tap.mails))
        check("nobody to write to: said in the log", any("No email sent" in w for w in tap.warnings()), str(tap.warnings()))
        check("nobody to write to: the bell still rang", len(tap.bells) >= 1)
        check("nobody to write to: nothing blew up", tap.errors() == [], str(tap.errors()))

    # 5e. An order on hold whose owner has no address: the nearest manager who has one, not the whole line.
    world = World(no_address=("am",))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.ON_HOLD), world.db, previous="X")
        check("on hold, owner has no address: the nearest manager alone", world.keys_for_addresses(tap.addressed()) == {"zonal"}, str(tap.addressed()))
        check("on hold, owner has no address: the wording is unchanged, still the owner's name", OWNER_GREETING in tap.last_mail()["text"])

    # 5f. Owner and every manager short of the founder have no address: the next up the line, still alone.
    world = World(no_address=("am", "zonal", "avp", "ceo"))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.CANCELLED), world.db, previous="X")
        check("cancelled, line below the founder unreachable: the founder, alone, as the nearest who can be written to", world.keys_for_addresses(tap.addressed()) == {"founder"}, str(tap.addressed()))

    # 5g. Nobody in the owner's line has an address.
    world = World(no_address=("am", "zonal", "avp", "ceo", "founder"))
    with tapped() as tap:
        fulfilment_notice.announce_stage(world.order(SalesOrderStatus.CANCELLED), world.db, previous="X")
        check("nobody in the owner's line has an address: no letter", tap.mails == [], str(tap.mails))
        check("nobody in the owner's line has an address: said in the log", any("No email sent" in w for w in tap.warnings()), str(tap.warnings()))


def processing_letter() -> None:
    banner("6. 'Ready to process' goes to the accounts desk and nobody else")

    invoice = SimpleNamespace(id=3, pi_number="PI-TEST-3", advance_percent=40.0, payment_terms="40% advance")

    world = World()
    with tapped() as tap:
        fulfilment_notice.announce_processing(
            world.order(SalesOrderStatus.ORDER_PROCESSED), invoice, world.db, "Test Actor"
        )
        sent = tap.last_mail()
        check("processing: written to both accounts people", world.keys_for_addresses(tap.addressed(sent)) == {"accounts", "accounts2"}, str(tap.addressed(sent)))
        check("processing: not the owner, managers or founder", not {mail(k) for k in ["am", *LINE_ABOVE]} & set(tap.addressed(sent)))
        check("processing: opens 'Dear Accounts,' as before", "Dear Accounts," in sent["text"])
        check("processing: same subject as before", sent["subject"] == "Sales order SO-TEST-7 is ready to process", sent["subject"])
        check("processing: the bell still tells accounts, the owner and the line", world.keys_of(tap.bells[-1]["ids"]) == {"accounts", "accounts2", "am", *LINE_ABOVE}, str(world.keys_of(tap.bells[-1]["ids"])))
        check("processing: nothing went wrong behind the scenes", tap.errors() == [], str(tap.errors()))

    world = World(absent=("accounts", "accounts2"))
    with tapped() as tap:
        fulfilment_notice.announce_processing(
            world.order(SalesOrderStatus.ORDER_PROCESSED), invoice, world.db, "Test Actor"
        )
        check("no accounts desk: the super admin alone, not the line", world.keys_for_addresses(tap.addressed()) == {"admin"}, str(tap.addressed()))

    world = World(absent=("accounts", "accounts2"), no_address=("admin",))
    with tapped() as tap:
        fulfilment_notice.announce_processing(
            world.order(SalesOrderStatus.ORDER_PROCESSED), invoice, world.db, "Test Actor"
        )
        check("no accounts desk and no super admin address: no letter", tap.mails == [], str(tap.mails))
        check("no accounts desk and no super admin address: said in the log", any("No email sent" in w for w in tap.warnings()), str(tap.warnings()))


def main() -> int:
    approval_walks_the_chain()
    rejection_goes_to_the_raiser_only()
    approval_fallbacks()
    fulfilment_stage_letters()
    stage_letters_and_the_shelf()
    fulfilment_fallbacks()
    processing_letter()

    print()

    if FAILURES:
        print(f"{len(FAILURES)} check(s) FAILED:")
        for name in FAILURES:
            print(f"  - {name}")
        return 1

    print("All recipient checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
