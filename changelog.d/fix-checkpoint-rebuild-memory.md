### Fixed: Give dedicated checkpoint rebuilds their own memory budget

The checkpoint-only job defaults to 48 GiB when full replay is explicitly enabled. Regular deploy prewarm defaults to 8 GiB, and both modes honor an explicit memory limit.
