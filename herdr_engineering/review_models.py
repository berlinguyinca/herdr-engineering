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
    
    # Try loading from main config first
    try:
        cfg = load_config()
        if "review_models" in cfg:
            return _normalize_config(cfg["review_models"])
    except Exception as e:
        logger.debug("Could not load review_models from main config: %s", e)
    
    # Try dedicated config file
    if DEFAULT_CONFIG_PATH.exists():
        try:
            import yaml
            with open(DEFAULT_CONFIG_PATH) as f:
                data = yaml.safe_load(f) or {}
            return _normalize_config(data)
        except Exception as e:
            logger.warning("Could not load %s: %s", DEFAULT_CONFIG_PATH, e)
    
    # Fallback to defaults
    return {"available": DEFAULT_MODELS, "default": DEFAULT_MODELS[0]}


def _normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize the config structure."""
    result = {
        "available": data.get("available", DEFAULT_MODELS),
        "default": data.get("default", DEFAULT_MODELS[0])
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
    
    return False, f"Model '{model}' not in available list: {', '.join(available)}"
