-- Read-only role for engagement-mcp. Run as the database owner.
-- Replace the password, then put the role in DATABASE_URL:
--   postgresql://engagement_reader:<password>@host:5432/<db>?sslmode=require
CREATE ROLE engagement_reader LOGIN PASSWORD 'change-me' NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE engagement_reader SET default_transaction_read_only = on;
ALTER ROLE engagement_reader SET statement_timeout = '5s';

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM engagement_reader;
GRANT USAGE ON SCHEMA public TO engagement_reader;
GRANT SELECT ON customers, sync_runs TO engagement_reader;
-- Deliberately no default privileges: new tables stay invisible until granted.
