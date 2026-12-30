### Fixed: Artifact queue delays during inspector rebuilds
The long-running worker keeps checking for report builds while it rebuilds inspector snapshots, compacts events or archives history. A one-shot pass still waits for maintenance to finish.
