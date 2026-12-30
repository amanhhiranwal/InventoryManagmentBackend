"""Who has to approve a sales order, and in what order.

Approval happens on the sales order. A proposal is a price put in front of
a customer to see what they say; the order is the commitment, and that is
where the money is actually given away. Quoting used to need the CEO's
signature whatever the figure, which put a senior approval in front of
every conversation and none in front of the commitment.

**Who signs follows from the advance payment in the order's payment
terms, and from nothing else.** Whatever the customer type, however deep
the discount, and whether or not a line is sold above its list price:

  * an advance of more than 0% - one list of approvers, in order. Out of
    the box: the AVP, then the CEO. The Founder is not asked;
  * no advance (0%) - another. Out of the box: the Founder, directly.

Both lists are set on Masters > Sales Order Approval by whoever holds the
sales_approval.manage permission (see approval_rules_service), and kept in
a setting, so the code only holds the starting point. A change applies to
orders sent up afterwards: one already in approval keeps the steps it was
given.

A rejection anywhere ends it. The levels below the person who raised the
order are theirs already, so an AVP's own order goes to the CEO alone and a
CEO's own order, with an advance, needs nobody above it.

This replaced a rule that read the customer type (every type but End
Customer went to the Founder alone) and the discount (the AVP carried the
first 10%, the CEO the next 10%, the Founder anything past that, and a line
sold above its list price went up the whole ladder). The old discount
bands setting is still readable (GET /approvals/matrix) but nothing reads it
to route an order, and there is no longer a way to change it.

Which price list a document is written against still follows from the
customer type - an End Customer is quoted ECP, and everybody else is bought
through at DTP - but that is about the price, not about who signs.

These names are levels, not people. Who actually signs is read off the
raiser's own reporting line - their L1, then L2, then L3 - so two area
managers under different AVPs send their orders to different desks. That
resolution lives in approval_service; this module decides how far up the
line an order has to climb.
"""

import json
import logging

from app.core.payment_terms import DEFAULT_ADVANCE_PERCENT


class PriceType:
    #: End Customer Price - what a customer is quoted, and what a discount
    #: comes off.
    ECP = "ECP"
    #: Dealer Transfer Price. A fixed figure, not a negotiation. It decides
    #: which price list a document is written against; it no longer decides
    #: who signs the order (that follows the advance payment).
    DP = "DP"

    ALL = [ECP, DP]


#: The one customer type that buys at end customer price. Everybody else -
#: dealers, distributors, OEMs, corporates - is bought through at the
#: transfer price, so the list is stated the other way round: this is the
#: exception and DTP is the rule.
END_CUSTOMER_TYPES = ("end customer", "end-customer", "endcustomer")


def price_type_for(customer_type: str | None) -> str:
    """Which price list a document is written against.

    Decided by who is buying rather than chosen on a form. It used to be a
    dropdown beside the discount, which asked the salesperson a question
    the customer record already answers - and let a dealer be quoted at end
    customer price by picking the wrong entry.

    An unknown or missing type is treated as an end customer: quoting the
    higher price by mistake is a conversation, quoting the transfer price
    by mistake is a loss.
    """

    name = str(customer_type or "").strip().lower()

    if not name:
        return PriceType.ECP

    return PriceType.ECP if name in END_CUSTOMER_TYPES else PriceType.DP


#: The founder, in role terms. Super admins hold this authority implicitly;
#: this is the label shown on an approval step.
FOUNDER = "Founder"

#: The levels in order of seniority. A person stands on the highest rung
#: they hold, and everything at or below it is theirs already.
SIGNING_LADDER = ["AVP", "CEO", FOUNDER]

#: Who signs a sales order that asks the customer for an advance, and one
#: that asks for none, before anybody sets them on Masters.
APPROVERS_WITH_ADVANCE = ["AVP", "CEO"]
APPROVERS_WITHOUT_ADVANCE = [FOUNDER]

#: Where the two lists are kept, as {"with_advance": [...], "without_advance": [...]}.
APPROVAL_RULES_SETTING = "sales_order_approval_rules"

#: More than this is a mistake rather than a policy.
MAX_APPROVERS = 6

logger = logging.getLogger(__name__)


def effective_advance(advance_percent) -> float:
    """The advance an order asks for, as a percentage.

    An order that does not say is on the standard split, as everywhere else
    in the app (the proforma invoice, the accounts desk), so a missing
    figure is never read as "no advance" - that would send the order to the
    Founder for a reason nobody gave.
    """

    if advance_percent is None:
        return DEFAULT_ADVANCE_PERCENT

    return float(advance_percent)


def ladder_order_problem(steps: list[str]) -> str | None:
    """Why a list of approvers is out of order, or None if it is fine.

    The AVP, the CEO and the Founder are asked in that order, wherever they
    sit in a list: the order of a list is its seniority, and a person who
    holds one of them is taken off everything at or below it. Written the
    other way round (the CEO before the AVP), an AVP's own order would skip
    the CEO as well - nobody is above them on the ladder - and need nobody.
    Roles that are not on the ladder go where the business wants them.
    """

    on_ladder = [role for role in steps if role in SIGNING_LADDER]

    if on_ladder != sorted(on_ladder, key=SIGNING_LADDER.index):
        return f"{', '.join(SIGNING_LADDER)} have to be listed in that order."

    return None


def read_approval_rules(db=None) -> tuple[dict[str, list[str]], str | None]:
    """The two lists of approvers as they stand, and why the stored value was
    not used if it was not.

    Read from the setting a Masters screen writes. With no database, or no
    setting yet, the starting point in the code stands and there is nothing
    to say. A stored value that cannot be read is not a reason to stop taking
    orders, but it is not swallowed either: the starting point stands, and
    the reason comes back to be logged and shown.
    """

    defaults = {
        "with_advance": list(APPROVERS_WITH_ADVANCE),
        "without_advance": list(APPROVERS_WITHOUT_ADVANCE),
    }

    if db is None:
        return defaults, None

    from app.models.app_setting import AppSetting

    row = db.query(AppSetting).filter(AppSetting.key == APPROVAL_RULES_SETTING).first()

    if row is None or not (row.value or "").strip():
        return defaults, None

    try:
        stored = json.loads(row.value)
        found = {}

        for key in defaults:
            steps = stored[key]

            if (
                not isinstance(steps, list)
                or not steps
                or not all(isinstance(step, str) and step.strip() for step in steps)
            ):
                raise ValueError(f"{key} is not a list of roles")

            found[key] = [step.strip() for step in steps]

            if ladder_order_problem(found[key]):
                raise ValueError(f"{key}: {ladder_order_problem(found[key])}")

        return found, None
    except (ValueError, KeyError, TypeError) as error:
        return defaults, f"The saved lists could not be read ({error}). The standard ones are being used until these are saved."


def approval_rules(db=None) -> dict[str, list[str]]:
    """The two lists of approvers as they stand: ``with_advance`` and
    ``without_advance``, each in the order they sign. An unreadable stored
    value is logged here, on every read, and the standard lists stand."""

    rules, problem = read_approval_rules(db)

    if problem:
        logger.error("The sales order approval rules setting is not readable: %s", problem)

    return rules


def approvers_for_advance(advance_percent, db=None) -> list[str]:
    """The signatures a sales order needs, before anyone is taken off the list
    for having raised it themselves."""

    rules = approval_rules(db)

    if effective_advance(advance_percent) > 0:
        return rules["with_advance"]

    return rules["without_advance"]

#: Where the bands start before anyone has set them on the Masters screen.
#: The last has no bound - past the CEO's ceiling only the founder can sign.
DEFAULT_DISCOUNT_BANDS: list[tuple[float | None, str]] = [
    (10.0, "AVP"),
    (20.0, "CEO"),
    (None, FOUNDER),
]

#: Kept for anything still importing the old name.
DISCOUNT_BANDS = DEFAULT_DISCOUNT_BANDS


def bands(db=None) -> list[tuple[float | None, str]]:
    """The bands in force, as a super admin has set them.

    Read from the Quotation Approval screen, falling back to the defaults
    above, so the ceilings can be changed without a deployment. A bad or
    missing setting falls back rather than refusing to price anything.
    """

    if db is None:
        return DEFAULT_DISCOUNT_BANDS

    try:
        import json

        from app.models.app_setting import AppSetting

        row = (
            db.query(AppSetting)
            .filter(AppSetting.key == "discount_bands")
            .first()
        )

        if row is None or not (row.value or "").strip():
            return DEFAULT_DISCOUNT_BANDS

        stored = json.loads(row.value)
        parsed: list[tuple[float | None, str]] = []

        for entry in stored:
            role = str(entry.get("role") or "").strip()
            bound = entry.get("to_percent")

            if not role:
                continue

            parsed.append((None if bound is None else float(bound), role))

        return parsed or DEFAULT_DISCOUNT_BANDS
    except Exception:  # pragma: no cover - never block on a bad setting
        return DEFAULT_DISCOUNT_BANDS

#: Roles that can apply a discount but never approve their own band.
APPLIES_ONLY = ("Area Manager", "Zonal Head")


def discount_ceiling(role_name: str, db=None) -> float | None:
    """The most this role can approve on its own, as a percentage.

    ``None`` means no ceiling - the founder signs any figure. It is not
    ``inf``, because this travels out as JSON.
    """

    for bound, role in bands(db):
        if role == role_name:
            return bound

    return 0.0


#: Proposals are no longer signed off. Kept as None so anything still
#: asking gets a clear "nobody" rather than an AttributeError.
MANDATORY_FOR_QUOTATION = None


def chain_for_raiser(
    price_type: str,
    discount_percent: float,
    raiser_roles: set[str] | None = None,
    is_super_admin: bool = False,
    db=None,
    document_type: str | None = None,
    above_list_price: bool = False,
    advance_percent: float | None = None,
) -> list[str]:
    """Who must approve an order *this person* has raised.

    Decided by the advance payment in the order's payment terms alone: more
    than 0% goes to the AVP, then the CEO; no advance goes to the Founder.
    ``price_type``, ``discount_percent`` and ``above_list_price`` are still
    accepted - callers pass what they know - but they no longer route
    anything: not the customer type, not how deep the discount is, not a
    line sold above its list price.

    Whoever raised the order is taken off the list for what they already
    own. The signatures are a ladder, AVP then CEO then Founder, and a
    person stands on the highest rung they hold: an Area Manager's or a
    Zonal Head's order goes to everyone it names, an AVP's to the CEO
    alone, and the CEO's own order - which with an advance names nobody
    above them - needs nobody. Asking anyway sent an AVP's own order to
    every AVP in the business, the raiser included.

    The Founder's own order has nobody above it, and a super admin stands
    outside the sales line entirely - they set the rules - so neither is
    asked.

    ``advance_percent`` of None is the standard split (see
    effective_advance), not "no advance".
    """

    from app.models.approval import ApprovalDocument

    if document_type == ApprovalDocument.QUOTATION:
        # A proposal is not a commitment. Nothing to sign.
        return []

    if is_super_admin:
        return []

    held = set(raiser_roles or ())

    # The Founder is the top of the business: nobody is above their order.
    if FOUNDER in held:
        return []

    required = approvers_for_advance(advance_percent, db)

    # The highest rung of the usual ladder the raiser stands on, and the last
    # step of this list they hold themselves (a role set on Masters need not
    # be on the ladder). Everything at or below either is theirs already.
    standing = max(
        (index for index, role in enumerate(SIGNING_LADDER) if role in held),
        default=-1,
    )
    owned_to = max(
        (index for index, role in enumerate(required) if role in held),
        default=-1,
    )

    return [
        role
        for index, role in enumerate(required)
        if index > owned_to
        and not (role in SIGNING_LADDER and SIGNING_LADDER.index(role) <= standing)
    ]


def approval_chain(
    price_type: str,
    discount_percent: float,
    db=None,
    document_type: str | None = None,
    advance_percent: float | None = None,
) -> list[str]:
    """The levels that must approve, senior-most last.

    The general question - who would sign this order - before anyone is
    taken off the list for having raised it. An empty list means nothing
    needs approving, which is the answer for every proposal: a price shown
    to a customer is a conversation, and the commitment it may turn into is
    the sales order. That is where the signatures are.

    ``price_type`` and ``discount_percent`` are kept so existing callers
    keep working; only ``advance_percent`` decides the answer.

    ``document_type`` is "QUOTATION" for a proposal. It is optional so the
    preview endpoint and anything asking a general "who would sign this?"
    question still work without it.
    """

    from app.models.approval import ApprovalDocument

    if document_type == ApprovalDocument.QUOTATION:
        # A proposal is not a commitment. Nothing to sign.
        return []

    return approvers_for_advance(advance_percent, db)


def describe_chain(
    price_type: str,
    discount_percent: float,
    db=None,
    document_type: str | None = None,
    chain: list[str] | None = None,
    raiser: str | None = None,
    above_list_price: bool = False,
    advance_percent: float | None = None,
    by_advance: bool = True,
) -> str:
    """One line explaining why these approvals are needed.

    Written from the reason rather than read off the finished chain: the
    sentence has to say what actually triggered it, or somebody reading
    the screen stops trusting the rest of it.

    ``chain`` is the chain the asker would actually raise - who signs
    depends on who is asking, and an order whose signatures are all the
    raiser's own needs nobody. Left out, the question is answered in
    general.

    ``raiser`` names whose authority is being talked about. Describing a
    request somebody else raised, "your own authority" means the reader's,
    which is not whose it is.

    ``by_advance`` is False for an approval raised under the old
    customer-type and discount rule, which keeps the steps it was raised
    with and is described as it was: saying it went where it did because of
    an advance would be untrue of it. An approval raised since records the
    advance it was raised on, and is described by it - however the lists
    have been changed on Masters since.
    """

    from app.models.approval import ApprovalDocument

    if document_type == ApprovalDocument.QUOTATION:
        return (
            "Proposals are not signed off. The approval is on the sales "
            "order, which is where the price is committed to."
        )

    if chain is None:
        chain = approval_chain(
            price_type, discount_percent, db, document_type, advance_percent
        )

    if by_advance:
        return _describe_advance_chain(chain, advance_percent, raiser)

    return _describe_legacy_chain(
        price_type, discount_percent, chain, raiser, above_list_price
    )


def _describe_advance_chain(chain: list[str], advance_percent, raiser: str | None) -> str:
    """Why an order goes where the advance sends it."""

    advance = effective_advance(advance_percent)
    whose = f"{raiser}'s own authority" if raiser else "your own authority"

    if advance > 0:
        reason = f"A {round(advance, 2):g}% advance is payable"
    else:
        reason = "No advance is payable"

    if not chain:
        return f"{reason}, which is within {whose}, so this needs no approval."

    return f"{reason}, so this goes to the {', then the '.join(chain)}."


def _describe_legacy_chain(
    price_type: str,
    discount_percent: float,
    chain: list[str],
    raiser: str | None,
    above_list_price: bool,
) -> str:
    """The sentence for an approval raised under the customer-type and
    discount rule, kept word for word so those approvals read as they did."""

    discount = max(0.0, float(discount_percent or 0))

    # The reason follows the chain: dealer price was settled before the lines
    # were looked at, so it is the reason whether or not a line was marked
    # up. The one exception is a chain raised before that, which still has
    # rungs below the founder on it and is described as the marked-up
    # order it was.
    if price_type == PriceType.DP and (
        not above_list_price or set(chain) <= {FOUNDER}
    ):
        return (
            "Dealer orders are the founder's call, whatever the discount."
            if chain
            else "Dealer price is yours to set, so this needs no approval."
        )

    if above_list_price:
        if not chain:
            return "A line is sold above its list price, and nobody is above you to approve it."

        senior = [role for role in chain if role != FOUNDER]

        if not senior:
            return f"A line is sold above its list price, so this goes to the {FOUNDER}."

        return (
            "A line is sold above its list price, so it goes to the "
            f"{', then the '.join(senior)}, and then the {FOUNDER} commits the order."
        )

    whose = f"{raiser}'s own authority" if raiser else "your own authority"

    if not chain:
        return (
            f"{discount:g}% is within {whose}, so this needs no approval."
            if discount
            else "No discount, so this needs no approval."
        )

    bands_part = [role for role in chain if role != FOUNDER]

    if not bands_part:
        return (
            f"{discount:g}% is past {whose}, so this goes to the {FOUNDER}."
            if discount
            else f"This goes to the {FOUNDER} to commit."
        )

    # Named from the chain rather than from a band comparison. The chain
    # is everyone above the asker, so the first role in it is not
    # necessarily the one whose ceiling was passed - saying "8% is past
    # the AVP's 10%" about an Area Manager's 8% was a sentence that was
    # simply untrue, on the screen that is meant to explain the rule.
    climbing = ", then the ".join(bands_part)

    return (
        f"{discount:g}% is past {whose}, so it goes to the {climbing}, "
        f"and then the {FOUNDER} commits the order."
    )
