### Removed: Obsolete orchestration catalog reads

The operator API no longer serves the retired catalog, story, outcome, delivery or live activity pages. The health and settings catalogs now advertise the supported integrations. Existing session, service and activity APIs keep their authorization checks. Stored records are preserved.

Usage analytics can now be filtered by the exact session ID with `?session=`. Empty, repeated and unsupported filters are rejected. The obsolete stage-duration page and its API are removed.

The `control_plane.missions` configuration section is retired. It is no longer read or validated, so an existing section has no effect and can be deleted.
