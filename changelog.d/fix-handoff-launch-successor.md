### Fixed: Launch a successor during handoff

The context drain order now tells the source to launch the successor with the
queued briefing ID and wait for confirmation. The controller can reuse the same
successor and keep the source available for questions. It skips its checkpoint
when the source owns the launch so it cannot commit the successor’s edits.
