ALTER TABLE `Genesis`
  ADD COLUMN `context_id` bigint unsigned NOT NULL AUTO_INCREMENT PRIMARY KEY FIRST,
  ADD KEY `genesis_channel_order` (`channel_id`, `context_id`);
