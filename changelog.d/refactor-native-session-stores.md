### Changed: Native session and service persistence

The SQL stores accept direct session references. Service shutdown records the existing stop timestamp and reports stopped status on reads. Historical rows remain intact.
