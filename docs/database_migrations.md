# Database Migrations & Existing Volume Upgrades

Keystone IDP creates missing tables and applies lightweight, additive column backfills on startup via `init_db()` (`backend/app/core/database.py`). However, for existing persistent **PostgreSQL** Docker volumes (`pgdata`), you should also verify or apply schema updates explicitly before upgrading the backend container.

## `pending_actions` — Verification & Blast-Radius Metadata (Issue #14)

Two nullable columns were added to `pending_actions`:

- `risk_score` (`DOUBLE PRECISION` / `FLOAT`, nullable)
- `verification_report` (`JSON`, nullable)

### Upgrade SQL for Existing PostgreSQL Volumes

Run against your PostgreSQL database (for example, via `docker compose exec postgres psql -U idp_user -d idp_db`):

```sql
ALTER TABLE pending_actions
    ADD COLUMN IF NOT EXISTS risk_score DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS verification_report JSON;
```

### Verify Columns

```sql
SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_name = 'pending_actions'
  AND column_name IN ('risk_score', 'verification_report');
```

### Rollback (If Needed)

```sql
ALTER TABLE pending_actions
    DROP COLUMN IF EXISTS verification_report,
    DROP COLUMN IF EXISTS risk_score;
```

## Development SQLite Database

For local development using SQLite (`idp_dev.db`), `init_db()` automatically runs `Base.metadata.create_all` followed by `_ensure_pending_action_columns`, which adds `risk_score` and `verification_report` if they are missing. If you prefer a clean slate in local development, you may delete `idp_dev.db` and restart the backend to recreate all tables.
