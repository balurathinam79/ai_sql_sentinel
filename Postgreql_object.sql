-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- Postgreql_object.sql — PostgreSQL repository entry point
--
-- POST-MIGRATION: this file is the single entry point for all PostgreSQL DDL.
-- Run in order:
--   1. This file (runbooks table + extension — existing content below)
--   2. database/postgresql/001_repository_schema.sql (all analyzer-owned tables)
--
-- Combined one-liner:
--   psql -U opsinsights_admin -f Postgreql_object.sql
--   psql -U opsinsights_admin -f database/postgresql/001_repository_schema.sql
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
-- PostgreSQL runbooks table DDL
-- FIX P2: Added CREATE EXTENSION and CREATE SEQUENCE so this file is
-- fully self-contained and can be run standalone without setup_knowledge_base.py
-- having been run first.
-- ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

-- Step 1: pgvector extension (required for vector(384) column type)
CREATE EXTENSION IF NOT EXISTS vector;

-- Step 2: sequence for the id column
--   This was previously missing — the CREATE TABLE referenced runbooks_id_seq
--   but never created it, so running this file standalone would fail.
CREATE SEQUENCE IF NOT EXISTS public.runbooks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE IF EXISTS public.runbooks_id_seq OWNER TO opsinsights_admin;

-- Step 3: table

CREATE TABLE IF NOT EXISTS public.runbooks
(
    id integer NOT NULL DEFAULT nextval('runbooks_id_seq'::regclass),
    title text COLLATE pg_catalog."default" NOT NULL,
    issue_type text COLLATE pg_catalog."default" NOT NULL,
    content text COLLATE pg_catalog."default" NOT NULL,
    embedding vector(384),
    CONSTRAINT runbooks_pkey PRIMARY KEY (id)
)

TABLESPACE pg_default;

ALTER TABLE IF EXISTS public.runbooks
    OWNER to opsinsights_admin;

REVOKE ALL ON TABLE public.runbooks FROM opsinsights_ro;

GRANT ALL ON TABLE public.runbooks TO opsinsights_admin;

GRANT SELECT ON TABLE public.runbooks TO opsinsights_ro;