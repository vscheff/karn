CREATE TABLE IF NOT EXISTS ScheduledAgentTasks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    owner_id BIGINT UNSIGNED NOT NULL,
    guild_id BIGINT UNSIGNED DEFAULT NULL,
    channel_id BIGINT UNSIGNED NOT NULL,
    objective VARCHAR(1500) NOT NULL,
    scheduled_at DATETIME(6) NOT NULL,
    created_at DATETIME(6) NOT NULL,
    version BIGINT UNSIGNED NOT NULL DEFAULT 1,
    state ENUM('pending', 'running', 'delivering', 'delivered', 'failed', 'cancelled', 'interrupted', 'delivery_uncertain')
        NOT NULL DEFAULT 'pending',
    claim_token BINARY(16) DEFAULT NULL,
    claimed_at DATETIME(6) DEFAULT NULL,
    lease_expires_at DATETIME(6) DEFAULT NULL,
    finished_at DATETIME(6) DEFAULT NULL,
    agent_status VARCHAR(40) DEFAULT NULL,
    outcome VARCHAR(60) DEFAULT NULL,
    delivered_message_id BIGINT UNSIGNED DEFAULT NULL,
    PRIMARY KEY (id),
    INDEX idx_scheduled_due (state, scheduled_at, id),
    INDEX idx_scheduled_leases (state, lease_expires_at),
    INDEX idx_scheduled_claims (claimed_at),
    INDEX idx_scheduled_owner (owner_id, state, guild_id, channel_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
