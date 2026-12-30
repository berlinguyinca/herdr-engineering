### Fixed: Release private history after startup

After PostgreSQL recovery, the web repository keeps the current agent identity and a count per identity. It reads complete audit history when exporting a backup. Collaboration loads its verified log once at the recovered position. A changed or missing prefix blocks replay. Standalone imports keep their own history.
