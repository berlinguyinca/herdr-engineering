### Removed: Native Pi activity collector

The control-plane CLI no longer polls runtime control sockets for live activity. The separate `feed-pi` snapshot importer still supports periodic reads. This change leaves stored records intact.
