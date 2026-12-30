### Fixed: Keep application files readable in unprivileged containers
The deploy tool now checks out build inputs with a consistent file mask inside a private directory. A restrictive launch mask can no longer make the collaboration container restart because it cannot read its packaged configuration.
