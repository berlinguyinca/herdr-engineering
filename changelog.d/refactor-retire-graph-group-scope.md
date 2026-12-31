### Removed: the retired graph scope and node kind

New lineage events that ask for the retired visibility scope, or that write or link a node of the retired kind, are
refused with 400 before anything is stored. Stored events replay unchanged and stay readable by operators only; nodes
of the retired kind are now hidden from everyone else. A lineage envelope's retired id field is accepted and not
stored. `lineage_key_scopes` entries hold `rooms` only: the old second list is ignored with one startup warning.
