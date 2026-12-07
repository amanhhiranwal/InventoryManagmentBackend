from uuid import UUID

from sqlalchemy.orm import Session

from app.core.timezone import iso
from app.services.quotation_service import (
    QuotationService,
    serialize_quotation,
    serialize_quotations,
)
from app.utils.user_names import get_user_names_helper


def _serialize_merged_activity(row: dict, names_map: dict[str, str]) -> dict:
    """Shape one Activity History entry for the quotation detail page.

    ``source`` says whether the entry belongs to the quotation itself or to
    the opportunity it was raised from, so the page can label the two apart.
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


class QuotationController:

    @staticmethod
    def get_activities(quotation_id: int, current_user: dict, db: Session):
        rows = QuotationService.get_activities(quotation_id, current_user, db)

        names_map = get_user_names_helper(
            list({row["created_by"] for row in rows if row.get("created_by")}),
            db,
        )

        return {
            "success": True,
            "data": [_serialize_merged_activity(r, names_map) for r in rows],
        }

    @staticmethod
    def log_activity(quotation_id: int, request, current_user: dict, db: Session):
        quotation, activity = QuotationService.log_activity(
            quotation_id,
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
                        "id": f"qt-{activity.id}",
                        "source": "quotation",
                        "action": activity.action,
                        "description": activity.description,
                        "from_status": activity.from_status,
                        "to_status": activity.to_status,
                        "created_by": created_by,
                        "created_at": activity.created_at,
                    },
                    names_map,
                ),
                "quotation": serialize_quotation(quotation),
            },
        }

    @staticmethod
    def get_all(
        current_user: dict,
        db: Session,
        search: str | None = None,
        page: int | None = None,
        size: int | None = None,
        status: str | None = None,
    ):
        quotations, total = QuotationService.get_visible_page(
            current_user, db, search, page, size, status
        )

        return {
            "success": True,
            "data": serialize_quotations(quotations, db),
            "total": total,
            "summary": QuotationService.summarise(current_user, db, search),
        }

    @staticmethod
    def get_by_id(quotation_id: int, db: Session, current_user: dict | None = None):
        quotation = QuotationService.get_by_id(quotation_id, db)

        # Opening a record by id follows the same hierarchy as the list.
        if current_user is not None:
            QuotationService.assert_can_view(quotation, current_user, db)

        return {
            "success": True,
            "data": serialize_quotation(quotation),
        }

    @staticmethod
    def create(request, current_user: dict, db: Session):
        quotation = QuotationService.create(
            request,
            UUID(current_user["user_id"]),
            db,
            current_user,
        )

        return {
            "success": True,
            "message": f"Proposal {quotation.quote_number} created successfully.",
            "data": serialize_quotation(quotation),
        }

    @staticmethod
    def update(quotation_id: int, request, current_user: dict, db: Session):
        quotation = QuotationService.update(
            quotation_id,
            request,
            current_user,
            db,
        )

        return {
            "success": True,
            "message": "Proposal updated successfully.",
            "data": serialize_quotation(quotation),
        }

    @staticmethod
    def update_status(
        quotation_id: int,
        request,
        current_user: dict,
        db: Session,
    ):
        quotation = QuotationService.update_status(
            quotation_id,
            request,
            current_user,
            db,
        )

        return {
            "success": True,
            "message": f"Proposal marked as {quotation.status}.",
            "data": serialize_quotation(quotation),
        }

    @staticmethod
    def send(quotation_id: int, request, current_user: dict, db: Session):
        result = QuotationService.send(
            quotation_id,
            request,
            current_user,
            db,
        )

        recipients = ", ".join(result["recipients"])

        message = (
            f"Test proposal email sent to {recipients}."
            if result["test_only"]
            else f"Proposal emailed to {recipients}."
        )

        return {
            "success": True,
            "message": message,
            "data": serialize_quotation(result["quotation"]),
        }
