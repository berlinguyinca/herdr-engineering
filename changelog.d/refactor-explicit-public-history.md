### Changed: Restrict public activity to supported streams

The activity list, event history and live notifications filter unregistered stream types. PostgreSQL applies the filter before limiting result counts. Internal snapshot stores remain outside activity and retain their original database rows.
