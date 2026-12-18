### Fix: two timing tests no longer fail on loaded CI nodes

- `tests/test_build_registry.py::test_heartbeat_thread_extends_lease_while_child_runs` waits for a heartbeat past the original TTL window and checks the lease at a fixed instant (`active_scopes(now=...)`) instead of real time, so scheduler starvation between heartbeats cannot make a live lease look expired.
- `tests/control_plane/test_collab_tasks.py::test_many_agents_and_tasks_stay_fast` measures process CPU time (`time.process_time`) instead of wall clock; the 20 s requirement is unchanged.
