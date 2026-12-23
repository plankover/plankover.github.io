CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_log_created_at ON audit_log(created_at DESC);

CREATE TABLE IF NOT EXISTS public_refresh (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  requested_at INTEGER NOT NULL
);
