# Taking these changes to the live site

## If a deploy failed with "must be owner of table users"

The application's database user does not own the tables, so it cannot
add a column to them. Postgres requires *ownership* to ALTER a table -
`GRANT ALL` does not confer it, which is why this appears on a database
the application otherwise reads and writes happily.

**The pipeline now fixes this by itself.** Postgres runs on the deploy
host, so before touching the schema the deploy hands every table to the
application's user over a local `psql` as the postgres superuser. It
needs no password, because that connection is peer-authenticated, and it
needs doing once - the next deploy finds nothing to hand over and says
so.

That step is skipped, not failed, when the host cannot reach Postgres
that way - the deploy user has no `sudo`, or the database has moved off
this machine. Then it is one of the two manual fixes below.

### Get it back up now

If the site is already down from an earlier failed deploy, this is the
missing column; otherwise just re-run the deploy.

```sql
ALTER TABLE users ADD COLUMN IF NOT EXISTS location VARCHAR(100);
```

### If the automatic handover cannot run — pick one

**Either** add two lines to `backend/.env` on the server:

```
POSTGRES_ADMIN_USER=<a user that owns the tables, e.g. postgres>
POSTGRES_ADMIN_PASSWORD=<its password>
```

The next deploy then uses them **for schema changes only** and, as its
first act, hands every table over to the application's own user. After
that the application owns them and can add its own columns, so you can
delete those two lines again - they are needed once.

**Or** run the handover yourself, once, and never set them at all:

```sql
DO $$DECLARE r record; BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public'
  LOOP EXECUTE format('ALTER TABLE public.%I OWNER TO <app_db_user>', r.tablename);
  END LOOP; END$$;
```

Replace `<app_db_user>` with the backend's `POSTGRES_USER`.

Either way, re-run the failed deploy from the Actions tab afterwards.

### What changed in the pipeline

The deploy now migrates the database **before** the new container takes
over, where it used to build, start, and only then migrate. That
ordering was why a refused migration took the site down rather than
just failing a pipeline: the new code was already serving, against a
database missing the column it expected, so every request touching that
table returned a 500.

Now the schema is brought up to date from a throwaway container built
from the new image. If that fails the deploy stops there, the previous
container is still running, and the site stays up on the old code.

`sync_schema.py` now:

- uses the admin connection for DDL when those variables are set, and
  the ordinary one when they are not;
- hands the tables to the application's user on the first admin run, so
  the credentials stop being needed;
- runs each statement in its own transaction, where they used to share
  one - a single refusal rolled back every column added before it;
- reports a refusal as the tables and the exact SQL, not a traceback;
- still exits non-zero while anything is missing, because a missing
  column is not a degraded corner of the system, it is that table
  unusable.

---

## Read this first

`check_and_seed_db.py` runs on every deploy, and until now its `else`
branch reset the super admin's password back to `password123` - a value
committed to this repository - and forced the account active again. So on
the live site that credential works, changing it did not survive the next
release, and switching the account off did not either.

That branch no longer touches the password or the active flag. **After
the next deploy, sign in as the super admin and change the password.**
Until then it is still the published one.

A fresh database takes its first password from `SUPERADMIN_PASSWORD` if
that is set, and warns on the console when it falls back to the default.

---

## What a push to main now does by itself

The pipeline runs, in order:

| Script | When | What it settles |
|---|---|---|
| `sync_schema.py` | before switchover | tables and columns - `sales_warranty_term`, `users.location` |
| `apply_crm_workflow_schema.py` | before switchover | the workflow tables |
| `check_and_seed_db.py` | after | the sales roles and the super admin |
| `apply_release_setup.py` | after | **menus, warranty terms, the Founder role and its place above the CEO, the `sales_approval.manage` permission, and - once - the sales orders already waiting for approval and the orders with nobody assigned** |

So the Reporting Chart and Warranty Terms appear in Masters, the Founder
exists and outranks the CEO, Sales Order Approval gets its own tick on
Roles & Access (given to nobody), and every sales order still waiting for
approval is moved onto the advance payment rule - all from the push, with
nothing to remember.

`apply_release_setup.py` is idempotent and reports what it did.

**Order matters: deploy the frontend first, then the backend - and do the
two back to back, outside working hours.**

- The backend no longer sends `instock` to anyone who may not see it, and a
  browser tab still running the old frontend reads a missing figure as zero
  and shows every product as out of stock until it is reloaded. That is why
  the frontend goes first.
- The new order form reads `/orders/assignees` and will not save without
  Assigned To. Until the backend is live that call fails, so **nobody can save a
  new or edited sales order between the frontend going live and the backend going
  live** (a few minutes). Merge the backend as soon as the frontend pipeline is
  green.
- A tab that was open on the old frontend posts a free-text Assigned To that the
  new backend refuses ("Assigned To is required..."). Tell people to refresh the
  page after the deploy; nothing is lost, the order just has to be saved again.

**The "Pending orders" step writes to real people.** It works out again, from
each order's own advance, who an order waiting for approval is with now; an
order whose steps change is written to the approver it is now with, and one
whose every required step is already signed is approved and released. It runs
once (a marker setting stops a later deploy from doing it again after somebody
has changed the lists on Masters). To see what it would do first, change
nothing and send nothing, see "Looking before you deploy" just below.

If any order fails the step fails, is not marked done, and says which.

### Looking before you deploy

The two dry runs, `--preview-pending` and `--preview-unassigned`, exist only in
the new code. **Never run `apply_release_setup.py` on the live container before
the deploy** (`saas_backend` is still the old code: it does not know the flags,
ignores them, and runs its release steps for real).

*The quick look - works on the live database today, changes nothing.* On the
server, as the postgres user:

```bash
sudo -u postgres psql -d <database name>   # POSTGRES_DB in /var/www/saas/backend/.env
```

```sql
-- orders waiting for approval: the ones the "Pending orders" step will re-route
SELECT count(*) FROM sales_approval WHERE document_type = 'SALES_ORDER' AND status = 'PENDING';
-- orders with nobody assigned: the ones the "Unassigned orders" step will give to their creator
SELECT count(*) FILTER (WHERE coalesce(trim(creator_name), '') <> '') AS will_be_given,
       count(*) FILTER (WHERE coalesce(trim(creator_name), '') = '')  AS left_as_they_are
FROM sales_order WHERE coalesce(trim(assigned_to), '') = '';
```

*The exact dry run - from the new code, without touching the live container.* This
builds the new image on the side and runs the script in a throwaway container
with the live container's own settings (it mirrors how the pipeline runs
`sync_schema.py`):

```bash
cd /var/www/saas/backend
git fetch origin vikas                       # fetch only: the working folder is not changed
rm -rf /tmp/crm-new && mkdir /tmp/crm-new && git archive origin/vikas | tar -x -C /tmp/crm-new
docker build -t crm-preview /tmp/crm-new
( umask 077; docker inspect saas_backend --format '{{range .Config.Env}}{{println .}}{{end}}' > /tmp/crm.env )   # holds the live passwords: only you can read it
NET=$(docker inspect saas_backend --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}')
docker run --rm --env-file /tmp/crm.env --network "$NET" --add-host host.docker.internal:host-gateway \
  crm-preview python apply_release_setup.py --preview-pending
docker run --rm --env-file /tmp/crm.env --network "$NET" --add-host host.docker.internal:host-gateway \
  crm-preview python apply_release_setup.py --preview-unassigned
rm -f /tmp/crm.env; rm -rf /tmp/crm-new; docker rmi crm-preview
```

Both print what they would do and end with "Nothing was changed" (the first
sends no mail). Neither has been run against the live server from here - they
were run against the development database - so read the first lines of output
before relying on them, and stop if anything looks unfamiliar.

**Assigned To.** The order form now starts on the person signed in and offers
only them and the people below them; it is required, and the server refuses a
name outside that list. Orders raised before this have the old free-text value,
often empty ("Unassigned" on every list). The "Unassigned orders" step gives
each of those to the person who raised it, once (a marker setting), and never
over a name somebody typed. An order whose raiser is not recorded is left as it
is. Nothing to run by hand; it reports how many it gave. To see first, see
"Looking before you deploy" above.

Assigned To is stored as a name, and other parts of the app find the person
behind it by that name. So the server refuses to assign an order to somebody
whose name another active person also has, and asks for the names to be made
different first. Check the live database for such pairs before the deploy:

```sql
SELECT lower(trim(coalesce(first_name,'') || ' ' || coalesce(last_name,''))) AS name, count(*)
FROM users WHERE is_active GROUP BY 1 HAVING count(*) > 1;
```

(None on the development database.)

**The person an order is assigned to can open it, and fill it in while it is a
draft.** An order's assignee is stored as a person, in a new nullable column
`sales_order.assigned_to_id` (added by `sync_schema.py` before the switchover,
like any new column - see the table-ownership notes at the top if a deploy ever
stops there). The assignee sees the order in their list and on its page at every
stage, reads its history and attachments, and is told about what happens on it.
While it is a draft they work it as its creator would: edit it, log on it and
send it for approval. Once it has been sent for approval, or is past it, it is
read-only to them (the page leaves its Edit controls off): the creator, and
those above, still change it, and an edit sends it back to Draft as ever. It is
never theirs to delete: only its creator, those above the creator and a super
admin can. Who has to sign is worked out for the person who raised it, and the
history says who sent it up - but never fewer signatures than the assignee's own
authority needs, so a Founder's or CEO's order handed to an Area Manager cannot
be changed and confirmed by the Area Manager alone. They can hand it on only to
themselves or the people below them. Access follows
the account, never the name, so sharing or taking somebody's name gives nothing.
Orders raised before this have no id and stay as they were (creator and those
above only): the deploy step gives an order its creator's id only where it fills
in a blank assignee, and a name somebody once typed is not turned into access on
a guess.

**Three lookup routes are gone and two are narrowed.** `GET /users/by-roles`,
`GET /users/{id}/role-ids` and `GET /users/names` answered anybody, with or
without a login, and nothing in the frontend or the scripts calls them, so they
were removed. (The only mention left is the fallback in
`app/utils/user_names.py`, written for a split deployment with a separate auth
service; this deployment reads names straight from its own users table and
never reaches it, and in a split one it now silently finds no name.) `GET /roles/` now returns only the
roles below the caller (the same answer as `GET /rbac/roles`; a super admin
still sees every role), and `POST /roles/` is the super admin's, as
`POST /rbac/roles` already was. If something outside this repository called any
of them, it will now get a 404 or a 405.

**Older leaks are closed.**

- *Names.* Older orders and every proforma invoice find a person by name (the bell,
  the customer's owner), so taking a colleague's name used to hand over their
  notifications and customers. A name is now refused when it equals another
  person's full name (somebody who has left counts: an older record may still name
  them), or when a colleague's whole name is typed into the first-name box.
  Two people sharing only a first name is fine. It is asked on `PUT /profile/`, and
  - for anyone who is not a super admin - when creating or editing a user, in the
  bulk upload (said in the preview, and again when applied) and when switching
  somebody back on. A super admin can still set up a real namesake. Saving the name
  you already have is never refused, so the two accounts on live called "Super
  Admin" can still change their phone; the profile page now shows the reason.
  The guard, the bell and the customer's owner compare names one way
  (`app/core/names.py`: Unicode-folded, case-folded, invisible characters and spacing
  removed), so a spelling trick that passes the guard does not then match in the bell.
  Other lookups by name (the lead and customer imports, the proforma invoice's free-text
  Assigned To) are older and unchanged. The check and the write run under one database
  lock, so two people cannot take the same free name at once (a bulk-upload preview does
  not take it). There is no unique
  index on names: it would also stop a super admin's namesake, and live already holds
  two accounts called "Super Admin".
- *Adding a user.* `POST /users/` needs `user.create` itself. The permission map
  used to read `user.read` as `user.create`, so any role that could see Accounts
  could add people, although the Add User button is only offered to a super admin.
  Roles that merely read users can no longer. (The same "create includes read"
  shape remains for workflows, product types and category groups.)
- *Stock.* `GET /fulfilment/orders/{id}` no longer sends the shelf figures
  (`stock`, `stock_movements`) to whoever raised the order: they are sent to the
  CEO, the Founder, a super admin and holders of the Production or Logistics desk
  role while that desk's tick (`production_desk.read`, `logistics_desk.read`) is on;
  everybody else gets `stock_visible: false` and no stock keys. The stage letter
  that goes back to an order's owner (on hold, cancelled, delivered...) no longer
  carries "left in stock" lines - only the letters to the Production and Logistics
  desks do. A warehouse clerk holding `dispatch.read` gets "not found" for an
  order that is still a draft, waiting for approval or cancelled (availability,
  reserve, create dispatch); approved orders are unchanged. A clerk can still release
  stock reserved for an order that has since been sent back for approval, and a
  dispatch order cannot be committed - goods cannot leave - while its order is a
  draft, waiting for approval or cancelled. Not changed: any clerk with the dispatch
  ticks can open an approved order of any company, and a reopened order keeps its
  reservations and open dispatch orders until somebody releases or cancels them.

**Access now follows the account, not the login token.** Every request reads
the person's permissions and super-admin flag from the database (one extra
query), so a tick taken off a role - or a super admin made ordinary - stops
working on the next click rather than when their token runs out, and a tick
given works at once. Nobody has to sign in again. Check Roles & Access once
after the deploy: anything that only ever worked because an old token carried
it is gone.

**The Inventory page needs its own tick.** The stock list, the pictures and the
labels (`GET /inventory/items` and its `/image` and `/label`) now require
`inventory.read` as ticked on Roles & Access. Having the sales menu no longer
reads them. The Add Product pickers (`/inventory/catalogue`) are unchanged.
Before deploying, look at which roles should have the Inventory page and tick it
for them; on the development database only the Inventory role holds it. On the
live database:

```sql
SELECT r.role_name, bool_or(p.permission_name = 'inventory.read') AS has_inventory_page,
       bool_or(p.permission_name = 'sales.menu') AS has_sales_menu
FROM roles r
LEFT JOIN role_permissions rp ON rp.role_id = r.id
LEFT JOIN permissions p ON p.id = rp.permission_id
GROUP BY r.role_name ORDER BY r.role_name;
```

A role with `has_sales_menu` and not `has_inventory_page` is one that used to read
stock this way and will not now. Tick `inventory.read` on Roles & Access for the
ones that should keep it, before or straight after the deploy; nothing else needs
signing in again.

---

## The three things a push cannot do

**1. The people.** Accounts, their locations and who reports to whom are
data, not code. Run the import against the live site from a machine that
can reach it - see step 6. Until that is done the Reporting Chart draws
whoever is already there, which on a fresh production database is the
seeded demo team.

**2. The warranty rate migration.** It is destructive and carries data
across, so it stays a decision made with a dry run in front of you - see
step 4.

**3. The CRM Address.** One field in Masters - see step 7. Without it
every link in an approval email points at whatever `FRONTEND_URL` the
server was started with.

---

Everything below has been run against the development database. The
numbered steps are the ones the pipeline does not do.

## 1. Schema — only if applying by hand

The pipeline does this. Here for a database the pipeline has not
touched.

```bash
docker exec -w /app backend_app python -c "
from app.database.base import Base
from app.database.postgres import engine
import app.models  # registers every model
Base.metadata.create_all(bind=engine)
print('schema synced')
"
```

This adds:

| What | Where |
|---|---|
| `sales_warranty_term` | new table — the warranty lengths |
| `users.location` | new column |

`users.location` is nullable, so existing accounts are unaffected until
somebody fills it in.

---

## 2. The Founder role — somebody has to hold it

`apply_release_setup.py` creates the role on deploy and places it above
the CEO. What it cannot do is decide who the founder is.

**Give somebody the role**, or orders needing founder approval queue
with nobody to action them. On the development database that is Darpan
Sethi; on the live one, create or pick whoever it should be and assign
the Founder role from Users.

---

## 3. The discount bands — no longer used

Who signs a sales order now follows from the advance payment in its payment
terms (the AVP then the CEO with an advance, the Founder with none), and the
two lists are set on Masters › Sales Order Approval by whoever holds the
`sales_approval.manage` tick. The discount bands below are no longer read to
route an order and nothing seeds them; `GET /approvals/matrix` still shows
what is stored. Kept for reference in case a database still carries them:

```bash
docker exec -w /app backend_app python -c "
import json
from app.database.postgres import SessionLocal
from app.models.app_setting import AppSetting

db = SessionLocal()
bands = [
    {'role': 'AVP',     'to_percent': 10.0},
    {'role': 'CEO',     'to_percent': 20.0},
    {'role': 'Founder', 'to_percent': None},
]
row = db.query(AppSetting).filter(AppSetting.key == 'discount_bands').first()
if row:
    print('was:', row.value)
    row.value = json.dumps(bands)
else:
    db.add(AppSetting(key='discount_bands', value=json.dumps(bands)))
db.commit()
print('now:', json.dumps(bands))
"
```

There is no longer a screen that writes them.

---

## 4. Warranty rates — the lossy one, so dry-run it

Under the old model one rate applied to the whole catalogue. It is now
held per product, because five years on a panel and five years on a
camera are different undertakings.

```bash
docker exec -w /app backend_app python migrations/drop_warranty_term_rates.py --dry-run
```

It prints what the columns hold and how many products would receive them.
Then:

```bash
docker exec -w /app backend_app python migrations/drop_warranty_term_rates.py
```

It carries each term's old rate onto every product that has no figure of
its own, and only then drops the columns — so the move is lossless. A
product that already carries its own rate keeps it, because that is the
newer answer. Running it twice says there is nothing to do.

---

## 5. The menus

```bash
docker exec -w /app backend_app python -c "
from app.database.postgres import SessionLocal
from app.services.menu_service import MenuService
db = SessionLocal()
MenuService.ensure_default_menus(db)
print('menus synced')
"
```

Adds Masters › Warranty Terms and Masters › Reporting Chart.

---

## 6. The staffing sheet

Only if the live database does not already have these people.

```bash
export CRM_ADMIN_EMAIL='your-admin@qonevo.in'
read -rs CRM_ADMIN_PASSWORD && export CRM_ADMIN_PASSWORD

python3 import_users_from_sheet.py "Employees Details.xlsx" \
  --base-url https://synergy-sync.com/api/v1 \
  --out ~/live_credentials.csv
```

Run it from a machine that can reach the site, not from inside the
container. It refuses the seeded local admin against any non-local host
and makes you type the hostname to confirm.

`--dry-run` first. It creates accounts, sets each person's location and
points them at their L1. An account that already exists is not skipped:
anything the sheet carries and the account lacks is filled in, and
nothing already set is overwritten.

The passwords it generates are real credentials. Hand them out, have
everyone change theirs, then delete the file.

---

## 7. Where the emails point

Masters › Company Profile › **CRM Address**. Set it to
`https://synergy-sync.com`.

Every link in an approval or notification email is built from this. Until
it is set the links come from the server's `FRONTEND_URL`, which on a
laptop is `localhost` — a link nobody receiving the email can open.

---

## 8. One-click approval from the email

Nothing to run. An approval email now carries **Approve** and **Reject**
beside the Open link, and clicking one decides it without signing in.

What that link can and cannot do:

- It is signed with the server's `JWT_SECRET_KEY`, so it cannot be
  composed by anybody who did not get the email.
- It carries one approval, one step of it, one person and one decision.
- It is spent the moment that step is decided, so a forwarded email
  approves nothing.
- It expires after seven days.
- It only ever goes to somebody who actually holds the role the step
  names - the AVP, the CEO, the founder. Where the reporting line has a
  gap and the request falls back to the super admins, they get no
  buttons and open the CRM as before.
- It does not sign anybody in. It decides that one request and nothing
  else.
- The decision is recorded as "Decided from the approval email."

If you would rather not have it, the buttons disappear by removing the
`decisions=` argument where the letter is built in
`app/services/approval_service.py`.

---

## Afterwards, worth checking

- Sign in as somebody on the sales floor and confirm Masters shows
  **Reporting Chart** and nothing else.
- Masters › Reporting Chart draws the tree, with the founder at the top.
- Raise a sales order at 25% and confirm it is refused at Confirmed, and
  that the refusal names AVP, CEO and Founder.
- Raise a dealer order with no discount and confirm it is held for the
  founder.
- A proposal at any discount should save as a draft and need no approval.
- On a new sales order, Assigned To starts on you and lists only you and the
  people below you. As an Area Manager it lists only you.
- As the CEO, the Founder or a super admin, open an approved order: the
  products table has an In Stock column. As an AVP it does not.
- As the business coordinator: an order on 30% terms cannot be accepted
  until the full advance is entered; an order on 0% accepts 0 and goes on to
  Accounts.
- Try to send somebody else's order for approval as their peer: it is refused.
  As their Zonal Head, AVP or the CEO it goes up with the Area Manager's chain
  (AVP then CEO) and the order's history says who sent it.
- Open an order as the CEO, change a quantity: the In Stock column and the
  Download button are still there afterwards.
- As a Zonal Head, assign a new order to one of their Area Managers: that Area
  Manager finds it in their list, opens it and reads its history, and is refused
  if they try to edit it. The Area Manager's colleague cannot open it.
