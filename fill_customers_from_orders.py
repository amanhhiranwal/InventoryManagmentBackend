"""Add the buyers of orders already delivered to Customers.

A delivery now adds its customer by itself (app/routes/customer.py). This does
the same for the orders delivered before that. See what it would do first
(nothing is saved without --apply):

    docker exec -w /app backend_app python fill_customers_from_orders.py
    docker exec -w /app backend_app python fill_customers_from_orders.py --apply

Safe to run again: a customer already there is not added twice, and only the
details their record lacks are filled in. Nothing is deleted.
"""

import argparse

from app.database.postgres import SessionLocal
from app.models.sales_order import SalesOrder
from app.routes.customer import (
    DELIVERED_STATUSES,
    _customers,
    _named,
    add_customer_from_order,
    order_customer_fields,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="save the customers")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        orders = (db.query(SalesOrder).filter(SalesOrder.status.in_(DELIVERED_STATUSES))
                  .order_by(SalesOrder.id).all())
        new, known, unnamed, seen = 0, 0, 0, set()
        for order in orders:
            name = order_customer_fields(order)["name"]
            if not name:
                unnamed += 1
                print(f"  {order.order_number}: names no company or customer, skipped")
                continue
            is_new = name.lower() not in seen and not _customers().find_one(_named(name))
            seen.add(name.lower())
            new, known = new + is_new, known + (not is_new)
            print(f"  {order.order_number}: {name} - {'new customer' if is_new else 'already a customer'}")
            if args.apply:
                actor = {"user_id": str(order.creator_id) if order.creator_id else None,
                         "first_name": order.creator_name or "System"}
                add_customer_from_order(order, actor, db)
        print(f"\n{len(orders)} delivered order(s): {new} new customer(s), {known} already listed, {unnamed} skipped.")
        if not args.apply:
            print("Nothing was saved. Run again with --apply to add them.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
