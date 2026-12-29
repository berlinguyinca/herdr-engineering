### Changed: Allocate event sequences without rescanning the stream
Each growing event stream tracks its next sequence. Imports and retention recalculate it from surviving events. Scheduler transactions advance the committed sequence only after a successful commit.
