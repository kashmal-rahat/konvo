-- Bootstrap local PostgreSQL 17 databases for Riverbend Scheduling Assistant.
-- The primary 'scheduling' database is created by POSTGRES_DB.
-- This script enables btree_gist on 'scheduling' and creates 'agent_sessions'.

CREATE EXTENSION IF NOT EXISTS btree_gist;

SELECT 'CREATE DATABASE agent_sessions'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'agent_sessions')\gexec

