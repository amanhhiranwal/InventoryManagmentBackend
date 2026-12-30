from sqlalchemy import (
    JSON,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.workflow_status import SalesOrderStatus
from app.database.base import Base


class SalesOrder(Base):
    """Sales order, linked back to the Opportunity it was raised from.

    Previously stored in MongoDB, where the create schema silently discarded
    customer information, addresses, order date and status. Those fields are
    persisted here as real columns.
    """

    __tablename__ = "sales_order"

    id = Column(Integer, primary_key=True, autoincrement=True)

    #: Human-facing order reference shown in the UI (e.g. "SO-00012").
    order_number = Column(String(50), unique=True, nullable=True, index=True)

    #: Original MongoDB ObjectId for rows copied over from the previous
    #: implementation. Keeps the one-off data migration re-runnable.
    legacy_mongo_id = Column(String(50), unique=True, nullable=True, index=True)

    opportunity_id = Column(
        Integer,
        ForeignKey("sales_opportunity.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    status = Column(
        String(50),
        default=SalesOrderStatus.DRAFT,
        nullable=False,
        index=True,
    )

    customer_name = Column(String(200), nullable=False)
    company_name = Column(String(200), nullable=True)
    customer_type = Column(String(100), nullable=True)
    state = Column(String(100), nullable=True)

    order_date = Column(DateTime, default=func.now(), nullable=True)

    #: Quotation this order was raised against, shown beside the order id.
    #: Held as text rather than a foreign key because it is a reference the
    #: user types as often as it is carried over.
    quotation_id = Column(String(50), nullable=True)

    #: The customer's own purchase order - its number and the date they
    #: raised it. Both appear on the order header and neither had anywhere
    #: to live before.
    po_number = Column(String(100), nullable=True)
    po_date = Column(DateTime, nullable=True)

    assigned_to = Column(String(200), nullable=True)
    #: Who it is assigned to, as a person. The name above is what the screens
    #: show; this is what decides who may open the order and who is told about
    #: it, because a name can be shared or changed and an id cannot. Empty on an
    #: order raised before Assigned To was a choice from the people below you.
    assigned_to_id = Column(UUID(as_uuid=True), nullable=True)
    sales_executive = Column(String(200), nullable=True)

    # Structured payload the Mongo implementation dropped on the floor.
    customer_information = Column(JSON, nullable=True)
    billing_address = Column(JSON, nullable=True)
    shipping_address = Column(JSON, nullable=True)
    items = Column(JSON, nullable=True)

    total_amount = Column(Float, default=0.0, nullable=True)
    discount_amount = Column(Float, default=0.0, nullable=True)
    gst_amount = Column(Float, default=0.0, nullable=True)
    grand_total = Column(Float, default=0.0, nullable=True)
    #: What the order leaves us: the grand total less the pass-through
    #: charges, the shifting cost and the GST. Stored rather than derived
    #: on read so a report can sum it without replaying the arithmetic.
    total_revenue = Column(Float, default=0.0, nullable=True)

    # Summary charges. The New Sales Order form showed inputs for these but
    # they were never bound to anything, so nothing entered was kept or
    # included in the total.
    orc_amount = Column(Float, default=0.0, nullable=True)
    orc_percent = Column(Float, default=0.0, nullable=True)
    freight_charges = Column(Float, default=0.0, nullable=True)
    #: What it costs us to shift the goods. A cost we carry, not a charge
    #: the customer is billed, so it never reaches the taxable amount -
    #: it only comes off what the order actually earns.
    shifting_charges = Column(Float, default=0.0, nullable=True)
    installation_lumpsum = Column(Float, default=0.0, nullable=True)
    taxable_amount = Column(Float, default=0.0, nullable=True)
    gst_percent = Column(Float, default=18.0, nullable=True)

    #: How discount and ORC were entered: "PERCENT" or "AMOUNT".
    discount_mode = Column(String(10), default="AMOUNT", nullable=True)
    orc_mode = Column(String(10), default="AMOUNT", nullable=True)
    discount_input = Column(Float, nullable=True)
    orc_input = Column(Float, nullable=True)

    #: Payment tracking. Outstanding is stored rather than derived on read so
    #: an order always reports the balance it was saved with.
    advance_received = Column(Float, default=0.0, nullable=True)
    outstanding_balance = Column(Float, default=0.0, nullable=True)

    #: The day the money reached the bank, as accounts entered it when
    #: verifying the advance and when settling the balance.
    advance_received_date = Column(Date, nullable=True)
    balance_received_date = Column(Date, nullable=True)

    #: The vehicle and driver taking the order on its last leg, entered by
    #: logistics when marking it out for delivery - required to do so.
    delivery_vehicle_number = Column(String(30), nullable=True)
    delivery_driver_name = Column(String(120), nullable=True)

    #: The company the sale belongs to, from its proposal/opportunity: the
    #: top-right switcher shows it under that company. Separate from the
    #: selling company below, which stock sets at dispatch. Null on orders
    #: from before; those show under every company.
    company_id = Column(UUID(as_uuid=True), ForeignKey("companies.id", ondelete="SET NULL"), nullable=True, index=True)

    #: The company selling and the warehouse it ships from, for stock.
    #: Chosen when stock is reserved; empty on orders from before.
    selling_company_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    dispatch_warehouse_id = Column(UUID(as_uuid=True), nullable=True, index=True)

    aging_0_30 = Column(Float, default=0.0, nullable=True)
    aging_31_60 = Column(Float, default=0.0, nullable=True)
    aging_61_90 = Column(Float, default=0.0, nullable=True)
    aging_91_120 = Column(Float, default=0.0, nullable=True)
    aging_121_180 = Column(Float, default=0.0, nullable=True)
    aging_above_180 = Column(Float, default=0.0, nullable=True)

    remarks = Column(String(2000), nullable=True)

    #: Share of the total expected up front, as a percentage. Drives the
    #: Advance / Balance split on the Order Summary, which was previously a
    #: fixed 30/70 printed into the markup.
    advance_percent = Column(Float, default=30.0, nullable=True)

    #: Commercial conditions carried onto the order, one string per bullet.
    commercial_terms = Column(JSON, nullable=True)

    #: How the order is to be paid, in its own words. Held apart from the
    #: conditions above because it is the one clause accounts read on its
    #: own - it decides what the proforma invoice asks for - and a bullet
    #: in a list is a poor place to look for it.
    payment_terms = Column(String(500), nullable=True)

    #: Free text describing the agreed scope of work on site.
    technical_notes = Column(String(2000), nullable=True)

    #: Annexures attached to the order: [{name, size, type}].
    attachments = Column(JSON, nullable=True)

    creator_id = Column(UUID(as_uuid=True), nullable=True)
    creator_name = Column(String(200), nullable=True)

    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(
        DateTime,
        default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    opportunity = relationship("Opportunity", foreign_keys=[opportunity_id])
