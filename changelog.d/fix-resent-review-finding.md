### Fixed: a review finding resent after a restart is acknowledged as a duplicate

- Resending a stored v2 `review_finding` to a control plane that does not have its review in memory was refused as an unknown review, so the sender kept retrying. The stored receipt is now checked first: the same content is a duplicate, different content is a conflict. A new finding for an unknown review is still refused and uses no sequence number.
- `team` rows stay out of the activity feed and the event history on purpose, because they belong to one room. The test that asks for a decision about new event types now also follows constants imported from other modules and types written directly in SQL.
- The approved event types no longer list 16 names that only the supervisor's own audit file uses. A test now fails when the list names a type that nothing writes.
