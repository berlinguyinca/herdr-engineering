"""Configurable reviewer models for review requests.

Load from config.yaml (review_models section) or a separate
~/.config/herdr-engineering/review-models.yaml file.

Example config.yaml:
    review_models:
      available:
        - opus
        - sonnet
        - codex
        - gpt-4
      default: opus

Or use a dedicated file for model configuration.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "herdr-engineering" / "review-models.yaml"

# Fallback when no config is available
DEFAULT_MODELS = ["opus", "sonnet", "codex"]


def load_review_models_config() -> dict[str, Any]:
    """Load review model configuration.
    
    Returns:
        dict with keys:
        - available: list of allowed model names
        - default: default model name (if --model not specified)
    """
    from .config import load_config
    
    # Dedicated config file takes precedence (more specific)
    if DEFAULT_CONFIG_PATH.exists():
        try:
            import yaml
            with open(DEFAULT_CONFIG_PATH) as f:
                data = yaml.safe_load(f) or {}
            return _normalize_config(data)
        except Exception as e:
            logger.warning("Could not load %s: %s", DEFAULT_CONFIG_PATH, e)
    
    # Try loading from main config as fallback
    try:
        cfg = load_config()
        if "review_models" in cfg:
            return _normalize_config(cfg["review_models"])
    except Exception as e:
        logger.debug("Could not load review_models from main config: %s", e)
    
    # Fallback to defaults
    return {"available": DEFAULT_MODELS, "default": DEFAULT_MODELS[0]}


def _normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize the config structure."""
    available = data.get("available", DEFAULT_MODELS.copy())
    
    # Reject scalar strings - must be a list
    if isinstance(available, str):
        raise ValueError("'available' must be a list of model names, not a string")
    
    # Ensure it's actually a list
    if not isinstance(available, list):
        raise ValueError(f"'available' must be a list, got {type(available).__name__}")
    
    # Ensure all elements are strings
    for i, item in enumerate(available):
        if not isinstance(item, str):
            raise ValueError(f"'available'[{i}] must be a string, got {type(item).__name__}")
    
    # Only set default if explicitly provided, otherwise use first available
    if "default" in data:
        default = data["default"]
        # Validate default is a string
        if not isinstance(default, str):
            raise ValueError(f"'default' must be a string, got {type(default).__name__}")
    else:
        default = available[0] if available else DEFAULT_MODELS[0]
    
    # Make a copy to avoid mutating the fallback list
    available_copy = available.copy()
    
    result = {
        "available": available_copy,
        "default": default
    }
    
    # Ensure default is in available list
    if result["default"] not in result["available"]:
        result["available"].append(result["default"])
    
    return result


def validate_model(model: str, config: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    """Validate a model name against the configured list.
    
    Returns:
        (is_valid, error_message)
    """
    if config is None:
        config = load_review_models_config()
    
    available = config.get("available", [])
    if model in available:
        return True, None
    
    # Filter to only strings for the error message
    available_strs = [str(x) for x in available if isinstance(x, str)]
    return False, f"Model '{model}' not in available list: {', '.join(available_strs)}"
