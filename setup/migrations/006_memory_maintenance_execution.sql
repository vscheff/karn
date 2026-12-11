ALTER TABLE MemoryMaintenanceReviews
  ADD COLUMN blocked_fingerprint BINARY(32) DEFAULT NULL,
  ADD COLUMN blocked_mutations SMALLINT UNSIGNED DEFAULT NULL;
