ALTER TABLE hush_account_sessions ADD COLUMN kind TEXT NOT NULL DEFAULT 'browser'
    CHECK (kind IN ('browser', 'desktop'));

CREATE TABLE hush_desktop_codes (
    code_digest TEXT PRIMARY KEY,
    session_digest TEXT NOT NULL REFERENCES hush_account_sessions(token_digest) ON DELETE CASCADE,
    challenge TEXT NOT NULL,
    expires_at BIGINT NOT NULL
);
CREATE INDEX hush_desktop_codes_expires_idx ON hush_desktop_codes (expires_at);
CREATE INDEX hush_desktop_codes_session_idx ON hush_desktop_codes (session_digest);
