CREATE TABLE IF NOT EXISTS `MemoryMaintenanceReviews` (
  `memory_id` BIGINT UNSIGNED NOT NULL,
  `checked_at` DATETIME(6) NOT NULL,
  `reviewed_at` DATETIME(6) DEFAULT NULL,
  `reviewed_revision` INT UNSIGNED DEFAULT NULL,
  `group_fingerprint` BINARY(32) DEFAULT NULL,
  `actionable` BOOLEAN DEFAULT NULL,
  PRIMARY KEY (`memory_id`),
  CONSTRAINT `maintenance_review_memory` FOREIGN KEY (`memory_id`) REFERENCES `Memories` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS `MemoryMaintenanceLease` (
  `id` TINYINT UNSIGNED NOT NULL,
  `run_id` BINARY(16) DEFAULT NULL,
  `expires_at` DATETIME(6) DEFAULT NULL,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB;
