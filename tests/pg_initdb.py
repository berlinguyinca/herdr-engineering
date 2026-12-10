"""One way to run ``initdb`` for test fixtures, immune to the CI agent's leaked locale.

The hive-heavy Woodpecker agents leak the host ``LANG=en_US.UTF-8`` into a Debian apptainer SIF that does not have that locale, so a
bare ``initdb`` inherits it as the cluster locale and exits 1. ``C.UTF-8`` is always built in. Every fixture that creates a cluster
goes through here, which also raises with initdb's own stderr (a bare ``capture_output=True`` + ``check=True`` threw it away).
"""
import subprocess

INITDB_LOCALE_ARGS = ("--locale=C.UTF-8", "--encoding=UTF8")


def run_initdb(initdb, data, *extra, env=None):
    """``initdb -D data --locale=C.UTF-8 --encoding=UTF8 *extra``; RuntimeError carrying stdout/stderr on failure."""
    cmd = [str(initdb), "-D", str(data), *INITDB_LOCALE_ARGS, *extra]
    done = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if done.returncode != 0:
        raise RuntimeError(f"initdb failed (exit {done.returncode}): {' '.join(cmd)}\n--- stderr ---\n{done.stderr}\n--- stdout ---\n{done.stdout}")
    return done
