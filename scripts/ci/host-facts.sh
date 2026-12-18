# Source from a gate script:  . scripts/ci/host-facts.sh; ci_host_facts
# Prints what the exec host looked like when the gate started. The unit gate failed 7 of 7 runs on two hive nodes (hive-as-11-2-39 and
# -40) while others passed, with scattered timeouts in tests that had nothing in common; nothing in the log said how many CPUs the job
# really had or how busy the node was. Read-only and best-effort: a missing file prints `unknown`, it never fails the gate.
# A process of this user whose /proc/<pid>/exe is unreadable (non-dumpable, or a credential change) makes every process-table scan of the
# cleanup code refuse when it is, or descends from, a process named herdr ("process list unreadable: Permission denied: '/proc/N/exe'").
# On a shared node that failed the sweep tests of three shards with nothing in the log naming the cause. List them here, with the name and
# parent, so the one named herdr (or under one) is visible. HERDR_HOST_FACTS_PROC points the scan at another proc tree (the tests).
ci_uninspectable_processes() {
  python3 - <<'PY' 2>/dev/null || echo unknown
import os
root = os.environ.get("HERDR_HOST_FACTS_PROC") or "/proc"
try:
    names = sorted((n for n in os.listdir(root) if n.isdigit()), key=int)
except OSError:
    print("unknown (no /proc)")
    raise SystemExit(0)
found = []
for name in names:
    try:
        if os.stat(f"{root}/{name}").st_uid != os.getuid():
            continue
    except OSError:
        continue
    try:
        os.readlink(f"{root}/{name}/exe")
    except PermissionError:
        label = ""
        for key in ("comm", "status"):
            try:
                with open(f"{root}/{name}/{key}") as handle:
                    text = handle.read()
            except OSError:
                continue
            label += text.strip() if key == "comm" else " ppid " + next((l.split()[1] for l in text.splitlines() if l.startswith("PPid:")), "?")
        found.append(f"pid {name} ({label.strip() or 'name unreadable'})")
    except OSError:
        pass
print(", ".join(found) if found else "none")
PY
}

ci_host_facts() {
  local quota cpus load tmpfs mem busy
  cpus="$(python3 -c 'import os; print(len(os.sched_getaffinity(0)))' 2>/dev/null || echo unknown)"
  quota="$(. "$(dirname "${BASH_SOURCE[0]}")/pytest-parallel.sh"; herdr_cpu_quota 2>/dev/null)"
  quota="${quota:+$quota CPUs (effective, smallest on the cgroup path)}"
  if [ -z "$quota" ]; then
    command -v python3 >/dev/null 2>&1 && quota=none || quota=unknown
  fi
  load="$(cut -d' ' -f1-3 "$(. "$(dirname "${BASH_SOURCE[0]}")/pytest-parallel.sh"; herdr_loadavg_file)" 2>/dev/null || echo unknown)"
  tmpfs="$(df -P -T "${TMPDIR:-/tmp}" 2>/dev/null | awk 'NR==2 {print $2" "$7" ("$5" free of "$3" 1K blocks)"}')"
  mem="$(awk '/MemAvailable/ {printf "%d MiB available", $2/1024}' /proc/meminfo 2>/dev/null)"
  busy="$(ps -eo comm= 2>/dev/null | grep -cE '^(pytest|python3?|postgres)$' || true)"
  echo "host: $(hostname 2>/dev/null || echo unknown)"
  echo "cpus visible: $cpus (nproc: $(nproc 2>/dev/null || echo unknown))"
  echo "cgroup cpu quota: ${quota:-unknown}"
  echo "loadavg: $load; python/postgres processes on the node: ${busy:-unknown}"
  echo "memory: ${mem:-unknown}"
  echo "tmp filesystem: ${tmpfs:-unknown}"
  echo "processes of this user whose exe is unreadable: $(ci_uninspectable_processes)"
}
