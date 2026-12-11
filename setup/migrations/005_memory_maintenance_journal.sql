CREATE TABLE IF NOT EXISTS MemoryMaintenanceJournal (
  proposal_id BINARY(16) NOT NULL,
  run_id BINARY(16) NOT NULL,
  owner_id BIGINT UNSIGNED DEFAULT NULL,
  applied_at DATETIME(6) NOT NULL,
  recover_until DATETIME(6) NOT NULL,
  state ENUM('applied', 'rolled_back', 'expired', 'forgotten') NOT NULL DEFAULT 'applied',
  rolled_back_at DATETIME(6) DEFAULT NULL,
  blocked_by BINARY(16) DEFAULT NULL,
  payload MEDIUMTEXT DEFAULT NULL,
  PRIMARY KEY (proposal_id),
  KEY maintenance_recovery_deadline (state, recover_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS MemoryMaintenanceJournalLinks (
  proposal_id BINARY(16) NOT NULL,
  memory_id BIGINT UNSIGNED NOT NULL,
  PRIMARY KEY (proposal_id, memory_id),
  KEY maintenance_recovery_memory (memory_id, proposal_id),
  CONSTRAINT maintenance_link_journal FOREIGN KEY (proposal_id) REFERENCES MemoryMaintenanceJournal (proposal_id)
    ON DELETE CASCADE
) ENGINE=InnoDB;
