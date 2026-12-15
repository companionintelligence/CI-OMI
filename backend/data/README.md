# Local runtime data

The backend creates its SQLite event database and JSON backups here when it
starts. This directory is intentionally empty in source control. Do not commit
event databases, WAL or shared-memory files, backups, transcripts, or device
identifiers. Set `DATABASE_PATH` and `JSON_BACKUP_PATH` in `.env` to use a
different private data directory.

The default paths are relative to the backend process working directory. Back
up runtime data outside Git if it needs to survive a host replacement.
