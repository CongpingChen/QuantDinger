-- Workspace tenancy indirection: multiple login identities share one data owner.
-- The owner's user_id remains the storage key on all existing domain tables;
-- auth resolves each member to this owner for data access.

CREATE TABLE IF NOT EXISTS qd_workspaces (
    id SERIAL PRIMARY KEY,
    owner_user_id INTEGER NOT NULL UNIQUE REFERENCES qd_users(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS qd_workspace_members (
    id SERIAL PRIMARY KEY,
    workspace_id INTEGER NOT NULL REFERENCES qd_workspaces(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL UNIQUE REFERENCES qd_users(id) ON DELETE CASCADE,
    role VARCHAR(20) NOT NULL DEFAULT 'member'
        CHECK (role IN ('owner', 'admin', 'member')),
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_workspace_members_workspace
    ON qd_workspace_members(workspace_id);
