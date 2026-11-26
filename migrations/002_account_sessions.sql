CREATE TABLE hush_account_invites (
    user_id TEXT PRIMARY KEY
);

CREATE TABLE hush_account_sessions (
    token_digest TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES hush_account_invites(user_id) ON DELETE CASCADE,
    expires_at BIGINT NOT NULL
);

CREATE INDEX hush_account_sessions_expires ON hush_account_sessions (expires_at);

CREATE TABLE hush_login_attempts (
    scope TEXT PRIMARY KEY,
    window_start BIGINT NOT NULL,
    attempts INTEGER NOT NULL
);

CREATE INDEX hush_login_attempts_window ON hush_login_attempts (window_start);
