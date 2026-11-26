ALTER TABLE entries ADD COLUMN owner_id TEXT NOT NULL DEFAULT COALESCE(NULLIF(current_setting('hush.owner_id', true), ''), '');
ALTER TABLE uploads ADD COLUMN owner_id TEXT NOT NULL DEFAULT COALESCE(NULLIF(current_setting('hush.owner_id', true), ''), '');
ALTER TABLE snippets ADD COLUMN owner_id TEXT NOT NULL DEFAULT COALESCE(NULLIF(current_setting('hush.owner_id', true), ''), '');
ALTER TABLE app_settings ADD COLUMN owner_id TEXT NOT NULL DEFAULT COALESCE(NULLIF(current_setting('hush.owner_id', true), ''), '');

ALTER TABLE snippets DROP CONSTRAINT snippets_normalized_shortcut_key;
ALTER TABLE snippets ADD CONSTRAINT snippets_owner_shortcut_key UNIQUE (owner_id, normalized_shortcut);
ALTER TABLE app_settings DROP CONSTRAINT app_settings_pkey;
ALTER TABLE app_settings ADD PRIMARY KEY (owner_id, key);
CREATE INDEX entries_owner_id_idx ON entries (owner_id, id DESC);
CREATE INDEX uploads_owner_created_idx ON uploads (owner_id, created_at DESC);
CREATE INDEX snippets_owner_id_idx ON snippets (owner_id, id);

ALTER TABLE entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE uploads ENABLE ROW LEVEL SECURITY;
ALTER TABLE snippets ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE entries FORCE ROW LEVEL SECURITY;
ALTER TABLE uploads FORCE ROW LEVEL SECURITY;
ALTER TABLE snippets FORCE ROW LEVEL SECURITY;
ALTER TABLE app_settings FORCE ROW LEVEL SECURITY;

CREATE POLICY entries_owner ON entries USING (owner_id = COALESCE(current_setting('hush.owner_id', true), ''));
CREATE POLICY uploads_owner ON uploads USING (owner_id = COALESCE(current_setting('hush.owner_id', true), ''));
CREATE POLICY snippets_owner ON snippets USING (owner_id = COALESCE(current_setting('hush.owner_id', true), ''));
CREATE POLICY settings_owner ON app_settings USING (owner_id = COALESCE(current_setting('hush.owner_id', true), ''));
