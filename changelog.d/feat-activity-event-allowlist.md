### Changed: activity and event history show only approved event types

- `GET /api/v1/activity`, the recent events a new `/api/v1/events/stream` client receives, and the assistant's activity summary show only the entity types listed in `PUBLIC_TYPES`. Before, every type not explicitly hidden was shown, so old mission events still appeared. Review gate and architecture events stay visible.
- `GET /api/v1/events` answers 404 for any other type, including the retired mission types. Nothing is deleted: the rows stay in the journal.
- Live events are unchanged. A new recorded type stays out of activity until it is added to the list, and a test fails until someone decides.
