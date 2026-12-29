-- Explicit operator migration, never auto-applied. Rehearse on an isolated restore.
-- Run the report before and after in the same transaction. ROLLBACK the rehearsal.
DO $migration$
DECLARE
    candidate text;
    plan json;
    probe text;
    changed boolean := false;
BEGIN
    PERFORM set_config('lock_timeout', '3s', true);
    LOCK TABLE public.fabric_events IN SHARE MODE;
    IF NOT EXISTS (
        SELECT 1 FROM pg_index WHERE indexrelid=to_regclass('public.uq_fabric_events_actor_event_id')
            AND indrelid='public.fabric_events'::regclass AND indisunique AND indisvalid
            AND indisready AND indislive AND indpred IS NULL AND indnkeyatts=2 AND indnatts=2
    ) THEN
        RAISE EXCEPTION 'missing valid actor/event unique index';
    END IF;
    FOR candidate IN
        SELECT c.relname FROM pg_index i
        JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_index u ON u.indrelid=i.indrelid
        JOIN pg_class uc ON uc.oid=u.indexrelid
        WHERE u.indexrelid='public.uq_fabric_events_actor_event_id'::regclass
          AND c.relname IN ('fabric_events_actor_event_idx','fabric_events_actor_event_id_idx')
          AND NOT i.indisunique AND i.indisvalid AND i.indisready AND i.indislive
          AND NOT i.indisclustered AND NOT i.indisreplident AND i.indpred IS NULL
          AND i.indnkeyatts=i.indnatts AND c.relam=uc.relam AND i.indkey=u.indkey
          AND i.indcollation=u.indcollation AND i.indclass=u.indclass AND i.indoption=u.indoption
          AND pg_get_expr(i.indexprs,i.indrelid)=pg_get_expr(u.indexprs,u.indrelid)
    LOOP
        EXECUTE format('DROP INDEX public.%I', candidate);
        changed := true;
    END LOOP;
    IF changed THEN
        PERFORM set_config('enable_seqscan', 'off', true);
        FOREACH probe IN ARRAY ARRAY[
            $q$SELECT * FROM public.fabric_events WHERE coalesce(actor->>'id','')='probe' AND event_id='probe'$q$,
            $q$SELECT event_id FROM public.fabric_events WHERE coalesce(actor->>'id','')='probe' ORDER BY event_id LIMIT 50$q$
        ] LOOP
            EXECUTE 'EXPLAIN (FORMAT JSON) ' || probe INTO plan;
            IF NOT jsonb_path_exists(plan::jsonb, '$.**."Index Name" ? (@ == "uq_fabric_events_actor_event_id")') THEN
                RAISE EXCEPTION 'unique index did not serve the actor/event plan, rolling back';
            END IF;
        END LOOP;
    END IF;
END
$migration$;
