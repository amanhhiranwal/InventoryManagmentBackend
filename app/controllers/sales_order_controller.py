from sqlalchemy.orm import Session

from app.core.timezone import iso
from app.core.workflow_status import SalesOrderStatus
from app.services.sales_order_service import (
    SalesOrderService,
    serialize_sales_order,
    waiting_on_by_order,
)
from app.utils.user_names import get_user_names_helper


def _serialize_merged_activity(row: dict, names_map: dict[str, str]) -> dict:
    """Shape one Activity History entry for the order detail page.

    ``source`` says whether the entry belongs to the order itself or to the
    opportunity it was raised from, so the page can label the two apart.
    """

    created_by = row.get("created_by")
    created_at = row.get("created_at")

    return {
        "id": row["id"],
        "source": row["source"],
        "action": row["action"],
        "description": row.get("description"),
        "from_status": row.get("from_status"),
        "to_status": row.get("to_status"),
        "created_by": created_by,
        "created_by_name": names_map.get(created_by) if created_by else None,
        "created_at": iso(created_at) if created_at else None,
    }


def _order_for_reader(order, db: Session, current_user: dict | None) -> dict:
    """One order as the order page reads it.

    The page replaces what it holds with whatever an edit, a status move or a
    logged activity answers, so every one of those answers has to carry the
    same extras as the first read - or the In Stock column and the Download
    button disappear the moment something is changed.

    The CEO, the Founder and a super admin are shown what the shelf holds
    beside each line, as the PDF's In Stock column does. Nobody else is sent
    a number - there is not even a key for it - and the list of orders never
    carries one.
    """

    from app.services.sales_order_pdf_service import can_download
    from app.services.stock_visibility_service import lines_with_stock, user_sees_stock

    data = serialize_sales_order(order)
    stock = {"stock_visible": False}

    if current_user is not None and user_sees_stock(current_user, db):
        items, unread = lines_with_stock(data.get("items"))
        data["items"] = items
        stock = {"stock_visible": True, "stock_unread": unread}

    return {
        **data,
        **stock,
        # Whether this reader gets Download Sales Order.
        "can_download_pdf": bool(
            current_user is not None and can_download(order, current_user, db)
        ),
        # Whether this reader may change the order: its creator, those above the
        # creator, and the person it is assigned to while it is still a draft.
        # Somebody let in only to read it - an approver deciding on it, a desk
        # that tracks it, the assignee once it has gone for approval - may open
        # it but not edit it: the page hides its Edit controls for them, and the
        # server refuses the change whatever the page shows.
        "can_edit": bool(
            current_user is not None and SalesOrderService.may_edit(order, current_user, db)
        ),
    }


class SalesOrderController:

    @staticmethod
    def get_all(
        current_user: dict,
        db: Session,
        search: str | None = None,
        page: int | None = None,
        size: int | None = None,
        status: str | None = None,
    ):
        orders, total = SalesOrderService.get_visible_page(
            current_user, db, search, page, size, status
        )

        # Which approver each order waiting for approval is with, for the
        # status column. One query for the page, and only when it has any.
        waiting = waiting_on_by_order(
            [o.id for o in orders if o.status == SalesOrderStatus.PENDING_APPROVAL],
            db,
        )

        return {
            "success": True,
            "data": [
                {**serialize_sales_order(o), "waiting_on": waiting.get(o.id)}
                for o in orders
            ],
            "total": total,
            "summary": SalesOrderService.summarise(current_user, db, search),
        }

    @staticmethod
    def get_by_id(order_id: int, db: Session, current_user: dict | None = None):
        order = SalesOrderService.get_by_id(order_id, db)

        # Opening a record follows the same hierarchy as the list, plus
        # whoever has been asked to decide on it - an approver stands
        # outside the raiser's line by design, which is the point of
        # sending an order upwards.
        if current_user is not None:
            SalesOrderService.assert_can_view(order, current_user, db)

        return {
            "success": True,
            "data": _order_for_reader(order, db, current_user),
        }

    @staticmethod
    def process(order_id: int, current_user: dict, db: Session):
        order = SalesOrderService.send_to_desks(order_id, current_user, db)

        return {
            "success": True,
            "message": (
                f"{order.order_number or order.id} is processed and with "
                "accounts to verify the payment."
            ),
            "data": _order_for_reader(order, db, current_user),
        }

    @staticmethod
    def create(request, current_user: dict, db: Session):
        order = SalesOrderService.create(request, current_user, db)

        return {
            "success": True,
            "message": "Order created successfully.",
            "data": serialize_sales_order(order),
        }

    @staticmethod
    def update(order_id: int, request, current_user: dict, db: Session):
        order = SalesOrderService.update(order_id, request, current_user, db)

        return {
            "success": True,
            "message": "Order updated successfully.",
            "data": _order_for_reader(order, db, current_user),
        }

    @staticmethod
    def update_status(order_id: int, request, current_user: dict, db: Session):
        order = SalesOrderService.update_status(
            order_id,
            request,
            current_user,
            db,
        )

        return {
            "success": True,
            "message": f"Order moved to {order.status}.",
            "data": _order_for_reader(order, db, current_user),
        }

    @staticmethod
    def get_activities(order_id: int, current_user: dict, db: Session):
        rows = SalesOrderService.get_activities(order_id, current_user, db)

        names_map = get_user_names_helper(
            list({row["created_by"] for row in rows if row.get("created_by")}),
            db,
        )

        return {
            "success": True,
            "data": [_serialize_merged_activity(r, names_map) for r in rows],
        }

    @staticmethod
    def log_activity(order_id: int, request, current_user: dict, db: Session):
        order, activity = SalesOrderService.log_activity(
            order_id,
            request,
            current_user,
            db,
        )

        created_by = str(activity.created_by) if activity.created_by else None

        names_map = get_user_names_helper([created_by] if created_by else [], db)

        return {
            "success": True,
            "message": "Activity logged successfully.",
            "data": {
                "activity": _serialize_merged_activity(
                    {
                        "id": f"so-{activity.id}",
                        "source": "order",
                        "action": activity.action,
                        "description": activity.description,
                        "from_status": activity.from_status,
                        "to_status": activity.to_status,
                        "created_by": created_by,
                        "created_at": activity.created_at,
                    },
                    names_map,
                ),
                "order": _order_for_reader(order, db, current_user),
            },
        }

    @staticmethod
    def delete(order_id: int, current_user: dict, db: Session):
        SalesOrderService.delete(order_id, current_user, db)

        return {
            "success": True,
            "message": "Order deleted successfully.",
        }
