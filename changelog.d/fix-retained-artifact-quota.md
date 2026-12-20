### Fixed: quota accounting for retracted artifacts

Deleting or discarding an artifact hides it and revokes shares. Its retained versions still count against the member storage limit. Housekeeping recalculates usage for existing accounts, so members near their limit may need an increased allowance. No blobs are deleted by this change.
