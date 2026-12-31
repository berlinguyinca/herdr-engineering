### Fixed: Suppress duplicate tracker drafts across watcher pauses

Migration 0078 keeps a pending or open tracker receipt associated with recurring failures until a trusted integration records verified closure. Cancelled attempts are listed separately. It also records the position of a pause release among the settlements, so a clock change cannot carry earlier failures past a release. This change sends no messages.
