CREATE TABLE hush_live_snapshots (
    owner_id TEXT NOT NULL DEFAULT COALESCE(current_setting('hush.owner_id', true), ''),
    session_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    event TEXT NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (owner_id, session_id)
);
ALTER TABLE hush_live_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE hush_live_snapshots FORCE ROW LEVEL SECURITY;
CREATE POLICY live_snapshots_owner ON hush_live_snapshots
    USING (owner_id <> '' AND owner_id = COALESCE(current_setting('hush.owner_id', true), ''));
CREATE INDEX live_snapshots_expiry_idx ON hush_live_snapshots (expires_at);
