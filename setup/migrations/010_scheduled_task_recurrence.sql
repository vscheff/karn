ALTER TABLE ScheduledAgentTasks
  MODIFY COLUMN state ENUM('pending', 'running', 'delivering', 'delivered', 'failed', 'cancelled', 'interrupted',
                           'delivery_uncertain', 'paused', 'completed') NOT NULL DEFAULT 'pending',
  ADD COLUMN recurrence_json TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin DEFAULT NULL,
  ADD COLUMN anchor_at DATETIME(6) DEFAULT NULL,
  ADD COLUMN ends_at DATETIME(6) DEFAULT NULL,
  ADD COLUMN attempts_remaining INT UNSIGNED DEFAULT NULL,
  ADD COLUMN attempt_started BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN started_at DATETIME(6) DEFAULT NULL,
  ADD COLUMN last_scheduled_at DATETIME(6) DEFAULT NULL,
  ADD COLUMN last_run_state VARCHAR(20) DEFAULT NULL,
  ADD COLUMN state_reason VARCHAR(60) DEFAULT NULL,
  ADD INDEX idx_scheduled_ends (state, ends_at),
  ADD INDEX idx_scheduled_lease_expiry (lease_expires_at);

CREATE TABLE IF NOT EXISTS ScheduledAgentTaskClaims (
    claim_token BINARY(16) NOT NULL,
    claimed_at DATETIME(6) NOT NULL,
    PRIMARY KEY (claim_token),
    INDEX idx_scheduled_claim_time (claimed_at)
) ENGINE=InnoDB;

INSERT IGNORE INTO ScheduledAgentTaskClaims (claim_token, claimed_at)
SELECT claim_token, claimed_at FROM ScheduledAgentTasks
WHERE claim_token IS NOT NULL AND claimed_at > UTC_TIMESTAMP(6) - INTERVAL 1 HOUR;
