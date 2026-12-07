"""Give old leads, opportunities, proposals and sales orders their company.

Records raised before they had a company show under every company in the
top-right switcher. This fills the empty ones in, so each shows under its
own company only. A company already set is never changed.

See what it would do first (nothing is saved without --apply):

    docker exec -w /app backend_app python fill_sales_companies.py
    docker exec -w /app backend_app python fill_sales_companies.py --apply

Where the company comes from, first match wins:

1. The records it is linked to: a lead, its opportunity, its proposals and
   their sales orders. Used only when they all name the same company.
2. The person it is assigned to, else who created it, when that person has
   exactly one company on their profile.
3. --company "Company Name", when given, for everything still empty.

--leads 101 102 with --company gives only those leads that company, before
anything else is worked out, and their linked records follow.

--share "Company A" "Company B" puts companies in one sales group, so they
see each other's sales records (the same as Sales Group in Masters >
Companies). A company in no group keeps its sales records to itself.

Proposals are never written: a proposal's company is its letterhead, so
filling one would change what it prints. A proposal without one counts
under its opportunity's company.

Anything else is left empty and listed.

Safe to run on a live system: it only writes the company column (and the
sales group), never deletes, and changes nothing else about a record. It
prints the number of records before and after, and who would stop seeing
some of their team's records, so a company can be added in Users first.

--apply keeps a note of exactly what it changed. To take the last run back:

    docker exec -w /app backend_app python fill_sales_companies.py --undo
    docker exec -w /app backend_app python fill_sales_companies.py --undo --apply A proposal's company is also its
letterhead, so a proposal filled in here prints under that company.
"""

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import text

from app.database.postgres import SessionLocal
from app.models.app_setting import AppSetting
from app.services.hierarchy_service import HierarchyService
from app.services.sales_order_service import coordinates_orders

TABLES = {
    "sales_lead": "Lead",
    "sales_opportunity": "Opportunity",
    "sales_quotation": "Proposal",
    "sales_order": "Sales order",
}


def linked(pairs: str) -> str:
    """The one company the linked records name; records naming two are left."""
    return (
        f"select id, min(company_id::text)::uuid as company_id from ({pairs}) p "
        "where company_id is not null group by id having count(distinct company_id) = 1"
    )


def only_company_of(table: str, person: str) -> str:
    return (
        f"select x.id, min(uc.company_id::text)::uuid as company_id from {table} x "
        f"join user_companies uc on uc.user_id = x.{person} "
        "group by x.id having count(distinct uc.company_id) = 1"
    )


#: (table, where the company comes from, the select giving id and company_id)
STEPS = [
    ("sales_order", "its proposal", linked(
        "select o.id, q.company_id from sales_order o join sales_quotation q on q.quote_number = trim(o.quotation_id)")),
    ("sales_opportunity", "its proposals and orders", linked(
        "select opportunity_id as id, company_id from sales_quotation where opportunity_id is not null "
        "union all select opportunity_id, company_id from sales_order where opportunity_id is not null")),
    ("sales_lead", "its opportunity", linked(
        "select lead_id as id, company_id from sales_opportunity where lead_id is not null")),
    ("sales_opportunity", "its lead", linked(
        "select o.id, l.company_id from sales_opportunity o join sales_lead l on l.id = o.lead_id")),
    ("sales_order", "its opportunity", linked(
        "select s.id, o.company_id from sales_order s join sales_opportunity o on o.id = s.opportunity_id")),
    ("sales_lead", "the person assigned", only_company_of("sales_lead", "assigned_to_id")),
    ("sales_lead", "who created it", only_company_of("sales_lead", "creator_id")),
    ("sales_opportunity", "the person assigned", only_company_of("sales_opportunity", "assigned_to_id")),
    ("sales_opportunity", "who created it", only_company_of("sales_opportunity", "creator_id")),
    ("sales_order", "who created it", only_company_of("sales_order", "creator_id")),
]


def fill(session, company_id=None, lead_ids=None) -> list[tuple]:
    """Fill the empty companies in; [(table, id, company_id, source)].
    ``company_id`` is for ``lead_ids`` when given, else for whatever is
    still empty at the end. Does not commit."""

    changes = []

    def run(table, source, select, **params):
        rows = session.execute(text(
            f"update {table} t set company_id = s.company_id from ({select}) s "
            "where s.id = t.id and t.company_id is null returning t.id, t.company_id"
        ), params).all()
        changes.extend((table, row.id, row.company_id, source) for row in rows)
        return bool(rows)

    if lead_ids:
        run("sales_lead", "--leads", "select id, cast(:c as uuid) as company_id from sales_lead where id = any(:ids)",
            c=str(company_id), ids=lead_ids)

    # Back to the first step after every fill, so a company found from a
    # person reaches the linked records before another person is asked.
    while any(run(*step) for step in STEPS):
        pass

    if company_id and not lead_ids:
        for table in (t for t in TABLES if t != "sales_quotation"):
            run(table, "--company", f"select id, cast(:c as uuid) as company_id from {table}", c=str(company_id))
    return changes


def company_of(table: str) -> str:
    """SQL for the company a row counts under (as the app reads it)."""

    if table != "sales_quotation":
        return "company_id"
    return ("coalesce(company_id, (select o.company_id from sales_opportunity o "
            "where o.id = sales_quotation.opportunity_id))")


def share(session, company_ids) -> str:
    """Put the companies in one sales group; its name. Does not commit.
    A group one of them is already in is kept, and everyone in the others'
    groups comes along, so no group is split."""

    groups = sorted({row[0] for row in session.execute(
        text("select sales_group from companies where id = any(:ids) and sales_group is not null"), {"ids": company_ids})})
    group = groups[0] if groups else session.execute(
        text("select company_code from companies where id = :i"), {"i": company_ids[0]}).scalar_one()
    session.execute(
        text("update companies set sales_group = :g where id = any(:ids) or lower(sales_group) = any(cast(:old as text[]))"),
        {"g": group, "ids": company_ids, "old": [name.lower() for name in groups]})
    return group


def hidden_from_people(session) -> list[tuple]:
    """Who would stop seeing records of their team: [(email, company_id,
    {table: count})]. The same rule the lists use with no company picked:
    your own records always, a team member's only for a company on your
    profile or in its sales group. A business coordinator keeps every order."""

    groups = {row.id: (row.sales_group or "").strip().lower()
              for row in session.execute(text("select id, sales_group from companies"))}
    works_for = {}
    for row in session.execute(text("select user_id, company_id from user_companies")):
        works_for.setdefault(str(row.user_id), set()).add(row.company_id)
    records = []
    for table in TABLES:
        assigned = "null" if table == "sales_order" else "assigned_to_id"
        records += [(table, str(row.creator_id), str(row.assigned_to_id), row.company) for row in session.execute(text(
            f"select creator_id, {assigned} as assigned_to_id, {company_of(table)} as company "
            f"from {table} where {company_of(table)} is not null"))]

    hidden = []
    people = session.execute(text(
        "select id, email from users where is_active and not coalesce(is_super_admin, false) order by email")).all()
    for person in people:
        uid = str(person.id)
        caller = {"user_id": uid, "is_super_admin": False}
        mine = works_for.get(uid, set())
        shared = {groups[c] for c in mine if groups[c]}
        allowed = mine | {c for c, group in groups.items() if group in shared}
        team = HierarchyService.visible_user_ids(caller, session)
        coordinator = coordinates_orders(caller, session)
        lost = Counter(
            (company, table) for table, creator, assignee, company in records
            if company not in allowed and uid not in (creator, assignee)
            and (creator in team or assignee in team)
            and not (coordinator and table == "sales_order")
        )
        for company in sorted({c for c, _ in lost}, key=str):
            hidden.append((person.email, company, {t: n for (c, t), n in lost.items() if c == company}))
    return hidden


UNDO_KEY = "sales_company_fill:"


def remember(session, changes, groups_before) -> None:
    """Note what this run changed, in the same transaction, for --undo."""

    records = {}
    for table, record_id, company_id, _ in changes:
        records.setdefault(table, []).append([record_id, str(company_id)])
    if records or groups_before:
        session.add(AppSetting(key=f"{UNDO_KEY}{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}",
                               value=json.dumps({"records": records, "groups": groups_before})))
        session.flush()


def undo(session) -> Counter | None:
    """Take the last --apply back: a company is cleared only where it is
    still the one that run set. None when there is nothing to undo. Does
    not commit."""

    note = (session.query(AppSetting).filter(AppSetting.key.like(f"{UNDO_KEY}%"))
            .order_by(AppSetting.key.desc()).first())
    if note is None:
        return None
    saved = json.loads(note.value)
    restored = Counter()
    for table, rows in saved["records"].items():
        if table not in TABLES:
            raise ValueError(f"Unexpected table in the undo note: {table}")
        for record_id, company_id in rows:
            restored[table] += session.execute(text(
                f"update {table} set company_id = null where id = :i and company_id = cast(:c as uuid)"
            ), {"i": record_id, "c": company_id}).rowcount
    for company_id, group in saved["groups"].items():
        session.execute(text("update companies set sales_group = :g where id = cast(:c as uuid)"),
                        {"g": group, "c": company_id})
        restored["companies"] += 1
    session.delete(note)
    session.flush()
    return restored


def row_counts(session) -> dict:
    return {table: session.execute(text(f"select count(*) from {table}")).scalar_one() for table in TABLES}


def main() -> int:
    parser = argparse.ArgumentParser(description="Give old sales records their company.")
    parser.add_argument("--apply", action="store_true", help="save the changes (otherwise only shown)")
    parser.add_argument("--undo", action="store_true", help="take back the last --apply (add --apply to save)")
    parser.add_argument("--share", nargs="+", metavar="COMPANY", help="company names that share their sales records")
    parser.add_argument("--company", help="company name for the records nothing else decides")
    parser.add_argument("--leads", nargs="+", type=int, metavar="ID", help="with --company: only these leads (the number in #LD-123)")
    args = parser.parse_args()
    if args.leads and not args.company:
        parser.error("--leads needs --company")

    session = SessionLocal()
    try:
        if args.undo:
            restored = undo(session)
            if args.apply:
                session.commit()
            else:
                session.rollback()
            if restored is None:
                print("Nothing to undo.")
                return 0
            print("Taken back:" if args.apply else "Would take back (nothing saved, add --apply to save):")
            for table, count in restored.items():
                print(f"  - {count} {TABLES.get(table, 'company sales group')}")
            return 0

        names = {row.id: row.company_name for row in session.execute(text("select id, company_name from companies"))}
        asked = {}
        for wanted in [*(args.share or []), *([args.company] if args.company else [])]:
            matches = [cid for cid, name in names.items() if name.strip().lower() == wanted.strip().lower()]
            if len(matches) != 1:
                print(f"No single company named '{wanted}'. Companies: {', '.join(sorted(names.values()))}")
                return 1
            asked[wanted] = matches[0]

        before = row_counts(session)
        groups = {row.id: row.sales_group for row in session.execute(text("select id, sales_group from companies"))}
        shared = share(session, [asked[name] for name in args.share]) if args.share else None
        regrouped = {
            str(row.id): groups[row.id]
            for row in session.execute(text("select id, sales_group from companies"))
            if row.sales_group != groups[row.id]
        }
        changes = fill(session, asked.get(args.company), args.leads)
        hidden = hidden_from_people(session)
        after = row_counts(session)
        under = {
            table: session.execute(text(f"select {company_of(table)} as company, count(*) from {table} group by 1")).all()
            for table in TABLES
        }
        left = {
            table: [row.id for row in session.execute(
                text(f"select id from {table} where {company_of(table)} is null order by id"))]
            for table in TABLES
        }
        if any(after[table] < before[table] for table in TABLES):
            session.rollback()
            print("Records went missing while this ran, so nothing was saved. Run it again.")
            return 1
        if args.apply:
            remember(session, changes, regrouped)
            session.commit()
        else:
            session.rollback()
    finally:
        session.close()

    if shared:
        print(f"{'Now share' if args.apply else 'Would share'} sales records (group '{shared}'): {', '.join(args.share)}")
    print(("Changed:" if args.apply else "Would change (nothing saved, add --apply to save):") if changes else "Nothing to change.")
    counts = Counter((table, names[cid], source) for table, _, cid, source in changes)
    for (table, company, source), count in sorted(counts.items()):
        print(f"  + {count} {TABLES[table]} -> {company} (from {source})")

    print(f"\nRecords before -> {'after' if args.apply else 'after (if applied)'}, and where each one sits:")
    for table, label in TABLES.items():
        where = ", ".join(f"{names.get(cid, 'no company')}: {count}" for cid, count in sorted(under[table], key=lambda r: -r[1]))
        print(f"  {label}: {before[table]} -> {after[table]}   ({where or 'none'})")
    for table, ids in left.items():
        if ids:
            print(f"  ! {len(ids)} {TABLES[table]} still without a company: {', '.join(map(str, ids))}")

    if hidden:
        print("\nThese people will stop seeing some of their team's records. Add the company to them in Users if they should:")
        for email, company, lost in hidden:
            print(f"  ! {email}: {names[company]} - " + ", ".join(f"{n} {TABLES[t]}" for t, n in lost.items()))
    else:
        print("\nNobody stops seeing any record of their team.")
    if args.apply and (changes or regrouped):
        print("\nTo take this back: python fill_sales_companies.py --undo --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
