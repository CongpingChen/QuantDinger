-- Per-user default market-data provider for strategy execution.
CREATE TABLE IF NOT EXISTS qd_user_market_data_settings (
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    market VARCHAR(32) NOT NULL,
    provider VARCHAR(32) NOT NULL DEFAULT 'system',
    credential_id INTEGER NOT NULL DEFAULT 0,
    feed VARCHAR(16) NOT NULL DEFAULT 'iex',
    adjustment VARCHAR(16) NOT NULL DEFAULT 'raw',
    accept_iex_data_quality BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMP DEFAULT NOW(),
    PRIMARY KEY (user_id, market)
);
