# Accounting

The `accounting` app tracks the **points** and **study credits** each lab holds. It includes a ledger, where every change to a balance is recorded as a row in `LedgerEntry`, and those rows are never edited or deleted. The ledger entries are associated with 'lots' (batches of points/credits), since these may have different terms (e.g. costs, expiration dates) and/or scopes (e.g. points that can only be used for a specific study).

- A **lot** (`Lot`) is one batch of points or credits given to a lab. This might be a points top-up, a membership allowance, or a single study purchase. When a new lot is created, it will add at least one ledger row: granted lots first appear in the ledger with a GRANT row, and deficit lots first appear in the ledger with a CONSUME row.
- A **ledger entry** (`LedgerEntry`) is one movement against a lot. A lot's balance is the sum of its entries.

The lots and ledger entries are associated with only one of these units:

- **Study credits** always belong to the lab.
- **Points** are either *unassigned* (held by the lab) or belong to one study. A study can only ever spend its own points.

## 1. Set up

This assumes you already have a working local lookit-api instance.

1. Check that your branch includes the `accounting` app.

   It should be in the top-level directory and listed in `INSTALLED_APPS` in `project/settings.py`.

2. Create the accounting tables in your local DB:

   ```bash
   make migrate
   ```

3. Add some fake data:

   ```bash
   make seedledger
   ```

   This seeds the first lab that has at least one study, other than the Sandbox lab and Demo lab, with some lots of points/credits and some ledger entries. Pass `--lab <id>` to pick a different lab (including the Sandbox/Demo labs: 1 or 2). This command adds the following to the lab:
   - 1,000 unassigned points
   - 200 points for one of the lab's studies
   - 500 unassigned points dated 30 days in the future
   - 4 net study credits
     - grants 2 credits
     - spends 3 credits (which creates a deficit lot of 1)
     - grants 5 credits (this grant automatically settles the deficit of 1, leaving 4 in the last grant lot)

   It ends by printing the balances. Running this command again adds another set to the same lab.

4. Check that the ledger is consistent:

   ```bash
   make checkledger
   ```

   It either prints `Ledger OK` or lists each problem it found, and exits non-zero if there are any. It only reads data, so it is safe to run multiple times, including on production.

## 2. Reset the lots and ledger

Ledger rows cannot be edited or deleted by the admin, by the Django ORM, or by SQL. The database enforces this. So to remove/modify data, you have to reset everything:

```bash
make resetledger
```

Because this command is destructive, it will first show you how many lots and ledger entries it will delete, and from which database and host, and then ask you to type the database name (e.g. `lookit` locally) to confirm the deletion. In scripts you can use `--confirm <database name>` to skip the prompt. This command is for local/staging only: it refuses to run when `ENVIRONMENT=production`.

To rebuild the tables themselves, for example after changing the migrations, you don't want to just reset the data. Instead, you need to roll the migrations back to 0 and migrate again:

```bash
docker compose run --rm web uv run ./manage.py migrate accounting zero
```

```bash
make migrate
```

The ledger data also blocks deleting the labs, studies, and responses it refers to. If you want to delete one of those locally and find that the deletion is blocked, just reset the ledger first (`make resetledger`).

## 3. Viewing and adding points and credits

**Lab detail page** 

Open a lab's page at `/exp/labs/<id>/` as a member of the lab or as a superuser. The *CHS License, Balances and Usage* card starts with the lab's current membership or license, which comes from its active study credit lots of type *Membership*, *Single-study license*, *Promotional* or *Complimentary* (the first of these the lab has, then the one that lasts longest). Below that, the *Study credits* and *Points* tables show the lab's balances of the following:

- Study credits, grouped by points per credit and by the types of study they can be used for
- Unassigned points, grouped by the types of study they can be used for
- Study-specific points (listed separately for each study, except that studies the viewer can't open are added together without their names)
- Total points

Study credits and unassigned points that can only be used for internal or external studies are labeled that way; those with no label can be used for any study.

The balances are as of now. A grant dated in the future (such as a later month of a fee waiver) is not counted in any total until its date. It is listed under *Scheduled* instead, with its amount, what it is for, and the date it becomes available.

The bottom of the card shows the lab's past usage (response session counts), which is separate from the balances.

**Admin pages**

- **Add points or credits** at *Accounting → Lots → Add* (`/__CTRL__/accounting/lot/add/`).
  - Choose the lab, the unit (points or study credits), the grant type, and the amount.
  - For a *study allowance* (points for a specific study), choose the study.
  - *Study scope* says which studies the lot may be spent on: *Any study* (the default), *Internal studies only* or *External studies only*. A single internal study license covers either type of study, so its credit is *Any study*; a single external study license is *External studies only*. Points can't be put on a study their scope doesn't cover.
  - For study credits, *Points per credit* is how many points each credit gives a study when the study is approved. It is required for study credits (200 for a single internal study license, 100 for a single external study license) and must be empty for points.
  - Saving creates the lot and adds its opening ledger entry. (If the lab has a deficit in the same unit and scope, saving will also pay it off, which means the available points/credits will be less than the value added.)
- **Edit a lot.** After a lot is created, only the expiry date, consumption priority, and notes can be changed. Everything else is fixed once the lot exists, and lots cannot be deleted. The grant type in particular can't be changed later, so anything the lab paid for must be added as *Membership*, *Single-study license* (study credits bought without a membership) or *Top-up* (extra points bought on top of either). A single-study license is always study credits and a top-up is always points; the form refuses anything else.
- **Correct a mistake.** Nothing is edited in place. Instead, each correction is a new record with the associated reason.
  - *Terms.* To *correct* a lot always means changing a lot that already exists, with *Correct this lot*. *Adjustment* is the name of two different things:
    - a **grant type**: a new lot that adds points or credits missing due to a mistake (unless they are part of something the lab paid for; see below). Its opening ledger entry is a *Grant* entry, like any other lot's, so filter *Lots* by grant type to find these.
    - a **ledger entry type**: what *Correct this lot* writes against an existing lot. Other changes that aren't grants, charges or expiries write *Adjustment* entries too, such as the entry on a deficit lot when a grant pays it off. So when you filter *Ledger entries* by entry type *Adjustment*, not every row is a correction. A correction is never on a *Deficit* lot, while a deficit payoff always is, with a memo that starts "Settled from lot".
  - *To add points or credits* that were missing due to a mistake, add a new lot and put the reason and the original lot's id in its notes. If it makes up for part of something the lab paid for (a *Membership*, *Single-study license* or *Top-up* lot that was granted too small), give it the same grant type as the original, so that it can later be linked to the same purchase. Otherwise use grant type *Adjustment*. Nothing is copied from the original lot, so give the new lot the same expiry date, study, study scope, points per credit and consumption priority.
  - *To remove points or credits* added by mistake, open the lot and click *Correct this lot* (top right of the lot's page). Enter a negative amount, a reason (required), and optionally the study it concerns (a study allowance always names its own study). Saving writes one ledger entry of type *Adjustment* against the lot, recording you as its author and the reason as its memo. A correction can't take a lot below zero, so points already spent can't be taken back from that lot.
  - *To put back points or credits* that an earlier correction removed by mistake, use *Correct this lot* with a positive amount. A lot can never hold more than it was granted, so to add more than that, add a new lot instead, as above.
  - *A lot given to the wrong lab*: use *Correct this lot* to remove the unspent points from the wrong lab’s lot, then add a new lot for the right lab with the same grant type, amount, and expiry as the original, and note the original lot’s id in its notes.
  - *A lot with the wrong study, study scope, unit or points per credit*: these can't be changed, so use *Correct this lot* to remove what it still holds, then add a new lot with the right details for that amount, with the same grant type as the original and the original lot's id in its notes.
  - Deficit lots and expired lots can't be corrected, so the *Correct this lot* link isn't shown on them.
- [TO BE IMPLEMENTED] **Referral bonuses**
- **Browse ledger entries** at *Accounting → Ledger entries*. This view is read-only. You can filter by unit, entry type, or lab, or search by lab, study, response, or memo.

**Django shell** 

You can also use `accounting/services.py` directly in a shell for things that aren't currently available through the admin pages:

```python
from accounting import services
from accounting.models import GrantType, Unit
from studies.models import Lab

lab = Lab.objects.get(pk=1)
# grant points to a lab
services.grant(lab, 100, Unit.POINT, GrantType.TOP_UP)
# get a lab's point balance
services.lab_balance(lab, Unit.POINT)
# list all of a lab's point lots and their balances, along with grant type and study ID values
list(services.lot_balances(lab, Unit.POINT).values("grant_type", "study_id", "balance"))
```

Every balance function requires a unit. Only create lots and ledger entries through the public functions in `services.py` (currently `services.grant()`, `services.correct_lot()` and `services.expire_lot()`). Never use `Lot.objects.create(...)`, `LedgerEntry.objects.create(...)` or `.save()` on a new object, and don’t call the private methods in `services.py` - those actions will skip the balance updates, deficit settlement, and validation that keep the lots and ledger consistent. The database doesn’t block them, and `make checkledger` won’t always catch the damage. For local test data, use `make seedledger` and `make resetledger` (see sections 1 and 2).

**Expiry**

A lot with an expiry date stops counting towards the lab's balance once the nightly `accounting.tasks.expire_lots` task expires it. That task writes an *Expire* ledger entry for whatever is left in each lot past its expiry date and marks the lot expired. What is left is what the lot's ledger entries add up to, so a lot is expired in full even if its `amount_remaining` has drifted (see *Rebuilding the balance cache* below). It runs at 00:30 US Eastern from the *Nightly lot expiry* periodic task (on the `cleanup` queue), and running it again changes nothing. To run it now in a local shell: `from accounting.tasks import expire_lots; expire_lots()`.

**Rebuilding the balance cache**

Each lot stores how much it holds (`amount_remaining`) so that balances don't need to add up the whole ledger. The functions in `accounting.services` change `amount_remaining` in the same database transaction as the ledger entry that changes it, so the two can only disagree after something wrote to a lot or its ledger entries some other way: for example a shell session, a script, a data migration, or code that skipped the services.

*When to run it.* Nothing runs `rebuild_balances` automatically. Run it by hand when `make checkledger` reports either of these:

- Invariant 1: lot(s) whose amount_remaining differs from the ledger sum
- Invariant 2: lot(s) whose ledger sum differs from the lot_balance_after of the latest row

It isn't scheduled because a mismatch always means a bug, and repairing the numbers automatically would hide it. Run it with `--dry-run` first to see what it would change, then without:

```bash
docker compose run --rm web uv run ./manage.py rebuild_balances --dry-run
```

```bash
docker compose run --rm web uv run ./manage.py rebuild_balances
```

`--dry-run` only reports what it would change. Without it, the command sets each lot's `amount_remaining` to its ledger sum. It also checks each ledger entry's `lot_balance_after` value, but it can't fix one, because ledger entries can't be changed: it lists them and says what to do instead. It exits non-zero if anything is still wrong when it finishes.

*What to do with the results.* Rebuilding puts the balances right, but whatever caused the mismatch is still there. For each lot the command lists:

1. **Find what wrote to the lot outside `accounting.services`.** In *Accounting > Ledger entries*, search for the lot's UUID to see all its entries in order. The first entry the command lists for that lot as having a wrong `lot_balance_after` shows roughly when the problem started: it happened between that entry and the one before it. Their creation times, entry types, authors and memos help narrow down what ran then. If no entry on the lot is listed, the problem happened after its latest entry. The difference between the lot's `amount_remaining` and its ledger sum is how far the cache was off, and it often matches the amount of one entry that was written without updating the cache. Likely causes are an entry created with `LedgerEntry.objects.create(...)`, a `Lot.objects.update(...)` or `.save()` that changed `amount_remaining`, and code that wrote an entry without locking the lot first.
2. **Fix that code**, and add a test that would have caught it.
3. **Record it on the lot.** In the lot's *Notes*, say what happened and list the ids of any of its entries with a wrong `lot_balance_after`, so anyone who comes across them later knows they're explained.
4. **Run `make checkledger` again.** Invariant 1 should now pass. Invariant 2 can keep failing for a lot whose latest entry has a wrong `lot_balance_after`, until the next entry on that lot is written with the right value.

Entries with a wrong `lot_balance_after` never change, so once there are any, `rebuild_balances` lists them and exits non-zero every time it runs, even with nothing left to repair. When its summary says it repaired 0 lots and every entry it lists is one you've already recorded in a lot's notes, nothing new is wrong.

*Lots it can't repair.* A lot whose ledger entries add up to more than it was granted, or to less than 0, isn't repaired, because `amount_remaining` can't hold that value. The ledger entries themselves are wrong. Find and fix the code that wrote them, as above. Then use *Correct this lot* on the lot's page to write an entry that brings its total back to between 0 and the amount granted. A correction always starts from the lot's ledger sum rather than `amount_remaining`, so it fixes `amount_remaining` too. *Correct this lot* refuses deficit and expired lots, so one of those needs a one-off fix by a developer.

## 4. Switching back to a branch without the accounting app

To go back to branches that pre-date the accounting release:

**No migrations need rolling back.** The accounting tables are new, and no other app's tables or migrations depend on them. On a branch without the app, Django ignores both the tables and accounting's rows in `django_migrations`. Your other data, the site and `make test` all work as normal. Tests use a separate database built from that branch's own migrations.

**One catch: deleting labs, studies, responses, or users.** The accounting tables refer to these, and the database refuses to delete anything that ledger data still points to. You can't end up with ledger rows pointing at records that no longer exist; instead, the delete fails with an `IntegrityError`. If you'll be deleting any of those, just reset the ledger **before** switching branches:

```bash
make resetledger
```

Or to remove the accounting tables completely, migrate the app back to zero **before** switching branches.

```bash
docker compose run --rm web uv run ./manage.py migrate accounting zero
```

When you switch back, the tables and data are where you left them. If you rolled the app back, you'll need to run `make migrate` again.
