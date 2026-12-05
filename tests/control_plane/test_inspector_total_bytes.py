"""The store keeps its resident byte total as it goes instead of summing every session on each ingest.

``_enforce_global`` used to sum ``sess.bytes`` over all sessions after every event: 750M generator steps, a third of a
3M-row replay. The running total must stay equal to that sum through ingest, eviction, retention and every swap."""
import copy

from herdr_engineering.control_plane.inspector import InspectorStore
from tests.control_plane.test_inspector_snapshot import T0, stream

LIMITS = {"max_sessions": 4, "max_total_bytes": 9000, "max_events_per_session": 25, "max_bytes_per_session": 6000}


def rows(n=600, seed=5):
    out = stream(n, seed=seed)
    for i, row in enumerate(out):
        row["event_id"] = f"i{i}"
        row["payload"] = {**row["payload"]}
    return out


def events(raw):
    return [{"event_id": r["event_id"], "sequence": r["sequence"], "event_type": r["event_type"], "entity_id": r["entity_id"],
             "source_timestamp": r["source_timestamp"], "ingest_timestamp": r["ingest_timestamp"], "payload": r["payload"]}
            for r in raw]


def actual(store):
    return sum(s.bytes for s in store._sessions.values())


def test_running_total_matches_the_sum_through_ingest_and_eviction():
    store = InspectorStore(limits=LIMITS, clock=lambda: T0 + 10_000)
    batch = events(rows())
    for start in range(0, len(batch), 37):
        store.hydrate(batch[start:start + 37])
        assert store._total_bytes in (None, actual(store))
        store._enforce_global()
        assert store._total_bytes == actual(store)
    assert store.stats["evicted_sessions"] > 0, "the limits must make the store evict whole sessions"


def test_running_total_survives_retention_state_swaps_and_resets():
    clock = {"now": T0 + 10_000}
    store = InspectorStore(limits=LIMITS, clock=lambda: clock["now"])
    store.hydrate(events(rows(300)))
    state = copy.deepcopy(store.export_state())
    checkpoint = store.export_checkpoint()
    clock["now"] += 40 * 3600                                   # every event is now past retention
    store.sweep()
    store._enforce_global()
    assert store._total_bytes == actual(store) == 0
    fresh = InspectorStore(limits=LIMITS, clock=lambda: T0 + 10_000)
    fresh.load_state(state)
    fresh.hydrate(events(rows(100, seed=9)))
    fresh._enforce_global()
    assert fresh._total_bytes == actual(fresh) > 0
    fresh.restore_checkpoint(checkpoint)
    fresh._enforce_global()
    assert fresh._total_bytes == actual(fresh)
    fresh.reset_replay()
    fresh.hydrate(events(rows(50, seed=2)))
    fresh._enforce_global()
    assert fresh._total_bytes == actual(fresh)
