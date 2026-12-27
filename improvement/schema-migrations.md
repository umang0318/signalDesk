# Improvement idea: schema migrations for the database

**Status (2026-12-27):** idea only, not approved for building. Claude's suggestion: wait until the first time an existing table has to change.

## The idea

Add a migration tool, such as Alembic (the usual one for SQLAlchemy), so that changes to existing tables are written as code, applied in order and recorded in the database.

## How schemas work today

- All 13 tables are Python classes in `src/groww_claude/db.py`, which is committed to git.
- When the app connects to the database, `init_db` runs SQLAlchemy's `create_all`, which creates any missing table and leaves existing tables as they are.
- There is no migration tool. The one past case, moving old journal trades into a newer table, is handled by custom code that runs on first connection (`migrate_old_trades` in `journal.py`). *(Found in the code while writing this note.)*

## The gap

| Change | What happens today |
|---|---|
| New table | Works: created the next time the app connects |
| New column on an existing table | Not added. Queries on that table fail until someone alters it by hand |
| Renamed, removed or retyped column | Not applied either; also needs a manual change |
| Which schema version a database is on | Not recorded. Git shows how `db.py` changed, but not what a database has |

## Trade-offs

**For adding it now**
- Existing tables could change without manual SQL, and each database would record its version.

**For waiting**
- The planned `preopen_snapshots` table is new, so the current setup handles it.
- It adds a dependency and a step to every schema change, with no benefit until an existing table changes.

## When to do it

The trigger is the first change to an existing table. For example, choosing extra columns in `scanner_daily` instead of the new `preopen_snapshots` table would mean doing it now.

## If we pick this up later

1. Add Alembic and record the current 13 tables (plus any added since) as the starting version, without changing existing data.
2. Decide whether the app applies migrations at startup or Umang runs a command.
3. Support both databases: the app can use Postgres or SQLite, and SQLite can't make some column changes directly. *(Found in the code while writing this note; not part of the discussion.)*
4. Back up the database before the first real migration, and test on a copy.
