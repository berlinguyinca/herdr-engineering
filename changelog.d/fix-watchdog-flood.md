### Fixed: Memory use in the watchdog stress test

The Linux stress test drains and counts a runaway process's output as it arrives. It checks that the output was forwarded and that the watchdog still terminates the process on time.
