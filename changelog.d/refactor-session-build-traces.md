### Changed: Trace builds by agent session

Build records and cache responses now expose only the validated session reference. Unknown build filters return a client error. Registry version 2 preserves existing rows and ignores retired fields. Upgrade the Pi build extension alongside the CLI since older extensions can send an unsupported trace option.
