# Review Model Configuration

## Overview

The `herdr-eng review request` command now supports a `--model` parameter to
select which reviewer model should handle the review (e.g., `codex`, `sonnet`,
`opus`).

## Configuration

Models are configured in one of two places:

1. **Main config** (`config.yaml`):
   ```yaml
   review_models:
     available:
       - opus
       - sonnet
       - codex
     default: opus
   ```

2. **Dedicated config** (`~/.config/herdr-engineering/review-models.yaml`):
   ```yaml
   available:
     - opus
     - sonnet
     - codex
   default: opus
   ```

The dedicated config file takes precedence if both exist.

## Usage

```sh
# Use default model
herdr-eng review request --repo herdr-engineering

# Specify a model
herdr-eng review request --model codex --repo herdr-engineering

# With other parameters
herdr-eng review request --model sonnet --repo herdr-engineering --session abc123
```

## Current Limitation

**Important**: The selected model is currently stored as metadata in the review
record, but the registration flow does not yet dispatch to the specified
reviewer. The Plannotator review system handles the actual review process,
and model selection is recorded for future reviewer routing integration.

This means:
- ✅ The model is validated against the configured list
- ✅ The model is persisted in the review record
- ⚠️  The model does not yet control which reviewer actually performs the review

Future work will integrate model selection with the reviewer dispatch mechanism
to enable true multi-model review routing.

## Validation

The configuration is validated at load time:
- `available` must be a list of strings (not a scalar or list with non-strings)
- `default` must be a string if provided
- If `default` is not specified, the first available model is used
- The default is automatically added to the available list if missing