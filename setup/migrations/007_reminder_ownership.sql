ALTER TABLE Reminders
  ADD COLUMN owner_id BIGINT UNSIGNED DEFAULT NULL,
  ADD COLUMN updated_at_utc DATETIME(6) DEFAULT NULL,
  ADD INDEX idx_reminder_owner_destination (owner_id, guild_id, channel_id, remind_at_utc);
