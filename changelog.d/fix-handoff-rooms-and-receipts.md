### Fixed: Handoff chains stay in one room, and a retry with other content is refused after a lost acknowledgement

- A handoff chain joins only handoffs of the same room. Handoffs without a room join only each other. The out and back pair of a vision delegation follows the same rule. The room of a handoff Pi reports is the one its visibility scope names; the graph API now returns it as `room_id` on handoff nodes.
- When a client resends an event whose row is already stored but no longer in memory, the stored content is now compared as well. Other content under the same event id gets HTTP 409. Before, it was acknowledged as a duplicate and the new content was lost. Rows stored before content digests existed are still acknowledged by their source and sequence.
