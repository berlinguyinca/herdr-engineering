### Fixed: cross-harness artifact installation and fleet handoff checks

The standalone artifact installer reads the upstream lock, extracts the committed skill, checks all four harnesses and reports conflicting local copies. Fleet status includes each host's handoff gate and missing harness skills. The handoff installer passes ShellCheck at warning severity.
HERDR_ARTIFACT_REF is retired. Update the lock file to select a different revision.
