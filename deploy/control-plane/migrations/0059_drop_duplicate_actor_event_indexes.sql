-- Drop duplicate actor-event indexes (issue #1069)
-- Numbered 0059 because 0058 is unused; the gap is deliberate, not a renumbering.
-- Keeps only the unique index from migration 0005: uq_fabric_events_actor_event_id
-- Drops redundant non-unique indexes that duplicate the unique constraint.

-- This migration should only be applied after running scripts/check_index_plans.py
-- to verify which indexes are redundant.

-- Operator must verify and uncomment before applying:
-- DROP INDEX IF EXISTS fabric_events_actor_event_idx;
-- DROP INDEX IF EXISTS fabric_events_actor_event_id_idx;

-- The unique index from 0005_event_id_per_actor.sql is preserved:
-- uq_fabric_events_actor_event_id ON fabric_events(COALESCE(actor->>'id',''), event_id)