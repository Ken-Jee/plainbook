CREATE TABLE access_installation(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    instance_id TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL UNIQUE,
    actor_id TEXT NOT NULL UNIQUE REFERENCES access_actors(id) DEFERRABLE INITIALLY DEFERRED,
    membership_id TEXT NOT NULL UNIQUE REFERENCES access_memberships(id) DEFERRABLE INITIALLY DEFERRED,
    ready INTEGER NOT NULL DEFAULT 0 CHECK(ready IN (0,1))
);
CREATE TABLE access_actors(
    id TEXT PRIMARY KEY,
    auth_version INTEGER NOT NULL DEFAULT 1 CHECK(auth_version>0),
    disabled_at INTEGER
);
CREATE TABLE access_memberships(
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL UNIQUE REFERENCES access_actors(id),
    household_id TEXT NOT NULL REFERENCES access_installation(household_id) DEFERRABLE INITIALLY DEFERRED,
    role TEXT NOT NULL CHECK(role='owner'),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version>0),
    revoked_at INTEGER
);
CREATE TABLE access_sessions(
    token_hash TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES access_actors(id),
    membership_id TEXT NOT NULL REFERENCES access_memberships(id),
    auth_version INTEGER NOT NULL,
    membership_version INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE access_grants(
    kind TEXT NOT NULL CHECK(kind IN ('agent','receipt')),
    token_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    household_id TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES access_actors(id),
    membership_id TEXT NOT NULL REFERENCES access_memberships(id),
    auth_version INTEGER NOT NULL,
    membership_version INTEGER NOT NULL,
    PRIMARY KEY(kind,token_id)
);
CREATE TRIGGER access_agent_issue AFTER INSERT ON agent_tokens BEGIN
    INSERT INTO access_grants SELECT 'agent',NEW.id,NEW.token_hash,i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version
    FROM access_installation i JOIN access_actors a ON a.id=i.actor_id JOIN access_memberships m ON m.id=i.membership_id;
END;
CREATE TRIGGER access_receipt_issue AFTER INSERT ON device_tokens BEGIN
    INSERT INTO access_grants SELECT 'receipt',NEW.id,NEW.token_hash,i.instance_id,i.household_id,i.actor_id,i.membership_id,a.auth_version,m.version
    FROM access_installation i JOIN access_actors a ON a.id=i.actor_id JOIN access_memberships m ON m.id=i.membership_id;
END;
