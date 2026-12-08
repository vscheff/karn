ALTER TABLE `Memories`
  ADD COLUMN `embedding` BLOB NULL,
  ADD COLUMN `embedding_model` VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ADD COLUMN `embedding_dimensions` SMALLINT UNSIGNED NULL,
  ADD COLUMN `embedding_fingerprint` BINARY(32) NULL;
