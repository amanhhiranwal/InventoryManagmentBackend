from datetime import datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from app.core.timezone import iso, today_ist
from app.core.approvals import price_type_for
from app.core.listing import page_of, search_clause
from app.core.workflow_status import (
    QUOTATION_TRANSITIONS,
    OpportunityStatus,
    QuotationStatus,
    assert_transition,
    normalize_quotation_status,
)
from app.models.approval import ApprovalDocument
from app.models.opportunity_activity import OpportunityActivity
from app.models.quotation import Quotation
from app.models.quotation_activity import QuotationActivity
from app.repositories.opportunity_repository import OpportunityRepository
from app.repositories.quotation_repository import QuotationRepository
from app.services.approval_service import ApprovalService
from app.services.attachment_access import files_for_email
from app.services.email_service import EmailService
from app.services.lead_service import get_visible_creator_user_ids
from app.services.quotation_pdf_service import QuotationPDFService
from app.services.sales_order_service import (
    assert_ai_lines,
    assert_no_discount_with_markup,
    assert_warranty_lines,
    rate_for_sku,
    settle_line_price,
    warranty_uplift_for_sku,
)
from app.services.notification_service import NotificationService

#: Offer validity shown on the form as "Validation Date (30 days)".
DEFAULT_VALIDITY_DAYS = 30

#: Tags the rich-text composer can produce. Anything else is stripped, so a
#: pasted <script>/<iframe>/on* handler can never reach a recipient's inbox.
ALLOWED_EMAIL_TAGS = {
    "b", "strong", "i", "em", "u", "br", "p", "div", "span",
    "ul", "ol", "li", "a", "h1", "h2", "h3", "h4", "blockquote",
}

#: Attributes kept on those tags. "style" is deliberately excluded.
ALLOWED_EMAIL_ATTRS = {"href", "title"}


def sanitize_email_html(raw: str) -> str:
    """Strip everything but simple formatting from composer HTML."""

    import html as html_module
    from html.parser import HTMLParser

    class Cleaner(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out: list[str] = []
            self.skip_depth = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "iframe", "object", "embed"):
                self.skip_depth += 1
                return

            if self.skip_depth or tag not in ALLOWED_EMAIL_TAGS:
                return

            kept = []
            for name, value in attrs:
                if name.lower() not in ALLOWED_EMAIL_ATTRS or not value:
                    continue
                if name.lower() == "href" and not value.lower().startswith(
                    ("http://", "https://", "mailto:")
                ):
                    continue
                kept.append(f' {name}="{html_module.escape(value, quote=True)}"')

            self.out.append(f"<{tag}{''.join(kept)}>")

        def handle_startendtag(self, tag, attrs):
            if not self.skip_depth and tag in ALLOWED_EMAIL_TAGS:
                self.out.append(f"<{tag}/>")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "iframe", "object", "embed"):
                self.skip_depth = max(0, self.skip_depth - 1)
                return

            if not self.skip_depth and tag in ALLOWED_EMAIL_TAGS:
                self.out.append(f"</{tag}>")

        def handle_data(self, data):
            if not self.skip_depth:
                self.out.append(html_module.escape(data))

    cleaner = Cleaner()
    cleaner.feed(raw or "")
    cleaner.close()

    return "".join(cleaner.out)


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _item_dict(item) -> dict:
    """Accept either a Pydantic QuotationItem or a plain dict."""

    if hasattr(item, "model_dump"):
        return item.model_dump()

    if hasattr(item, "dict"):
        return item.dict()

    return dict(item or {})


def compute_totals(
    items: list,
    price_type: str | None = None,
    orc_percent: float = 0.0,
    orc_amount: float = 0.0,
    freight_charges: float = 0.0,
    installation_lumpsum: float = 0.0,
    gst_percent: float = 18.0,
    advance_percent: float = 30.0,
    discount_mode: str | None = None,
    discount_input: float | None = None,
    orc_mode: str | None = None,
    orc_input: float | None = None,
) -> dict:
    """Derive every money figure on the quotation from its line items.

    Kept in one place, and always recomputed on write, so the totals stored
    on the row cannot drift away from the lines they came from.

    The unit price is read from the catalogue by SKU rather than taken from
    the request. Recomputing the totals faithfully from a figure the browser
    chose is no protection at all: a form that posts its own unit price can
    post a panel at one rupee, and every total below it comes out right for
    the wrong number. A line whose SKU is not in the catalogue was typed by
    hand rather than picked, and keeps the price it was sent.

        subtotal        = SUM(qty * unit_price)
        discount        = SUM(line subtotal * discount%)
        taxable         = subtotal - discount + ORC + freight + installation
        gst             = taxable * gst%
        total payable   = taxable + gst
    """

    subtotal = 0.0
    discount_amount = 0.0

    # Settled values are written back into the list the caller holds, not
    # into a copy: that list is what gets stored, and a line reading
    # "unit price 0" under a total of 147,000 is a document arguing with
    # itself.
    settled: list[dict] = []

    # A warranty line must cover exactly the products on its term.
    assert_warranty_lines([_item_dict(raw) for raw in items or []])
    # And the AI line covers exactly the panels with AI set to Yes.
    assert_ai_lines([_item_dict(raw) for raw in items or []])

    for raw in items or []:
        item = _item_dict(raw)
        settled.append(item)

        quantity = _as_float(item.get("quantity"), 1.0)
        discount_pct = _as_float(item.get("discount"))

        listed = rate_for_sku(item.get("sku"), price_type)
        # A selling price above the list price is kept (marked up, no
        # discount); otherwise the price list decides, as before.
        unit_price = settle_line_price(item, listed, _as_float(item.get("unit_price")), discount_pct)

        # The line is stored at the price it was actually costed at, so the
        # document and the totals cannot disagree later.
        item["unit_price"] = unit_price

        # Extended cover is sold on top of the line, at the rate Masters
        # holds for the chosen term - never at a figure the form sends, for
        # the same reason the unit price is not taken from it. The standard
        # term is included in the price and adds nothing.
        # What the cover costs is held against the product, not beside the
        # term's name: five years on a panel and five years on a camera are
        # different undertakings. Priced here from the catalogue, never from
        # a figure the form sends.
        warranty_uplift = warranty_uplift_for_sku(
            item.get("sku"), item.get("warranty_term"), unit_price, quantity
        )

        item["warranty_uplift"] = round(warranty_uplift, 2)

        line_total = quantity * unit_price + warranty_uplift

        subtotal += line_total
        discount_amount += line_total * discount_pct / 100.0

    if isinstance(items, list):
        items[:] = settled

    assert_no_discount_with_markup(settled, discount_input)

    # A discount typed into the summary overrides the per-line total, in
    # whichever unit it was entered.
    discount_mode = (discount_mode or "AMOUNT").upper()

    if discount_input is not None:
        typed = _as_float(discount_input)

        discount_amount = (
            subtotal * typed / 100.0 if discount_mode == "PERCENT" else typed
        )

    # A discount can never exceed what is being discounted.
    discount_amount = max(0.0, min(discount_amount, subtotal))

    orc_mode = (orc_mode or "AMOUNT").upper()
    orc_percent = _as_float(orc_percent)
    orc_amount = _as_float(orc_amount)

    # An explicit entry wins; otherwise the other side is back-filled so the
    # UI can label the row "ORC (1.02%)" against a flat amount.
    if orc_input is not None:
        typed = _as_float(orc_input)

        if orc_mode == "PERCENT":
            orc_percent = typed
            orc_amount = subtotal * typed / 100.0
        else:
            orc_amount = typed
            orc_percent = orc_amount / subtotal * 100.0 if subtotal else 0.0
    elif orc_amount:
        if subtotal:
            orc_percent = orc_amount / subtotal * 100.0
    elif orc_percent:
        orc_amount = subtotal * orc_percent / 100.0

    freight_charges = _as_float(freight_charges)
    installation_lumpsum = _as_float(installation_lumpsum)

    # The client pays the discounted price, plus delivery and installation.
    # The discount is applied but never itemised on a quotation - the line
    # prices already carry it - and the ORC is left out altogether: it is a
    # commission the company pays out, not something the client is charged.
    # Both are itemised on the sales order instead.
    taxable_amount = subtotal - discount_amount + freight_charges + installation_lumpsum

    gst_percent = _as_float(gst_percent, 18.0)
    gst_amount = taxable_amount * gst_percent / 100.0

    total_payable = taxable_amount + gst_amount

    advance_percent = _as_float(advance_percent, 30.0)
    advance_amount = total_payable * advance_percent / 100.0

    return {
        "subtotal": round(subtotal, 2),
        "discount_amount": round(discount_amount, 2),
        "orc_percent": round(orc_percent, 4),
        "orc_amount": round(orc_amount, 2),
        "freight_charges": round(freight_charges, 2),
        "installation_lumpsum": round(installation_lumpsum, 2),
        "taxable_amount": round(taxable_amount, 2),
        "gst_percent": round(gst_percent, 2),
        "gst_amount": round(gst_amount, 2),
        "total_payable": round(total_payable, 2),
        "advance_percent": round(advance_percent, 2),
        "advance_amount": round(advance_amount, 2),
        "on_delivery_amount": round(total_payable - advance_amount, 2),
        "discount_mode": discount_mode,
        "orc_mode": orc_mode,
        "discount_input": discount_input,
        "orc_input": orc_input,
    }


def serialize_quotations(quotations: list[Quotation], db: Session) -> list[dict]:
    """A page of proposals, with what each row would look up one by one -
    whether it is signed and whose it is - read once for the page."""

    from app.utils.user_names import get_user_names_helper

    signed = ApprovalService.approved_ids(ApprovalDocument.QUOTATION, [q.id for q in quotations], db)
    names = get_user_names_helper(list({str(q.assigned_to_id) for q in quotations if q.assigned_to_id}), db)

    return [
        serialize_quotation(q, {"approved": q.id in signed, "assigned_to_name": names.get(str(q.assigned_to_id))})
        for q in quotations
    ]


def serialize_quotation(quotation: Quotation, known: dict | None = None) -> dict:
    """``known`` carries approved and assigned_to_name when the caller has
    already read them for the whole page (serialize_quotations)."""

    if quotation is None:
        return {}

    # Whether this proposal has been signed. The status cannot answer it:
    # an approved proposal goes back to Draft to be sent, so Draft means
    # both "never sent up" and "signed and ready", and the Email Draft
    # button needs to tell those apart. Read from the session the row was
    # loaded in rather than opening another.
    approved = known["approved"] if known else False

    try:
        from sqlalchemy.orm import object_session

        session = None if known else object_session(quotation)

        if session is not None:
            approved = ApprovalService.is_approved(
                ApprovalDocument.QUOTATION, quotation.id, session
            )
    except Exception:  # noqa: BLE001 - a read must not fail on this
        approved = False

    assigned_to_name = known["assigned_to_name"] if known else None

    if quotation.assigned_to_id and not known:
        try:
            from sqlalchemy.orm import object_session

            from app.utils.user_names import get_user_names_helper

            session = object_session(quotation)

            if session is not None:
                assigned_to_name = get_user_names_helper(
                    [str(quotation.assigned_to_id)], session
                ).get(str(quotation.assigned_to_id))
        except Exception:  # noqa: BLE001 - a name must not fail the read
            assigned_to_name = None

    return {
        "is_approved": approved,
        "id": quotation.id,
        "quote_number": quotation.quote_number,
        "company_id": str(quotation.company_id) if quotation.company_id else None,
        "opportunity_id": quotation.opportunity_id,
        "status": quotation.status,

        "opportunity_name": quotation.opportunity_name,
        "organization_name": quotation.organization_name,
        "contact_name": quotation.contact_name,
        "designation": quotation.designation,
        "email": quotation.email,
        "mobile_number": quotation.mobile_number,
        "customer_type": quotation.customer_type,

        "quotation_date": (
            iso(quotation.quotation_date)
            if quotation.quotation_date
            else None
        ),
        "validation_date": (
            iso(quotation.validation_date)
            if quotation.validation_date
            else None
        ),

        "billing_address": quotation.billing_address or {},
        "shipping_address": quotation.shipping_address or {},
        "shipping_same_as_billing": bool(quotation.shipping_same_as_billing),

        "items": quotation.items or [],

        "subtotal": quotation.subtotal or 0.0,
        "discount_amount": quotation.discount_amount or 0.0,
        "orc_percent": quotation.orc_percent or 0.0,
        "orc_amount": quotation.orc_amount or 0.0,
        "freight_charges": quotation.freight_charges or 0.0,
        "installation_lumpsum": quotation.installation_lumpsum or 0.0,
        "taxable_amount": quotation.taxable_amount or 0.0,
        "gst_percent": quotation.gst_percent or 0.0,
        "gst_amount": quotation.gst_amount or 0.0,
        "total_payable": quotation.total_payable or 0.0,
        "advance_percent": quotation.advance_percent or 0.0,
        "advance_amount": quotation.advance_amount or 0.0,
        "on_delivery_amount": quotation.on_delivery_amount or 0.0,
        "discount_mode": quotation.discount_mode or "AMOUNT",
        "orc_mode": quotation.orc_mode or "AMOUNT",
        "discount_input": quotation.discount_input,
        "orc_input": quotation.orc_input,

        "attachments": quotation.attachments or [],
        "terms": quotation.terms or [],
        "remarks": quotation.remarks,

        "sent_at": iso(quotation.sent_at) if quotation.sent_at else None,
        "sent_to": quotation.sent_to,
        "sent_cc": quotation.sent_cc,
        #: Both carried so the Send dialog can bring a saved draft back
        #: exactly as it was typed, not approximately.
        "sent_bcc": quotation.sent_bcc,
        "sent_subject": quotation.sent_subject,
        "sent_body": quotation.sent_body,
        "send_options": quotation.send_options or {},
        "rejected_reason": quotation.rejected_reason,

        "customer_type_id": quotation.customer_type_id,
        "state_id": quotation.state_id,
        "state_name": quotation.state.name if quotation.state else None,

        "creator_id": str(quotation.creator_id) if quotation.creator_id else None,
        "assigned_to_id": (
            str(quotation.assigned_to_id) if quotation.assigned_to_id else None
        ),
        #: Who it is assigned to, by name. Sent with the id because the
        #: detail page had no list of users to look one up in and fell
        #: back to the opportunity's owner - so a proposal assigned to one
        #: person was shown under another's name.
        "assigned_to_name": assigned_to_name,

        "created_at": (
            iso(quotation.created_at) if quotation.created_at else None
        ),
        "updated_at": (
            iso(quotation.updated_at) if quotation.updated_at else None
        ),
    }


def _to_uuid(value) -> UUID | None:
    if not value:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


#: Headline written onto the activity entry when a quotation reaches a status.
QUOTATION_STATUS_ACTIONS: dict[str, str] = {
    QuotationStatus.DRAFT: "Proposal Drafted",
    QuotationStatus.PENDING_APPROVAL: "Sent For Approval",
    QuotationStatus.SENT: "Sent To Client",
    QuotationStatus.ACCEPTED: "Accepted By Client",
    QuotationStatus.REJECTED: "Rejected By Client",
    QuotationStatus.EXPIRED: "Proposal Expired",
}


def _customer_type_name(
    db,
    given: str | None,
    type_id,
    opportunity,
) -> str | None:
    """The customer type as a name, from whichever the caller supplied.

    Which price list a proposal is written against follows from this, so
    it has to be populated rather than left to whatever the form happened
    to send. The form sends the id, inherited from the opportunity; the
    name is the field the approval chain reads, and it was never filled,
    so every proposal in the database looked like an end customer.
    """

    if (given or "").strip():
        return given.strip()

    resolved = type_id or (opportunity.customer_type_id if opportunity else None)

    if not resolved:
        return None

    try:
        from app.models.customer_type import CustomerType

        row = (
            db.query(CustomerType)
            .filter(CustomerType.id == resolved)
            .first()
        )

        return row.name if row else None
    except Exception:  # noqa: BLE001 - never block a save on a lookup
        return None


class QuotationService:

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    #: What a search box looks through on the Proposal screen.
    SEARCHABLE = [
        "quote_number", "organization_name", "contact_name", "email",
        "mobile_number", "opportunity_name", "customer_type", "status",
    ]

    @staticmethod
    def visible_query(
        current_user: dict,
        db: Session,
        search: str | None = None,
        status: str | None = None,
    ):
        """The proposals this person may see, narrowed by a search."""

        query = QuotationRepository.visible_query(
            db,
            get_visible_creator_user_ids(current_user, db),
            current_user.get("user_id"),
        )

        from app.services.company_scope_service import CompanyScopeService

        # Kept to the company picked at the top, else the caller's own.
        query = CompanyScopeService.narrow_sales(query, Quotation, current_user, db)

        clause = search_clause(
            search,
            [getattr(Quotation, name) for name in QuotationService.SEARCHABLE],
        )

        if clause is not None:
            query = query.filter(clause)

        # The status tabs. Filtered here rather than over the page that
        # came back, so "Draft 12" means twelve drafts rather than however
        # many of them happened to land on this page.
        if status:
            query = query.filter(Quotation.status == status)

        return query

    @staticmethod
    def get_visible(current_user: dict, db: Session) -> list[Quotation]:
        return QuotationService.visible_query(current_user, db).all()

    @staticmethod
    def summarise(
        current_user: dict,
        db: Session,
        search: str | None = None,
    ) -> dict:
        """The figures across the top of the Proposal screen.

        The same ones the screen counted in the browser: how many
        altogether, what they add up to, and how many sit at each status.
        """

        from app.core.listing import measure

        query = QuotationService.visible_query(current_user, db, search)

        def at(status):
            return {"where": Quotation.status == status}

        return measure(
            query,
            Quotation.created_at,
            {
                "total": {},
                "gross_value": {"sum": Quotation.total_payable},
                "drafts": at("DRAFT"),
                # What the drafts and the sent ones are worth, which the
                # screen shows as the caption under each count.
                "draft_value": {
                    "where": Quotation.status == "DRAFT",
                    "sum": Quotation.total_payable,
                },
                "sent": at("SENT"),
                "sent_value": {
                    "where": Quotation.status == "SENT",
                    "sum": Quotation.total_payable,
                },
                "accepted": at("ACCEPTED"),
                "expired": at("EXPIRED"),
                "rejected": at("REJECTED"),
            },
        )

    @staticmethod
    def expire_overdue(db: Session) -> int:
        """Lapse every proposal whose validity date has gone by.

        Expiry is not something a salesperson should have to remember to
        record - the proposal says on its face how long the price holds,
        and once that day is past it has lapsed whether anybody marked it
        or not. Marking it by hand meant the Expired tab only ever
        counted the ones somebody got round to.

        Swept here, on the way to reading the list, rather than from a
        scheduled job: the list is read constantly, so a proposal is
        never seen stale, and there is nothing extra to keep running.
        Only Draft and Sent lapse; a proposal already finished with is
        left where it is.
        """

        today = today_ist()

        overdue = (
            db.query(Quotation)
            .filter(
                Quotation.validation_date.isnot(None),
                Quotation.validation_date < today,
                Quotation.status.in_(
                    [QuotationStatus.DRAFT, QuotationStatus.SENT]
                ),
            )
            .all()
        )

        for quotation in overdue:
            previous = quotation.status

            quotation.status = QuotationStatus.EXPIRED

            QuotationService.record_activity(
                db,
                quotation,
                "Proposal Expired",
                (
                    "The validity date "
                    f"{quotation.validation_date:%d %b %Y} has passed."
                ),
                from_status=previous,
                to_status=QuotationStatus.EXPIRED,
                commit=False,
            )

        if overdue:
            db.commit()

        return len(overdue)

    @staticmethod
    def get_visible_page(
        current_user: dict,
        db: Session,
        search: str | None = None,
        page: int | None = None,
        size: int | None = None,
        status: str | None = None,
    ) -> tuple[list[Quotation], int]:
        """One page of them, and how many there are in all."""

        QuotationService.expire_overdue(db)

        # Each row shows its state's name: read with the page.
        query = QuotationService.visible_query(current_user, db, search, status).options(
            joinedload(Quotation.state)
        )

        return page_of(query, page, size)

    @staticmethod
    def get_by_id(quotation_id: int, db: Session) -> Quotation:
        quotation = QuotationRepository.get_by_id(db, quotation_id)

        if quotation is None:
            raise HTTPException(status_code=404, detail="Proposal not found")

        return quotation

    @staticmethod
    def record_activity(
        db: Session,
        quotation: Quotation,
        action: str,
        description: str | None = None,
        from_status: str | None = None,
        to_status: str | None = None,
        user_id: str | None = None,
        commit: bool = True,
    ) -> QuotationActivity:
        """Append one entry to a quotation's Activity History."""

        activity = QuotationActivity(
            quotation_id=quotation.id,
            action=action,
            description=(description or None),
            from_status=from_status,
            to_status=to_status,
            created_by=_to_uuid(user_id) if user_id else None,
        )

        db.add(activity)

        # Everyone who owns or oversees the record hears about it.
        NotificationService.notify_activity(
            db, "quotation", quotation, action, description, user_id
        )

        if commit:
            db.commit()
            db.refresh(activity)

        return activity

    @staticmethod
    def get_activities(
        quotation_id: int,
        current_user: dict,
        db: Session,
    ) -> list[dict]:
        """The quotation's history, newest first, with the originating
        opportunity's entries merged in.

        The detail page reads as one story - the opportunity was raised, a
        demo happened, the quotation went out - so the opportunity's half is
        merged on read rather than copied, which would go stale the moment
        the opportunity moved on.
        """

        quotation = QuotationService.get_by_id(quotation_id, db)

        QuotationService.assert_can_view(quotation, current_user, db)

        rows: list[dict] = [
            {
                "id": f"qt-{a.id}",
                "source": "quotation",
                "action": a.action,
                "description": a.description,
                "from_status": a.from_status,
                "to_status": a.to_status,
                "created_by": str(a.created_by) if a.created_by else None,
                "created_at": a.created_at,
            }
            for a in db.query(QuotationActivity)
            .filter(QuotationActivity.quotation_id == quotation.id)
            .all()
        ]

        if quotation.opportunity_id:
            rows.extend(
                {
                    "id": f"opp-{a.id}",
                    "source": "opportunity",
                    "action": a.action,
                    "description": a.description,
                    "from_status": a.from_status,
                    "to_status": a.to_status,
                    "created_by": str(a.created_by) if a.created_by else None,
                    "created_at": a.created_at,
                }
                for a in db.query(OpportunityActivity)
                .filter(OpportunityActivity.opportunity_id == quotation.opportunity_id)
                .all()
            )

        rows.sort(key=lambda row: row["created_at"], reverse=True)

        return rows

    @staticmethod
    def log_activity(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ) -> tuple[Quotation, QuotationActivity]:
        """Record an activity, moving the quotation's status when chosen."""

        quotation = QuotationService.get_by_id(quotation_id, db)

        QuotationService.assert_can_modify(quotation, current_user, db)

        remarks = (getattr(request, "remarks", None) or "").strip()
        raw_status = getattr(request, "status", None)

        if not raw_status and not remarks:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Choose a status or write remarks before logging the "
                    "activity."
                ),
            )

        current_status = quotation.status
        action = (getattr(request, "action", None) or "").strip()
        target = None

        if raw_status:
            target = normalize_quotation_status(raw_status)

            assert_transition(
                "quotation",
                QUOTATION_TRANSITIONS,
                current_status,
                target,
            )

            quotation.status = target

            if target == QuotationStatus.REJECTED and remarks:
                quotation.rejected_reason = remarks

            if not action:
                action = QUOTATION_STATUS_ACTIONS.get(target, "Status Updated")
        elif not action:
            action = "Note Logged"

        activity = QuotationService.record_activity(
            db,
            quotation,
            action=action,
            description=remarks,
            from_status=current_status,
            to_status=target,
            user_id=current_user.get("user_id"),
            commit=False,
        )

        db.add(quotation)
        db.commit()
        db.refresh(quotation)
        db.refresh(activity)

        return quotation, activity

    @staticmethod
    def assert_can_view(quotation: Quotation, current_user: dict, db: Session):
        """Whether this person may open the proposal: whoever may change it,
        and whoever has been asked to decide on it, whichever companies are
        on their profile. Reading only, as for sales orders."""

        try:
            QuotationService.assert_can_modify(quotation, current_user, db)
        except HTTPException:
            if not ApprovalService.is_approver_of(ApprovalDocument.QUOTATION, quotation.id, current_user, db):
                raise

    @staticmethod
    def assert_can_modify(quotation: Quotation, current_user: dict, db: Session):
        if current_user.get("is_super_admin", False):
            return

        user_id = current_user.get("user_id")

        if str(quotation.creator_id) == user_id:
            return

        if quotation.assigned_to_id and str(quotation.assigned_to_id) == user_id:
            return

        from app.services.company_scope_service import CompanyScopeService

        visible_ids = get_visible_creator_user_ids(current_user, db)
        # Its own company, else its opportunity's (sales_company_column).
        company_id = quotation.company_id or (quotation.opportunity.company_id if quotation.opportunity else None)

        if visible_ids and (
            str(quotation.creator_id) in visible_ids
            or str(quotation.assigned_to_id) in visible_ids
        ) and CompanyScopeService.works_for_sales_company(company_id, current_user, db):
            return

        raise HTTPException(
            status_code=403,
            detail=(
                "Only the proposal creator, assigned user, and their "
                "reporting superiors can modify this proposal"
            ),
        )

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------
    @staticmethod
    @staticmethod
    def _selling_company(request, creator_id, db: Session):
        """Which company this quotation is being sold by.

        The form wins. Otherwise, if the salesperson belongs to exactly one
        company it is obvious; belonging to several, it is left unset and
        the proposal falls back to the global Company Profile rather than
        guessing which letterhead to use.
        """

        chosen = getattr(request, "company_id", None)

        if chosen:
            try:
                return UUID(str(chosen))
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid selling company.")

        try:
            from app.services.company_scope_service import CompanyScopeService

            mine = CompanyScopeService.assigned_company_ids(str(creator_id), db)
            return UUID(mine[0]) if len(mine) == 1 else None
        except Exception:  # pragma: no cover - branding falls back
            return None

    @staticmethod
    def _company_from_opportunity(opportunity, current_user: dict | None, db: Session):
        """The opportunity's company, else the one in use (picked at the
        top); None without either."""

        from app.services.company_scope_service import CompanyScopeService

        if opportunity is not None and opportunity.company_id:
            return opportunity.company_id
        return CompanyScopeService.sales_company_for(current_user, db) if current_user else None

    @staticmethod
    def create(
        request,
        creator_id: UUID,
        db: Session,
        current_user: dict | None = None,
    ) -> Quotation:

        opportunity = None

        if request.opportunity_id:
            opportunity = OpportunityRepository.get_by_id(
                db,
                request.opportunity_id,
            )

            if opportunity is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Opportunity {request.opportunity_id} was not found, "
                        "so a proposal cannot be raised against it."
                    ),
                )

            # One live proposal per opportunity. A customer asking for a
            # changed price wants the proposal changed, not a second one
            # alongside it - two live proposals for one deal means two
            # prices in front of the customer and no way to say which is
            # ours. A proposal that was rejected or expired is finished
            # with, so a fresh one may follow it.
            existing = (
                db.query(Quotation)
                .filter(
                    Quotation.opportunity_id == request.opportunity_id,
                    Quotation.status.notin_(
                        [
                            QuotationStatus.REJECTED,
                            QuotationStatus.EXPIRED,
                        ]
                    ),
                )
                .first()
            )

            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{existing.quote_number} is already open against "
                        f"this opportunity. Edit it to change the price "
                        f"rather than raising a second proposal."
                    ),
                )

        def carried(field: str, fallback=None):
            """Form value first, then the opportunity it was raised from."""

            value = getattr(request, field, None)

            if value not in (None, ""):
                return value

            if opportunity is not None:
                return getattr(opportunity, field, None) or fallback

            return fallback

        quotation_date = request.quotation_date or datetime.utcnow()
        validation_date = request.validation_date or (
            quotation_date + timedelta(days=DEFAULT_VALIDITY_DAYS)
        )

        items = [_item_dict(item) for item in (request.items or [])]

        # Which price list the lines are costed against follows from who is
        # buying, decided here rather than taken from the form.
        customer_type = _customer_type_name(
            db,
            request.customer_type,
            request.customer_type_id,
            opportunity,
        )

        totals = compute_totals(
            items,
            price_type=price_type_for(customer_type),
            orc_percent=request.orc_percent,
            orc_amount=request.orc_amount,
            freight_charges=request.freight_charges,
            installation_lumpsum=request.installation_lumpsum,
            gst_percent=request.gst_percent,
            advance_percent=request.advance_percent,
            discount_mode=request.discount_mode,
            discount_input=request.discount_input,
            orc_mode=request.orc_mode,
            orc_input=request.orc_input,
        )

        quotation = Quotation(
            quote_number=QuotationRepository.next_quote_number(db),
            opportunity_id=request.opportunity_id,
            status=normalize_quotation_status(request.status),

            opportunity_name=(
                request.opportunity_name
                or (opportunity.title if opportunity else None)
            ),
            organization_name=carried("organization_name"),
            contact_name=carried("contact_name"),
            designation=carried("designation"),
            email=carried("email"),
            mobile_number=carried("mobile_number"),
            customer_type=customer_type,

            quotation_date=quotation_date,
            validation_date=validation_date,

            billing_address=request.billing_address or {},
            shipping_address=request.shipping_address or {},
            shipping_same_as_billing=bool(request.shipping_same_as_billing),

            items=items,

            attachments=request.attachments or [],
            terms=request.terms or [],
            remarks=request.remarks,

            customer_type_id=(
                request.customer_type_id
                or (opportunity.customer_type_id if opportunity else None)
            ),
            state_id=request.state_id or (opportunity.state_id if opportunity else None),

            creator_id=creator_id,
            assigned_to_id=(
                UUID(request.assigned_to_id)
                if request.assigned_to_id
                else (opportunity.assigned_to_id if opportunity else None)
            ),
            # Which of our companies is selling, so the proposal goes out
            # under the right letterhead. Taken from the form, or from the
            # only company the salesperson belongs to.
            # The company chosen on the form; else, now that sales records
            # have one, the opportunity's, else the one picked at the top.
            company_id=(
                QuotationService._selling_company(request, creator_id, db)
                or QuotationService._company_from_opportunity(opportunity, current_user, db)
            ),
            **totals,
        )

        quotation = QuotationRepository.create(db, quotation)

        # Opens the timeline with the event that started it, so a new
        # quotation shows real history rather than an empty panel.
        QuotationService.record_activity(
            db,
            quotation,
            action=QUOTATION_STATUS_ACTIONS.get(
                quotation.status,
                "Proposal Drafted",
            ),
            description=f"Proposal {quotation.quote_number} created.",
            to_status=quotation.status,
            user_id=str(creator_id),
        )

        # The form states this outright: "Generating this quotation will
        # automatically move Opportunity #... to Proposal / Price Quote."
        QuotationService._advance_opportunity_to_proposal(opportunity, db)

        return quotation

    @staticmethod
    def _advance_opportunity_to_proposal(opportunity, db: Session) -> None:
        """Move the opportunity to PROPOSAL when a quotation is raised.

        Only ever moves forward, and never disturbs an opportunity that is
        already past PROPOSAL or has been closed.
        """

        if opportunity is None:
            return

        pipeline = OpportunityStatus.PIPELINE

        if opportunity.status not in pipeline:
            return

        if pipeline.index(opportunity.status) >= pipeline.index(
            OpportunityStatus.PROPOSAL
        ):
            return

        opportunity.status = OpportunityStatus.PROPOSAL
        db.commit()
        db.refresh(opportunity)

    @staticmethod
    def update(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ) -> Quotation:

        quotation = QuotationService.get_by_id(quotation_id, db)
        QuotationService.assert_can_modify(quotation, current_user, db)

        if quotation.status != QuotationStatus.DRAFT:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Proposal {quotation.quote_number} has already been "
                    f"{quotation.status.lower()} and can no longer be edited. "
                    "Raise a revision instead."
                ),
            )

        simple_fields = [
            "opportunity_name", "organization_name", "contact_name",
            "designation", "email", "mobile_number", "customer_type",
            "quotation_date", "validation_date",
            "billing_address", "shipping_address", "shipping_same_as_billing",
            "attachments", "terms", "remarks",
            "customer_type_id", "state_id",
        ]

        for field in simple_fields:
            value = getattr(request, field, None)
            if value is not None:
                setattr(quotation, field, value)

        # Kept in step with the id. The form sends the id and the approval
        # chain reads the name, so an edit that changed one and not the
        # other would leave a dealer's proposal still priced as an end
        # customer's.
        resolved = _customer_type_name(
            db,
            None if request.customer_type_id is not None else quotation.customer_type,
            quotation.customer_type_id,
            None,
        )

        if resolved:
            quotation.customer_type = resolved

        if request.assigned_to_id is not None:
            quotation.assigned_to_id = (
                UUID(request.assigned_to_id) if request.assigned_to_id else None
            )

        # The letterhead can still be switched while the quotation is a
        # draft - nothing has gone to the client yet.
        if getattr(request, "company_id", None) is not None:
            quotation.company_id = QuotationService._selling_company(
                request, quotation.creator_id, db
            )

        if request.items is not None:
            quotation.items = [_item_dict(item) for item in request.items]

        # Any change to lines or charges re-derives every total.
        money_changed = any(
            getattr(request, field, None) is not None
            for field in (
                "items", "orc_percent", "orc_amount", "freight_charges",
                "installation_lumpsum", "gst_percent", "advance_percent",
                "discount_mode", "discount_input", "orc_mode", "orc_input",
            )
        )

        if money_changed:
            totals = compute_totals(
                quotation.items or [],
                price_type=price_type_for(quotation.customer_type),
                orc_percent=(
                    request.orc_percent
                    if request.orc_percent is not None
                    else quotation.orc_percent
                ),
                orc_amount=(
                    request.orc_amount
                    if request.orc_amount is not None
                    else 0.0
                ),
                freight_charges=(
                    request.freight_charges
                    if request.freight_charges is not None
                    else quotation.freight_charges
                ),
                installation_lumpsum=(
                    request.installation_lumpsum
                    if request.installation_lumpsum is not None
                    else quotation.installation_lumpsum
                ),
                gst_percent=(
                    request.gst_percent
                    if request.gst_percent is not None
                    else quotation.gst_percent
                ),
                advance_percent=(
                    request.advance_percent
                    if request.advance_percent is not None
                    else quotation.advance_percent
                ),
                discount_mode=(
                    request.discount_mode
                    if request.discount_mode is not None
                    else quotation.discount_mode
                ),
                discount_input=(
                    request.discount_input
                    if request.discount_input is not None
                    else quotation.discount_input
                ),
                orc_mode=(
                    request.orc_mode
                    if request.orc_mode is not None
                    else quotation.orc_mode
                ),
                orc_input=(
                    request.orc_input
                    if request.orc_input is not None
                    else quotation.orc_input
                ),
            )

            for key, value in totals.items():
                setattr(quotation, key, value)

        return QuotationRepository.save(db, quotation)

    @staticmethod
    def update_status(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ) -> Quotation:

        quotation = QuotationService.get_by_id(quotation_id, db)
        QuotationService.assert_can_modify(quotation, current_user, db)

        target = normalize_quotation_status(request.status)

        assert_transition(
            "quotation",
            QUOTATION_TRANSITIONS,
            quotation.status,
            target,
        )

        previous_status = quotation.status

        if (
            target == QuotationStatus.PENDING_APPROVAL
            and previous_status != target
            and ApprovalService.open_for(
                ApprovalDocument.QUOTATION, quotation.id, db
            )
            is None
        ):
            # Setting the status by hand parked the quotation where nobody
            # was looking: it said Pending Approval, and no approver had
            # been asked for anything, so it waited for ever. The status is
            # the chain's to set - see ApprovalService._hold_document.
            raise HTTPException(
                status_code=400,
                detail=(
                    "Nothing has been sent for approval on this proposal. "
                    "Open it and use Send For Approval, which works out who "
                    "has to sign for the discount and asks them."
                ),
            )

        quotation.status = target

        if target == QuotationStatus.REJECTED:
            quotation.rejected_reason = getattr(request, "rejected_reason", None)

        # The list's row menu still moves quotations through this endpoint, so
        # it has to leave the same trail the Log Activity control does.
        if target != previous_status:
            QuotationService.record_activity(
                db,
                quotation,
                action=QUOTATION_STATUS_ACTIONS.get(target, "Status Updated"),
                description=getattr(request, "rejected_reason", None),
                from_status=previous_status,
                to_status=target,
                user_id=current_user.get("user_id"),
                commit=False,
            )

        return QuotationRepository.save(db, quotation)

    # ------------------------------------------------------------------
    # Send
    # ------------------------------------------------------------------
    @staticmethod
    @staticmethod
    def pdf(quotation, db=None) -> bytes:
        """The quotation rendered as the proposal PDF."""

        return QuotationPDFService.render(quotation, db)

    @staticmethod
    def pdf_filename(quotation) -> str:
        return QuotationPDFService.filename(quotation)

    @staticmethod
    def pdf_attachment(quotation, db=None) -> list[dict]:
        """The proposal PDF shaped for EmailService.

        A failure here must not stop the email: the covering note and the
        HTML body still carry the figures, so the message goes without the
        attachment rather than not at all.
        """

        try:
            return [{
                "filename": QuotationPDFService.filename(quotation),
                "content": QuotationPDFService.render(quotation, db),
                "mime_type": "application/pdf",
            }]
        except Exception as exc:  # pragma: no cover - defensive
            print("Proposal PDF could not be built:", exc)
            return []

    @staticmethod
    def save_email_draft(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ) -> dict:
        """Keep a composed email without sending it.

        Save as Draft in the Send dialog used to close the dialog and
        throw the message away - recipients, subject, body, which
        annexures to attach, the clauses ticked - which looked exactly
        like a save. It is written to the same columns the send writes,
        so what comes back is what was typed.

        What it deliberately does not write is sent_at: that column is
        what says the customer has it. A draft has a subject and no
        sent_at, which is how the dialog tells a saved draft from a
        record of something already sent, and the proposal's status is
        left exactly where it was.
        """

        quotation = QuotationService.get_by_id(quotation_id, db)
        QuotationService.assert_can_modify(quotation, current_user, db)

        recipients = [a.strip() for a in (request.to or []) if a and a.strip()]
        cc = [a.strip() for a in (request.cc or []) if a and a.strip()]
        bcc = [a.strip() for a in (request.bcc or []) if a and a.strip()]

        quotation.sent_to = (", ".join(recipients)[:500]) or None
        quotation.sent_cc = (", ".join(cc)[:500]) or None
        quotation.sent_bcc = (", ".join(bcc)[:500]) or None
        quotation.sent_subject = (request.subject or "")[:500] or None
        quotation.sent_body = (
            getattr(request, "body_html", None) or request.body or ""
        )[:8000] or None

        quotation.send_options = {
            "track_opens": bool(request.track_opens),
            "alert_on_download": bool(request.alert_on_download),
            "attach_gst_audit_trail": bool(request.attach_gst_audit_trail),
            "notify_lead_owner": bool(request.notify_lead_owner),
            "attachment_keys": list(request.attachment_keys or []),
        }

        db.commit()
        db.refresh(quotation)

        QuotationService.record_activity(
            db,
            quotation,
            "Email Draft Saved",
            "The message to the client was saved without being sent.",
            user_id=current_user.get("user_id"),
        )

        return serialize_quotation(quotation)

    @staticmethod
    def send(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ) -> dict:
        """Email the quotation to the client and move it to SENT.

        A test send goes only to the caller and deliberately leaves the
        quotation's status alone.
        """

        quotation = QuotationService.get_by_id(quotation_id, db)
        QuotationService.assert_can_modify(quotation, current_user, db)

        # A proposal goes to the customer whenever the person selling it
        # says so. It is a price put in front of them to see what they
        # say; the commitment is the sales order, and that is where the
        # signature the business asks for now sits.
        #
        # This used to refuse the send while an approval was open on the
        # proposal. Under the current workflow none is ever raised on
        # one, so the guard only caught rows left over from the old flow
        # - and what it did there was stop a salesperson emailing a
        # customer over a signature nobody asks for any more.

        recipients = [address.strip() for address in (request.to or []) if address.strip()]

        if not recipients:
            raise HTTPException(
                status_code=400,
                detail="At least one recipient is required to send this proposal.",
            )

        cc = [address.strip() for address in (request.cc or []) if address.strip()]
        bcc = [address.strip() for address in (request.bcc or []) if address.strip()]

        subject = request.subject or (
            f"Commercial & Technical Proposal [{quotation.quote_number}]"
            f" - {quotation.opportunity_name or quotation.organization_name or ''}".strip()
        )

        body = request.body or QuotationService.default_email_body(quotation)

        # The proposal PDF, then the annexures the sender kept in the
        # dialog. That list used to go nowhere: the message carried the
        # PDF alone, and dropping a file from it changed nothing.
        message_files = QuotationService.pdf_attachment(quotation, db) + files_for_email(
            getattr(request, "attachment_keys", None),
            "sales_quotation",
            quotation.id,
            current_user,
            db,
        )

        if request.test_only:
            test_address = current_user.get("email")

            if not test_address:
                raise HTTPException(
                    status_code=400,
                    detail="Your account has no email address to send a test to.",
                )

            delivered = EmailService.send(
                to=test_address,
                subject=f"[TEST] {subject}",
                text_body=body,
                html_body=QuotationService.render_html(
                    quotation,
                    body,
                    getattr(request, "body_html", None),
                ),
                attachments=message_files,
            )

            return {
                "delivered": delivered,
                "test_only": True,
                "recipients": [test_address],
                "quotation": quotation,
            }

        delivered = EmailService.send(
            to=recipients,
            subject=subject,
            text_body=body,
            html_body=QuotationService.render_html(
                quotation,
                body,
                getattr(request, "body_html", None),
            ),
            cc=cc,
            bcc=bcc,
            # The proposal itself travels as a PDF; the message body is the
            # covering note, not the document.
            attachments=message_files,
        )

        if not delivered:
            raise HTTPException(
                status_code=502,
                detail=(
                    "The proposal could not be emailed. Check the SMTP "
                    "settings in the backend environment and try again."
                ),
            )

        # Only recorded once the message actually went out.
        quotation.sent_at = datetime.utcnow()
        quotation.sent_by = UUID(current_user["user_id"])
        quotation.sent_to = ", ".join(recipients)[:500]
        quotation.sent_cc = ", ".join(cc)[:500] or None
        quotation.sent_bcc = ", ".join(bcc)[:500] or None
        quotation.sent_subject = subject[:500]
        quotation.sent_body = body[:8000]
        quotation.send_options = {
            "track_opens": bool(request.track_opens),
            "alert_on_download": bool(request.alert_on_download),
            "attach_gst_audit_trail": bool(request.attach_gst_audit_trail),
            "notify_lead_owner": bool(request.notify_lead_owner),
        }

        previous_status = quotation.status

        if quotation.status == QuotationStatus.DRAFT:
            quotation.status = QuotationStatus.SENT

        QuotationService.record_activity(
            db,
            quotation,
            action=QUOTATION_STATUS_ACTIONS[QuotationStatus.SENT],
            description="Emailed to " + ", ".join(recipients) + ".",
            from_status=previous_status,
            to_status=quotation.status,
            user_id=current_user.get("user_id"),
            commit=False,
        )

        quotation = QuotationRepository.save(db, quotation)

        return {
            "delivered": True,
            "test_only": False,
            "recipients": recipients,
            "quotation": quotation,
        }

    @staticmethod
    def default_email_body(quotation: Quotation) -> str:
        """The message the Send dialog pre-fills, matching the design."""

        lines = [
            f"Dear {quotation.contact_name or 'Sir/Madam'},",
            "",
            f"Please find attached the official proposal "
            f"({quotation.quote_number}) for the proposed "
            f"{quotation.opportunity_name or 'requirement'}.",
            "",
            "Key Highlights:",
        ]

        for item in quotation.items or []:
            entry = _item_dict(item)
            quantity = _as_float(entry.get("quantity"), 1.0)
            name = entry.get("product") or entry.get("model") or "Item"
            lines.append(f"  - {quantity:g}x {name}")

        lines += [
            f"  - Total Value: {format_inr(quotation.total_payable)}"
            f"{_gst_clause(quotation)}",
            "",
            "Payment Terms:",
        ]

        # The same split the PDF prints, from the same figures, so changing
        # the advance on the proposal changes the covering email with it.
        # Written out rather than restated here: two copies of one rule is
        # how the letter and the document start disagreeing.
        from app.services.quotation_pdf_service import QuotationPDFService

        for term in QuotationPDFService.payment_terms(quotation):
            lines.append(f"  - {term}")

        lines += [
            f"  - This offer is valid until "
            f"{quotation.validation_date.strftime('%d %b %Y') if quotation.validation_date else 'the date stated on the proposal'}.",
            "",
            "Kindly review the attached proposal and let us know if you "
            "require any adjustments or technical clarifications.",
            "",
            "Warm regards,",
        ]

        return "\n".join(lines)

    @staticmethod
    def render_html(
        quotation: Quotation,
        body: str,
        body_html: str | None = None,
    ) -> str:
        """Build the text/html part of the message.

        When the composer supplies rich text it is sanitised and used as-is
        so formatting survives; otherwise the plain-text body is escaped and
        its newlines turned into breaks.
        """

        if body_html and body_html.strip():
            inner = sanitize_email_html(body_html)
        else:
            inner = (
                body.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace("\n", "<br/>")
            )

        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;'
            'font-size:14px;color:#1e293b;line-height:1.6">'
            f"{inner}"
            "</div>"
        )

    @staticmethod
    def delete(quotation_id: int, current_user: dict, db: Session) -> None:
        """Remove a quotation and its activity trail.

        Refused once a sales order has been raised from it: the order
        needs the quotation it was priced from, and an order whose
        quotation has vanished cannot be explained to anybody later. A
        quotation that came to nothing is marked Rejected or left to
        expire, which is what the status field is for.

        Refused too while a discount request is still with an approver -
        withdrawing the quotation underneath them would leave the request
        pointing at nothing for the AVP or the CEO to decide on.
        """

        quotation = QuotationService.get_by_id(quotation_id, db)

        QuotationService.assert_can_modify(quotation, current_user, db)

        from app.models.approval import (
            ApprovalDocument,
            ApprovalStatus,
            SalesApproval,
        )
        from app.models.sales_order import SalesOrder

        order = (
            db.query(SalesOrder)
            .filter(SalesOrder.quotation_id == str(quotation.id))
            .first()
        )

        if order is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Sales order {order.order_number or order.id} was raised from "
                    "this proposal. It cannot be deleted while that order exists."
                ),
            )

        pending = (
            db.query(SalesApproval)
            .filter(
                SalesApproval.document_type == ApprovalDocument.QUOTATION,
                SalesApproval.document_id == quotation.id,
                SalesApproval.status == ApprovalStatus.PENDING,
            )
            .first()
        )

        if pending is not None:
            steps = pending.steps or []
            waiting_on = (
                steps[pending.current_step].get("role")
                if pending.current_step < len(steps)
                else None
            )

            raise HTTPException(
                status_code=409,
                detail=(
                    "A discount on this proposal is still waiting on the "
                    f"{waiting_on or 'approver'}. Withdraw the approval request "
                    "first."
                ),
            )

        db.query(QuotationActivity).filter(
            QuotationActivity.quotation_id == quotation.id
        ).delete(synchronize_session=False)

        db.query(SalesApproval).filter(
            SalesApproval.document_type == ApprovalDocument.QUOTATION,
            SalesApproval.document_id == quotation.id,
        ).delete(synchronize_session=False)

        NotificationService.delete_for_entity(db, "quotation", quotation.id)

        db.delete(quotation)
        db.commit()


def format_inr(amount: float | None) -> str:
    """Format in the Indian grouping used across the UI, e.g. 57,61,940."""

    value = int(round(_as_float(amount)))

    negative = value < 0
    digits = str(abs(value))

    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []

        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]

        if head:
            groups.insert(0, head)

        digits = ",".join(groups + [tail])

    return f"{'-' if negative else ''}Rs {digits}"


def _gst_clause(quotation: Quotation) -> str:
    """How the total's tax is described in the default email body.

    Total Payable is the taxable amount plus GST, so the figure really is
    inclusive; state the amount and rate actually held on the quotation
    rather than assuming 18%, and say nothing when no GST applies.
    """

    percent = _as_float(quotation.gst_percent)

    if percent <= 0:
        return " (GST not applicable)"

    rate = f"{percent:g}%"
    amount = _as_float(quotation.gst_amount)

    if amount > 0:
        return f" (inclusive of {format_inr(amount)} GST at {rate})"

    return f" (inclusive of {rate} GST)"
