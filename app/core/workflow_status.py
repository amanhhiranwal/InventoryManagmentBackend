"""Canonical CRM workflow statuses and their allowed transitions.

This module is the single source of truth for every status value used by the
sales workflow. Backend, database and API responses all use these exact
values; the frontend is free to render different display labels, but the
persisted value must always be one of the constants defined here.

Entities marked "defined, not yet wired" have their canonical values recorded
here so the vocabulary stays in one place, but no model consumes them yet.
"""


def _terminal() -> set[str]:
    return set()


# ---------------------------------------------------------------------------
# Lead
# ---------------------------------------------------------------------------
class LeadStatus:
    #: Written down but not finished. A draft is nobody's to work yet: it
    #: does not count towards the pipeline and the sales team is not
    #: expected to act on it. It exists so a half-filled form survives
    #: being closed, and so the person who started it can find it again.
    DRAFT = "DRAFT"
    NEW = "NEW"
    CONTACTED = "CONTACTED"
    QUALIFIED = "QUALIFIED"
    CONVERTED = "CONVERTED"
    LOST = "LOST"

    ALL = [DRAFT, NEW, CONTACTED, QUALIFIED, CONVERTED, LOST]


#: The order a lead walks, before it is converted or lost. A draft is not
#: on it: it is what comes before a lead is a lead.
LEAD_PIPELINE = [LeadStatus.NEW, LeadStatus.CONTACTED, LeadStatus.QUALIFIED]


def _lead_forward_from(status: str) -> set[str]:
    """Every status ahead of this one, plus the two ways a lead can end.

    A lead does not always walk a step at a time. Somebody who arrives
    already knowing what they want is qualified on the first call, and
    making the salesperson mark them Contacted first - and log a note to
    do it - records a conversation that never happened.

    So any status ahead may be picked, the same rule opportunities follow.
    Going back is not allowed: the history would stop meaning anything.

    CONVERTED is listed as reachable because the conversion endpoint
    validates against this map, but neither the progress endpoint nor the
    activity log will set it: both refuse it by name, because a lead
    marked converted with no opportunity behind it is a dead end.
    """

    ahead = LEAD_PIPELINE[LEAD_PIPELINE.index(status) + 1:]
    return {*ahead, LeadStatus.CONVERTED, LeadStatus.LOST}


LEAD_TRANSITIONS: dict[str, set[str]] = {
    # Finishing a draft makes it a lead; abandoning it marks it lost. It
    # cannot skip ahead - a draft has not been contacted or qualified,
    # because nobody has worked it yet.
    LeadStatus.DRAFT: {LeadStatus.NEW, LeadStatus.LOST},
    **{status: _lead_forward_from(status) for status in LEAD_PIPELINE},
    LeadStatus.CONVERTED: _terminal(),
    LeadStatus.LOST: _terminal(),
}


# ---------------------------------------------------------------------------
# Opportunity
# ---------------------------------------------------------------------------
class OpportunityStatus:
    QUALIFICATION = "QUALIFICATION"
    REQUIREMENT = "REQUIREMENT"
    DEMO = "DEMO"
    PROPOSAL = "PROPOSAL"
    NEGOTIATION = "NEGOTIATION"
    WON = "WON"
    LOST = "LOST"

    ALL = [
        QUALIFICATION,
        REQUIREMENT,
        DEMO,
        PROPOSAL,
        NEGOTIATION,
        WON,
        LOST,
    ]

    #: Ordered pipeline stages, excluding the terminal outcomes.
    PIPELINE = [QUALIFICATION, REQUIREMENT, DEMO, PROPOSAL, NEGOTIATION]


def _forward_from(stage: str) -> set[str]:
    """Every stage ahead of this one, plus the two ways a deal can end.

    A deal does not always walk the pipeline a step at a time - a customer
    who has already seen the product goes straight to Proposal - so any
    later stage may be picked. Going back is not allowed: the history would
    stop meaning anything.
    """

    ahead = OpportunityStatus.PIPELINE[OpportunityStatus.PIPELINE.index(stage) + 1:]
    return {*ahead, OpportunityStatus.WON, OpportunityStatus.LOST}


OPPORTUNITY_TRANSITIONS: dict[str, set[str]] = {
    **{stage: _forward_from(stage) for stage in OpportunityStatus.PIPELINE},
    OpportunityStatus.WON: _terminal(),
    OpportunityStatus.LOST: _terminal(),
}


# ---------------------------------------------------------------------------
# Sales Order
# ---------------------------------------------------------------------------
class SalesOrderStatus:
    DRAFT = "DRAFT"
    CONFIRMED = "CONFIRMED"
    ON_HOLD = "ON_HOLD"
    #: Kept from before the fulfilment chain existed: orders raised then
    #: still carry it, and it sits where DISPATCHED now does.
    RELEASED = "RELEASED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"

    #: Waiting on the discount approval chain (AVP, then the CEO, then the
    #: founder) before anything is committed to it.
    PENDING_APPROVAL = "PENDING_APPROVAL"
    #: The business coordinator has checked the advance against the
    #: payment terms and accepted it. The order can now be processed.
    ADVANCE_ACCEPTED = "ADVANCE_ACCEPTED"
    #: Processed by the business coordinator and with accounts to verify.
    ORDER_PROCESSED = "ORDER_PROCESSED"
    #: Accounts have seen the money against the proforma invoice.
    PAYMENT_VERIFIED = "PAYMENT_VERIFIED"
    #: With inventory: either picked from stock or on order.
    PROCUREMENT = "PROCUREMENT"
    #: Stock is in hand and the order can go out.
    READY = "READY"
    #: Accounts have raised the tax invoice (and the e-way bill, above
    #: Rs 50,000). Logistics now dispatch it.
    INVOICED = "INVOICED"
    DISPATCHED = "DISPATCHED"
    #: With the courier on the last leg to the client.
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    INSTALLED = "INSTALLED"

    ALL = [
        DRAFT, PENDING_APPROVAL, CONFIRMED, ADVANCE_ACCEPTED, ORDER_PROCESSED,
        PAYMENT_VERIFIED, PROCUREMENT, READY, INVOICED, DISPATCHED, OUT_FOR_DELIVERY,
        RELEASED, DELIVERED, INSTALLED, COMPLETED, ON_HOLD, CANCELLED,
    ]

    #: The fulfilment chain in order, for a progress strip. CONFIRMED is
    #: what "approved" means here - the approvals are held separately, on
    #: sales_approval.
    PIPELINE = [
        DRAFT, PENDING_APPROVAL, CONFIRMED, ADVANCE_ACCEPTED, ORDER_PROCESSED,
        PAYMENT_VERIFIED, PROCUREMENT, READY, INVOICED, DISPATCHED, OUT_FOR_DELIVERY,
        DELIVERED, INSTALLED, COMPLETED,
    ]


def _onward(stage: str) -> set[str]:
    """The next stage along, plus the two ways an order can stop."""

    index = SalesOrderStatus.PIPELINE.index(stage)
    following = SalesOrderStatus.PIPELINE[index + 1:index + 2]

    return {*following, SalesOrderStatus.ON_HOLD, SalesOrderStatus.CANCELLED}


SALES_ORDER_TRANSITIONS: dict[str, set[str]] = {
    **{
        stage: _onward(stage)
        for stage in SalesOrderStatus.PIPELINE
        if stage != SalesOrderStatus.COMPLETED
    },
    # A draft can also be confirmed outright, for an order that needs no
    # approval at all.
    SalesOrderStatus.DRAFT: {
        SalesOrderStatus.PENDING_APPROVAL,
        SalesOrderStatus.CONFIRMED,
        SalesOrderStatus.CANCELLED,
    },
    # Approval either clears the order or sends it back to be reworked.
    SalesOrderStatus.PENDING_APPROVAL: {
        SalesOrderStatus.CONFIRMED,
        SalesOrderStatus.DRAFT,
        SalesOrderStatus.CANCELLED,
    },
    # Released is the old name for dispatched, so it carries on the same way.
    SalesOrderStatus.RELEASED: {
        SalesOrderStatus.DELIVERED,
        SalesOrderStatus.COMPLETED,
        SalesOrderStatus.ON_HOLD,
        SalesOrderStatus.CANCELLED,
    },
    # A held order resumes into any stage it had already reached.
    SalesOrderStatus.ON_HOLD: {
        *SalesOrderStatus.PIPELINE,
        SalesOrderStatus.RELEASED,
        SalesOrderStatus.CANCELLED,
    },
    SalesOrderStatus.COMPLETED: _terminal(),
    SalesOrderStatus.CANCELLED: _terminal(),
}


# ---------------------------------------------------------------------------
# Quotation
# ---------------------------------------------------------------------------
class QuotationStatus:
    DRAFT = "DRAFT"
    #: Carrying a discount and waiting on the approval chain.
    PENDING_APPROVAL = "PENDING_APPROVAL"
    SENT = "SENT"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"

    ALL = [DRAFT, PENDING_APPROVAL, SENT, ACCEPTED, REJECTED, EXPIRED]


# A proposal has two states anybody sets by hand - it is a draft, or it
# has been sent - and one that happens to it: it expires when its
# validity date passes.
#
# Accepted and Rejected were on this map and offered from the row menu,
# which asked a salesperson to keep a second record of something the
# system already knows. Nothing is held for approval either: a proposal
# is a price put in front of a customer to see what they say, and the
# signature the business asks for is on the sales order. What says a
# customer agreed is that a sales order exists.
#
# All four constants stay on the enum so proposals raised under the old
# flow still read back, and both are still terminal; nothing moves to
# them now.
QUOTATION_TRANSITIONS: dict[str, set[str]] = {
    QuotationStatus.DRAFT: {
        QuotationStatus.SENT,
        QuotationStatus.EXPIRED,
    },
    QuotationStatus.PENDING_APPROVAL: {
        QuotationStatus.SENT,
        QuotationStatus.DRAFT,
        QuotationStatus.EXPIRED,
    },
    # Sitting with the client, it can only lapse.
    QuotationStatus.SENT: {
        QuotationStatus.EXPIRED,
    },
    QuotationStatus.ACCEPTED: {QuotationStatus.EXPIRED},
    QuotationStatus.REJECTED: _terminal(),
    # An expired quotation is superseded by a new revision rather than
    # being revived in place.
    QuotationStatus.EXPIRED: _terminal(),
}


# ---------------------------------------------------------------------------
# Downstream workflow entities - defined, not yet wired to a model.
# ---------------------------------------------------------------------------


class CustomerPOStatus:
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    RECEIVED = "RECEIVED"
    UNDER_VERIFICATION = "UNDER_VERIFICATION"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"

    ALL = [
        NOT_REQUIRED,
        PENDING,
        RECEIVED,
        UNDER_VERIFICATION,
        VERIFIED,
        REJECTED,
    ]


class ApprovalRequestStatus:
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CORRECTION_REQUIRED = "CORRECTION_REQUIRED"
    CANCELLED = "CANCELLED"

    ALL = [
        NOT_REQUIRED,
        PENDING,
        APPROVED,
        REJECTED,
        CORRECTION_REQUIRED,
        CANCELLED,
    ]


class ProformaInvoiceStatus:
    DRAFT = "DRAFT"
    GENERATED = "GENERATED"
    SENT = "SENT"
    CANCELLED = "CANCELLED"

    ALL = [DRAFT, GENERATED, SENT, CANCELLED]


PROFORMA_INVOICE_TRANSITIONS: dict[str, set[str]] = {
    # A draft is the only state that can still be edited; generating it
    # freezes the lines and dates.
    ProformaInvoiceStatus.DRAFT: {
        ProformaInvoiceStatus.GENERATED,
        ProformaInvoiceStatus.CANCELLED,
    },
    ProformaInvoiceStatus.GENERATED: {
        ProformaInvoiceStatus.SENT,
        ProformaInvoiceStatus.CANCELLED,
    },
    # Once with the customer it can still be withdrawn, but not un-sent.
    ProformaInvoiceStatus.SENT: {
        ProformaInvoiceStatus.CANCELLED,
    },
    ProformaInvoiceStatus.CANCELLED: _terminal(),
}


class AgreementStatus:
    DRAFT = "DRAFT"
    SENT = "SENT"
    UNDER_REVIEW = "UNDER_REVIEW"
    SIGNED = "SIGNED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"

    ALL = [DRAFT, SENT, UNDER_REVIEW, SIGNED, REJECTED, EXPIRED, CANCELLED]


class PaymentStatus:
    PENDING = "PENDING"
    PARTIAL = "PARTIAL"
    PAID = "PAID"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"
    CANCELLED = "CANCELLED"

    ALL = [PENDING, PARTIAL, PAID, FAILED, REFUNDED, CANCELLED]


class PaymentApprovalStatus:
    """Payment-related approval. Deliberately separate from ApprovalRequest,
    which covers commercial/order approval."""

    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CORRECTION_REQUIRED = "CORRECTION_REQUIRED"
    CANCELLED = "CANCELLED"

    ALL = [
        NOT_REQUIRED,
        PENDING,
        APPROVED,
        REJECTED,
        CORRECTION_REQUIRED,
        CANCELLED,
    ]


# ---------------------------------------------------------------------------
# Legacy value mapping
# ---------------------------------------------------------------------------
#: Lowercase/legacy lead values that predate the canonical vocabulary.
LEGACY_LEAD_STATUS_MAP: dict[str, str] = {
    "draft": LeadStatus.DRAFT,
    "new": LeadStatus.NEW,
    "contacted": LeadStatus.CONTACTED,
    "qualified": LeadStatus.QUALIFIED,
    "converted": LeadStatus.CONVERTED,
    "dead": LeadStatus.LOST,
    "lost": LeadStatus.LOST,
    "active": LeadStatus.NEW,
    "inactive": LeadStatus.LOST,
}

#: Legacy Lead.stage values mapped onto an opportunity status.
LEGACY_STAGE_TO_OPPORTUNITY_STATUS: dict[str, str] = {
    "opportunity": OpportunityStatus.QUALIFICATION,
    "quotation": OpportunityStatus.PROPOSAL,
    "dead": OpportunityStatus.LOST,
}

#: Legacy Mongo sales order status labels mapped onto canonical values.
LEGACY_SALES_ORDER_STATUS_MAP: dict[str, str] = {
    "draft": SalesOrderStatus.DRAFT,
    "pending approval": SalesOrderStatus.DRAFT,
    "confirmed": SalesOrderStatus.CONFIRMED,
    "payment pending": SalesOrderStatus.CONFIRMED,
    "processing": SalesOrderStatus.RELEASED,
    "released": SalesOrderStatus.RELEASED,
    "on hold": SalesOrderStatus.ON_HOLD,
    "on_hold": SalesOrderStatus.ON_HOLD,
    "completed": SalesOrderStatus.COMPLETED,
    "cancelled": SalesOrderStatus.CANCELLED,
    "canceled": SalesOrderStatus.CANCELLED,
}


def normalize_lead_status(value: str | None) -> str:
    """Map any legacy or canonical lead status onto a canonical value."""

    if not value:
        return LeadStatus.NEW

    candidate = str(value).strip()

    if candidate.upper() in LeadStatus.ALL:
        return candidate.upper()

    return LEGACY_LEAD_STATUS_MAP.get(candidate.lower(), LeadStatus.NEW)


def normalize_sales_order_status(value: str | None) -> str:
    """Map any legacy or canonical sales order status onto a canonical value."""

    if not value:
        return SalesOrderStatus.DRAFT

    candidate = str(value).strip()

    if candidate.upper() in SalesOrderStatus.ALL:
        return candidate.upper()

    return LEGACY_SALES_ORDER_STATUS_MAP.get(
        candidate.lower(),
        SalesOrderStatus.DRAFT,
    )


def normalize_quotation_status(value: str | None) -> str:
    """Map any incoming quotation status onto a canonical value."""

    if not value:
        return QuotationStatus.DRAFT

    candidate = str(value).strip().upper().replace(" ", "_")

    if candidate in QuotationStatus.ALL:
        return candidate

    return QuotationStatus.DRAFT


def assert_transition(
    entity: str,
    transitions: dict[str, set[str]],
    current: str,
    target: str,
) -> None:
    """Raise HTTP 400 when ``current -> target`` is not an allowed move.

    Re-saving the same status is always permitted so that partial updates
    which echo the existing status back do not fail.
    """

    from fastapi import HTTPException

    if current == target:
        return

    if target not in transitions.get(current, set()):
        allowed = sorted(transitions.get(current, set()))
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid {entity} status transition: {current} -> {target}. "
                f"Allowed from {current}: {', '.join(allowed) or 'none (terminal state)'}."
            ),
        )
