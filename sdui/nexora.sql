CREATE TABLE IF NOT EXISTS nexora_grants (
 location_id integer NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
 subject integer NOT NULL REFERENCES cart_users_test(id) ON DELETE CASCADE,
 parent integer REFERENCES cart_users_test(id) ON DELETE SET NULL,
 subject_role text NOT NULL, parent_role text NOT NULL,
 actions text[] NOT NULL, revision bigint NOT NULL DEFAULT 1,
 PRIMARY KEY (location_id, subject), CHECK(subject<>parent)
);
CREATE INDEX IF NOT EXISTS nexora_grants_by_parent ON nexora_grants(location_id,parent);
CREATE TABLE IF NOT EXISTS nexora_config (
 location_id integer PRIMARY KEY REFERENCES locations_test(id) ON DELETE CASCADE,
 revision bigint NOT NULL DEFAULT 0, settings jsonb NOT NULL DEFAULT '{}', catalog jsonb
);
CREATE TABLE IF NOT EXISTS nexora_history (
 id bigserial PRIMARY KEY, location_id integer NOT NULL, actor integer NOT NULL,
 subject integer, operation text NOT NULL, revision bigint NOT NULL, changes jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS nexora_history_recent ON nexora_history(location_id,id DESC);

CREATE TABLE IF NOT EXISTS nexora_printers (
 location_id integer NOT NULL REFERENCES locations_test(id) ON DELETE CASCADE,
 terminal uuid NOT NULL,
 revision bigint NOT NULL CHECK (revision > 0),
 profile jsonb NOT NULL,
 PRIMARY KEY(location_id, terminal)
);
