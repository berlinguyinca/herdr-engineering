### Fix: keep the artifact relay configuration across container restarts

- The relay now reads the selected release's configuration from the persistent host directory during deployment and rollback. A private shell umask no longer blocks Nginx.
- Dry runs handle BSD stat, portable directory checks and empty arrays under the macOS system Bash (#586).
