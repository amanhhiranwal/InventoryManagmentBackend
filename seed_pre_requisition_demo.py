"""Demo records for the Pre-Requisition and Purchase Requisition screens.

Walks real requests to every stage through the API, as the people who would
do each step - so everything is made exactly as the screens make it and the
rules (approval chain by amount, stock held in the store, who may confirm
the goods) all apply. Needs the demo people of seed_procurement_demo.py;
it adds two more employees, one of them in Makerspace Masters.

  What each person sees
    Ravi, Dev, Asha  employees: their own pre-requisitions, in every state
    Asha             in Makerspace Masters, so her records carry that company
    Meera            their reporting manager: "To Approve" on Pre-Requisitions
    Kiran, Neha      procurement: every approved request, to allocate stock
                     and raise purchase requisitions; the Purchase
                     Requisition list; Neha is Kiran's approver
    Sunil, Anita, Vikram   the department head, Accounts and Founder steps
                     of the larger purchase requisitions

  Pre-requisitions (RE-)               Purchase requisitions (PR-)
    draft, sent to the manager           draft, sent (3 steps), half-approved,
    waiting on the manager (x3)          approved by all four steps, rejected
    rejected by the manager              three raised by procurement itself
    approved, untouched (New)
    stock allotted, no PR yet
    PR in draft
    closed: goods received
    waiting for the requester to confirm the goods
    cancelled

Two requests are taken all the way through the store, which really issues
one laptop each (the stock leaves Noida Store).

Run once, after the old records were cleared:

    docker exec -w /app backend_app python seed_pre_requisition_demo.py

The sign-in password of every demo person is TEAM_PASSWORD in
seed_sales_team.py.
"""

import sys
from datetime import date, timedelta

from sqlalchemy import text

from seed_procurement_demo import ADMIN, DEPARTMENT, email, must, settle
from seed_sales_team import TEAM_PASSWORD, api, login, rows

TODAY = date.today()
SYNERGY, MAKERSPACE = "synergy global", "makerspace"

#: Two more employees, reporting to Meera: key -> (first, last, id, location, company)
EXTRA = {
    "dev": ("Dev", "Employee (Demo)", "DEMO-011", "Delhi", SYNERGY),
    "asha": ("Asha", "Employee (Demo)", "DEMO-012", "Bengaluru", MAKERSPACE),
}

PANEL_75 = {"product_name": '75" Interactive Flat Panel SPX', "sku": '75" SPX-3576', "category": "Interactive Flat Panel",
            "specification": "Interactive Flat Panel - 75 inches"}
PANEL_75_CVT = {"product_name": '75" Interactive Flat Panel CVT', "sku": '75" SPX-CVT9679', "category": "Interactive Flat Panel",
                "specification": "Interactive Flat Panel - 75 inches, 4K"}
PANEL_65 = {"product_name": '65" Interactive Flat Panel CPX', "sku": '65" CPX-YS 3576', "category": "Interactive Flat Panel",
            "specification": "Interactive Flat Panel - 65 inches"}
PANEL_86 = {"product_name": '86" Interactive Flat Panel SPX', "sku": '86" SPX-LANGOV100', "category": "Interactive Flat Panel",
            "specification": "Interactive Flat Panel - 86 inches"}
LAPTOP = {"product_name": "Laptop i7 16GB / 512GB", "sku": "LAPTOP-I7-16GB-512GB-92E5", "category": "Laptop",
          "specification": "Core i7, 16 GB RAM, 512 GB SSD"}
OPS = {"product_name": "OPS module i7 13th Gen", "sku": "OPS-I7-13G ASIAN NON ASSEMBLED", "category": "OPS",
       "specification": "Core i7 13th Gen, slot-in module"}
MOUNT = {"product_name": "Wall mount for interactive panel", "category": "Accessories", "specification": "Heavy duty, up to 86 inches"}
HDMI = {"product_name": "HDMI cable 5 m", "category": "Accessories", "specification": "HDMI 2.0, 5 metres"}
MARKERS = {"product_name": "Whiteboard marker set", "category": "Stationery", "specification": "Box of 12, assorted"}
CLICKER = {"product_name": "Presentation clicker", "category": "Accessories", "specification": "Wireless, 2.4 GHz"}
STAND = {"product_name": "Laptop stand", "category": "Accessories", "specification": "Aluminium, adjustable"}
DESK = {"product_name": "Standing desk", "category": "Furniture", "specification": "Electric, 140 x 70 cm"}
CABLE = {"product_name": "Cat6 cable box (305 m)", "category": "Networking", "specification": "Cat6 UTP, 305 m"}


def line(product: dict, quantity: int) -> dict:
    return {**product, "quantity": quantity, "uom": "Nos"}


class Demo:
    def __init__(self):
        self.admin = login(*ADMIN)
        self.tokens: dict[str, str] = {}
        self.by_id: dict[str, str] = {}
        self.used_serials: set[str] = set()
        self.made: list[tuple[str, str, str]] = []

    # ------------------------------------------------------------------ people
    def sign_in(self, key: str) -> str:
        token = login(email(key), TEAM_PASSWORD)
        self.tokens[key] = token
        self.by_id[must(api("get", "/auth/me", token), f"who {key} is")["user_id"]] = key
        return token

    def add_people(self) -> dict:
        roles = {r["role_name"]: r["id"] for r in rows(api("get", "/rbac/roles", self.admin))}
        companies = {c["company_name"].lower(): c["id"] for c in rows(api("get", "/companies/", self.admin, params={"size": 200}))}
        company = lambda marker: next(i for name, i in companies.items() if marker in name)
        department = next(d for d in rows(api("get", "/departments", self.admin)) if d["name"] == DEPARTMENT)
        manager = must(api("get", "/auth/me", login(email("manager"), TEAM_PASSWORD)), "Meera")["user_id"]
        for key, (first, last, code, place, home) in EXTRA.items():
            user = must(api("post", "/users/", self.admin, json={
                "first_name": first, "last_name": last, "email": email(key), "password": TEAM_PASSWORD,
                "phone_number": "9000000099", "employee_id": code, "role_ids": [roles["Employee"]],
                "company_ids": [company(home)], "reports_to_id": manager, "department_id": department["id"],
            }), f"user {first}")
            settle(user["id"])
            print(f"  {first} {last:18s} {email(key)}  ({'Makerspace Masters' if home == MAKERSPACE else 'Synergy Global'}, {place})")
        # Where each person works, as the lists show it under their e-mail.
        from app.database.postgres import SessionLocal

        with SessionLocal() as db:
            for key, place in {"employee": "Noida", "manager": "Noida", "buyer": "Noida", **{k: v[3] for k, v in EXTRA.items()}}.items():
                db.execute(text("update users set location = :p where email = :e"), {"p": place, "e": email(key)})
            db.commit()
        return {"synergy": company(SYNERGY), "makerspace": company(MAKERSPACE)}

    # ---------------------------------------------------------------- requests
    def raise_request(self, who: str, kind: str, items: list[dict], company: str, *, priority="NORMAL",
                      project=None, send=True, days=10, label: str) -> dict:
        body = {"purchase_type": kind, "priority": priority, "company_id": company,
                "required_by": (TODAY + timedelta(days=days)).isoformat(), "items": items, "submit": send}
        if project:
            body["project_id"] = project
        pr = must(api("post", "/purchase-requisitions", self.tokens[who], json=body), label)
        self.made.append((pr["pr_number"], who, label))
        return pr

    def decide(self, pr: dict, how: str, remarks: str, *, by="manager") -> dict:
        return must(api("post", f"/purchase-requisitions/{pr['id']}/decision", self.tokens[by],
                        json={"decision": how, "remarks": remarks}), f"{how} {pr['pr_number']}")

    def serials(self, sku: str, count: int, company: str) -> list[str]:
        from app.database.postgres import SessionLocal

        with SessionLocal() as db:
            found = [r[0] for r in db.execute(text(
                "select serial_no from stock_serial where company_id = :c and sku = :s and status = 'IN_STOCK' "
                "order by id limit 80"), {"c": company, "s": sku}) if r[0] not in self.used_serials]
        if len(found) < count:
            raise SystemExit(f"Not enough serial-numbered units of {sku} in stock for the demo.")
        self.used_serials.update(found[:count])
        return found[:count]

    def allocate(self, pr: dict, quantities: list[int], remarks: str) -> dict:
        """Hold stock for the lines, in order; 0 leaves a line to be bought."""
        stock = must(api("get", f"/procurement/requisitions/{pr['id']}/stock", self.tokens["buyer"]), "stock check")
        lines, store = [], None
        for want, row in zip(quantities, stock):
            if not want:
                continue
            store = store or row["stores"][0]["warehouse_id"]
            lines.append({"requisition_item_id": row["requisition_item_id"], "quantity": want,
                          "serials": self.serials(row["sku"], want, pr["company_id"]) if row["has_serials"] else []})
        return must(api("post", f"/procurement/requisitions/{pr['id']}/allocation", self.tokens["buyer"],
                        json={"warehouse_id": store, "remarks": remarks, "lines": lines}), f"allocate {pr['pr_number']}")

    def purchase(self, pr: dict, prices: dict[int, float], store: str, *, send=False, remarks=None) -> dict:
        """Raise the PR for what stock does not cover; price the lines by position."""
        raised = must(api("post", f"/procurement/requisitions/{pr['id']}/purchase", self.tokens["buyer"]), "raise PR")
        buying = [i for i in raised["items"] if i["to_procure"] > 0]
        body = [{"id": item["id"], "est_unit_price": prices[position], "tax_percent": 18, "delivery_location_id": store}
                for position, item in enumerate(raised["items"]) if item["to_procure"] > 0 and position in prices]
        assert body or not buying
        saved = must(api("put", f"/procurement/requisitions/{pr['id']}/purchase", self.tokens["buyer"], json={"items": body}), "price PR")
        if send:
            saved = must(api("post", f"/procurement/requisitions/{pr['id']}/purchase/submit", self.tokens["buyer"],
                             json={"remarks": remarks}), "send PR")
        return saved

    def approve_steps(self, pr: dict, steps: int, remarks: str):
        """The people the chain names decide, one step at a time."""
        for _ in range(steps):
            now = must(api("get", f"/purchase-requisitions/{pr['id']}", self.admin), "read PR")
            waiting = now.get("waiting_on")
            if not waiting:
                return
            who = next((self.by_id[i] for i in waiting["approver_ids"] if i in self.by_id), None)
            token = self.tokens[who] if who else self.admin
            must(api("post", f"/purchase-requisitions/{pr['id']}/purchase/decision", token,
                     json={"decision": "APPROVE", "remarks": remarks}), f"approve {pr['pr_number']}")

    def issue(self, pr: dict):
        """The store hands the held stock over: really posted, so it leaves the shelf."""
        from app.database.postgres import SessionLocal

        with SessionLocal() as db:
            doc = db.execute(text("select id from stock_document where requisition_id = :r and status = 'SUBMITTED'"),
                             {"r": pr["id"]}).scalar()
        must(api("post", f"/stock/department-issues/{doc}/approve", self.admin), f"store issue for {pr['pr_number']}")

    def direct(self, items: list[dict], prices: list[float], company: str, store: str, *, send: bool, label: str,
               kind="STOCK", days=14) -> dict:
        body = {"purchase_type": kind, "priority": "NORMAL", "company_id": company, "submit": send,
                "required_by": (TODAY + timedelta(days=days)).isoformat(),
                "items": [{**item, "quantity": q, "uom": "Nos", "est_unit_price": price, "tax_percent": 18,
                           "delivery_location_id": store} for (item, q), price in zip(items, prices)]}
        pr = must(api("post", "/procurement/purchase-requisitions", self.tokens["buyer"], json=body), label)
        self.made.append((pr["purchase_number"], "buyer", label))
        return pr


def build() -> int:
    from app.database.postgres import SessionLocal

    with SessionLocal() as db:
        if db.execute(text("select count(*) from users where email = :e"), {"e": email("employee")}).scalar() == 0:
            raise SystemExit("Run seed_procurement_demo.py first: the demo people are not there.")
        if db.execute(text("select count(*) from purchase_requisition r join users u on u.id = r.requested_by "
                           "where u.email like 'demo.%' and (r.pr_number like 'RE-%' or r.purchase_number = r.pr_number)")).scalar():
            raise SystemExit("There are already demo requisitions. Clear them first; this makes a fresh set.")

    demo = Demo()
    print("More demo people:")
    companies = demo.add_people()
    for key in ("employee", "manager", "head", "buyer", "proc_head", "accounts", "founder", *EXTRA):
        demo.sign_in(key)
    synergy, makerspace = companies["synergy"], companies["makerspace"]
    meta = must(api("get", "/purchase-requisitions/meta", demo.tokens["buyer"]), "form lists")
    store = next(w["id"] for w in meta["warehouses"] if w["company_id"] == synergy)

    print("Projects:")
    projects = {}
    for name, budget in (("Hail-Mary Smart Classroom", 1200000), ("Campus Rollout Phase 2", 2500000)):
        projects[name] = must(api("post", "/projects", demo.admin, json={"name": name, "company_id": synergy, "budget": budget}), name)
        print(f"  #{projects[name]['project_code']}  {name}  budget {budget:,}")
    hail, campus = projects["Hail-Mary Smart Classroom"]["id"], projects["Campus Rollout Phase 2"]["id"]

    print("Pre-requisitions:")
    ravi, dev, asha = "employee", "dev", "asha"

    demo.raise_request(ravi, "STOCK", [line(PANEL_65, 2), line(CLICKER, 2)], synergy, send=False, label="a draft Ravi has not sent")
    demo.raise_request(ravi, "PROJECT", [line(PANEL_75, 4), line(MOUNT, 4)], synergy, project=hail, priority="HIGH",
                       label="waiting on Meera (project)")
    demo.raise_request(dev, "PRODUCTION", [line(OPS, 3), line(HDMI, 10)], synergy, label="waiting on Meera (production)", days=7)
    demo.raise_request(asha, "STOCK", [line(MARKERS, 20)], makerspace, label="waiting on Meera (Makerspace)", days=6)

    gone = demo.raise_request(ravi, "STOCK", [line(DESK, 3)], synergy, label="sent back by Meera")
    demo.decide(gone, "RETURN", "Not in this quarter's budget; ask again next month.")

    new = demo.raise_request(ravi, "STOCK", [line(LAPTOP, 2)], synergy, priority="HIGH", label="approved, untouched (New)", days=12)
    demo.decide(new, "APPROVE", "Approved.")
    new_asha = demo.raise_request(asha, "STOCK", [line(STAND, 5)], makerspace, label="approved, untouched (Makerspace)", days=9)
    demo.decide(new_asha, "APPROVE", "Approved.")

    allot = demo.raise_request(dev, "PROJECT", [line(PANEL_65, 3)], synergy, project=campus, label="stock allotted, no PR yet", days=15)
    demo.decide(allot, "APPROVE", "Approved for the campus rollout.")
    demo.allocate(allot, [2], "Two panels are free in the Noida store; the third is to be bought.")

    draft_pr = demo.raise_request(ravi, "PROJECT", [line(PANEL_75, 3), line(MOUNT, 3)], synergy, project=hail, priority="HIGH",
                                  label="PR raised, in draft", days=18)
    demo.decide(draft_pr, "APPROVE", "Approved.")
    demo.allocate(draft_pr, [2, 0], "Two panels from stock; the mounts are bought.")
    demo.purchase(draft_pr, {0: 215000, 1: 3800}, store)

    closed = demo.raise_request(ravi, "STOCK", [line(LAPTOP, 1)], synergy, label="closed: goods received", days=5)
    demo.decide(closed, "APPROVE", "Approved.")
    demo.allocate(closed, [1], "One laptop in stock.")
    demo.issue(closed)
    must(api("post", f"/purchase-requisitions/{closed['id']}/received", demo.tokens[ravi],
             json={"remarks": "Laptop received, thank you."}), "goods received")

    waiting = demo.raise_request(dev, "STOCK", [line(LAPTOP, 1)], synergy, label="issued, waiting for Dev to confirm", days=5)
    demo.decide(waiting, "APPROVE", "Approved.")
    demo.allocate(waiting, [1], "One laptop in stock.")
    demo.issue(waiting)

    cancelled = demo.raise_request(dev, "PRODUCTION", [line(OPS, 2)], synergy, label="cancelled by Dev", days=20)
    must(api("post", f"/purchase-requisitions/{cancelled['id']}/cancel", demo.tokens[dev],
             json={"remarks": "The order was moved to next month."}), "cancel")

    print("Purchase requisitions from pre-requisitions:")
    sent = demo.raise_request(dev, "STOCK", [line(PANEL_86, 2)], synergy, priority="HIGH", label="PR sent: manager, head, Accounts", days=16)
    demo.decide(sent, "APPROVE", "Approved.")
    demo.allocate(sent, [0], "Nothing free in this size; buy both.")
    demo.purchase(sent, {0: 240000}, store, send=True, remarks="Quotes are with the vendors; this is the budget estimate.")
    demo.approve_steps(sent, 1, "Within the department's budget.")

    # A PR above the top band: the Founder signs too.
    big = demo.raise_request(ravi, "PROJECT", [line(PANEL_75_CVT, 4)], synergy, project=campus, priority="HIGH",
                             label="PR approved by all four steps", days=21)
    demo.decide(big, "APPROVE", "Approved.")
    demo.allocate(big, [1], "One panel in stock; the other three are bought.")
    demo.purchase(big, {0: 220000}, store, send=True, remarks="Three panels for the campus rollout.")
    demo.approve_steps(big, 4, "Approved.")

    refused = demo.raise_request(dev, "STOCK", [line(LAPTOP, 4)], synergy, label="PR rejected", days=14)
    demo.decide(refused, "APPROVE", "Approved.")
    demo.allocate(refused, [0], "Buy all four.")
    demo.purchase(refused, {0: 62000}, store, send=True, remarks="Four laptops for the new batch.")
    must(api("post", f"/purchase-requisitions/{refused['id']}/purchase/decision", demo.tokens["proc_head"],
             json={"decision": "REJECT", "remarks": "Price is higher than the rate contract; get a fresh quote."}), "reject PR")

    print("Purchase requisitions raised by procurement:")
    demo.direct([(HDMI, 20)], [450], synergy, store, send=False, label="procurement's own: draft")
    demo.direct([(MARKERS, 30)], [220], synergy, store, send=True, label="procurement's own: sent")
    approved = demo.direct([(CABLE, 5)], [4500], synergy, store, send=True, label="procurement's own: approved")
    demo.approve_steps(approved, 1, "Go ahead.")

    print(f"\nMade {len(demo.made)} records:")
    for number, who, label in demo.made:
        print(f"  {number:15s} {who:10s} {label}")
    print("\nSign in with the e-mails above (demo.<name>@mailinator.com); the password is TEAM_PASSWORD in seed_sales_team.py.")
    return 0


if __name__ == "__main__":
    sys.exit(build())
