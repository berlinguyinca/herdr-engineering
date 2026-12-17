-- Drop duplicate actor-event indexes (issue #1069)
-- Keeps only the unique (actor_id, event_id) index from migration 0005.
-- Drops redundant non-unique indexes that duplicate the unique constraint.

-- This migration should only be applied after running scripts/check_index_plans.py
-- to verify which indexes are redundant.

-- Example redundant indexes (operator must verify before applying):
-- DROP INDEX IF EXISTS fabric_events_actor_event_idx;
-- DROP INDEX IF EXISTS fabric_events_actor_event_id_idx;

-- The unique index from 0005_event_id_per_actor.sql is preserved:
-- CREATE UNIQUE INDEX fabric_events_actor_event_unique ON fabric_events(actor_id, event_id);