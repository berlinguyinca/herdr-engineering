### Fixed: unattended updates without a controller inventory

Set `FLEET_INVENTORY` to an absolute file path at installation to use an external inventory on Linux or macOS. The updater reports missing inventory as a skip, with setup instructions. Memory doctor distinguishes a host with no updater from an installed timer with no run record.
