### Added

The standalone `scripts/predrop-legacy-dump.sh` writes a private custom-format archive of the four previous recovery tables. It requires explicit PostgreSQL connection settings, decodes the archive before publication and refuses existing destinations. No drop migration is enabled.
