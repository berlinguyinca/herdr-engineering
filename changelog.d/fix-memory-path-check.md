### Fix: Report missing memory executables in restricted sessions

Memory hooks and MCP use the installed client path even when an IDE supplies a minimal PATH. Hooks report missing clients on stderr and allow startup to continue. Memory doctor checks the executable recorded in managed hook and MCP settings. Fixes #570.
