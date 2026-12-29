-- Join-A-Clan: long vanity invites do not fit in jac.link CHAR(40).
-- Idempotent, keeps the data. Run once on the bot database, before or after the bot deploy:
--   mariadb -h <host> -u <user> -p <database> < migrations/2026-12-29_jac_link.sql
-- Rollback: ALTER TABLE jac MODIFY link CHAR(40) NOT NULL; (fails if a longer link is stored)
ALTER TABLE jac MODIFY link VARCHAR(255) NOT NULL;
