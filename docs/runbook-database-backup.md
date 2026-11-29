# Runbook: back up and restore the SQLite database

**When:** before an upgrade, before editing the database by hand, or on a regular schedule. Not for moving a deployment to a new machine while the server keeps writing: stop it first.

**Preconditions:** shell access to the host (or `docker exec` into the `greenhouse` container). The database is `data/irrigation.db` on a host install and `/app/data/irrigation.db` in the container (`GREENHOUSE_DB_URL`, bind-mounted from `./data`).

## Why a plain copy is not enough

The server opens a SQLite file in WAL mode (`greenhouse_core.database.create_db_engine`): recent commits sit in `irrigation.db-wal` (with its index `irrigation.db-shm`) until SQLite checkpoints them into `irrigation.db`. Copying only `irrigation.db` while the server runs can miss those commits or catch a half-written page. Use SQLite's online backup, which reads a consistent snapshot while the server keeps running and writes one self-contained file.

The data directory must be on a local filesystem (a Docker bind mount of a local directory is fine): WAL needs shared memory and does not work over NFS or SMB.

## Steps

1. Host install, with the `sqlite3` CLI:

   ```bash
   sqlite3 data/irrigation.db ".backup data/irrigation-$(date +%Y%m%d-%H%M%S).db"
   ```

2. Docker (the image has Python but no `sqlite3` CLI), writing into the mounted `./data`:

   ```bash
   docker exec greenhouse python -c "import sqlite3,time; s=sqlite3.connect('/app/data/irrigation.db'); d=sqlite3.connect(time.strftime('/app/data/irrigation-%Y%m%d-%H%M%S.db')); s.backup(d); d.close(); s.close()"
   ```

3. Keep the backup file off the host as well. Only the backup `.db` is needed: once the command returns it holds every commit, with no `-wal` / `-shm` companion.

## Verify

```bash
sqlite3 data/irrigation-<stamp>.db "PRAGMA integrity_check; SELECT version_num FROM alembic_version;"
```

Expected: `ok`, then the Alembic revision the server was running.

## Restore

1. Stop the server (`make docker-down`, or stop `greenhouse-server`).
2. Move the current `irrigation.db`, `irrigation.db-wal` and `irrigation.db-shm` aside. A leftover `-wal` from the old database must not sit next to the restored file.
3. Copy the backup to `data/irrigation.db`.
4. Start the server. `alembic upgrade head` runs at startup and brings an older backup up to the current schema.

## Rollback

Stop the server and put the files moved aside in step 2 back.

**Last verified:** 2026-11-29, `.backup` and the Python backup API run against a WAL database created by `create_db_engine`; the backup file read back alone (`integrity_check` ok). The Docker command was not run against a live container.
