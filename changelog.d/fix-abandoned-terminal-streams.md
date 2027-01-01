### Fix: close abandoned terminal previews before WebSocket upgrade

- A device rotating or changing panes can disconnect during terminal setup. Check the live connection after sizing and process creation, preserving normal cleanup and avoiding an upgrade assertion on disconnected clients.
