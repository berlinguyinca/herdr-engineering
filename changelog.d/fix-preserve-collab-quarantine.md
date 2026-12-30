### Fixed: Preserve every journal column during collaboration repair

Repair uses named columns from the locked journal schema. If the quarantine table cannot represent a column, the transaction stops before moving any rows. Dry-run behavior remains unchanged.
