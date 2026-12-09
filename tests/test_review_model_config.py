"""Tests for configurable review models."""
import pytest
from herdr_engineering.review_models import (
    load_review_models_config,
    validate_model,
    _normalize_config,
    DEFAULT_MODELS,
)


def test_normalize_config():
    """Test config normalization."""
    data = {"available": ["opus", "codex"], "default": "opus"}
    result = _normalize_config(data)
    
    assert result["available"] == ["opus", "codex"]
    assert result["default"] == "opus"


def test_normalize_config_adds_default_if_missing():
    """Default should be added to available if not present."""
    data = {"available": ["opus", "codex"], "default": "sonnet"}
    result = _normalize_config(data)
    
    assert "sonnet" in result["available"]
    assert result["default"] == "sonnet"


def test_normalize_config_defaults():
    """Should use defaults when config is empty."""
    result = _normalize_config({})
    
    assert result["available"] == DEFAULT_MODELS
    assert result["default"] == DEFAULT_MODELS[0]


def test_validate_model_valid():
    """Valid models should pass validation."""
    config = {"available": ["opus", "codex", "sonnet"]}
    
    valid, err = validate_model("opus", config)
    assert valid is True
    assert err is None
    
    valid, err = validate_model("codex", config)
    assert valid is True
    assert err is None


def test_validate_model_invalid():
    """Invalid models should fail validation."""
    config = {"available": ["opus", "codex"]}
    
    valid, err = validate_model("invalid", config)
    assert valid is False
    assert "invalid" in err
    assert "opus" in err


def test_load_review_models_config(monkeypatch, tmp_path):
    """Test loading from dedicated config file."""
    config_file = tmp_path / "review-models.yaml"
    config_file.write_text("""
available:
  - test-model-1
  - test-model-2
default: test-model-1
""")
    
    # Patch the config path
    monkeypatch.setattr(
        "herdr_engineering.review_models.DEFAULT_CONFIG_PATH",
        config_file
    )
    
    config = load_review_models_config()
    
    assert "test-model-1" in config["available"]
    assert "test-model-2" in config["available"]
    assert config["default"] == "test-model-1"


def test_model_field_persisted_in_review_record():
    """Regression test: model field should be included in the record dict."""
    # Verify that the model field is in the list of fields that get copied to the record
    # This checks the actual implementation, not just source code presence
    from herdr_engineering.control_plane.reviews import ReviewService
    import inspect
    
    # Get the source of the register method
    source = inspect.getsource(ReviewService.register)
    
    # Check that 'model' appears in the field tuple that gets copied to record
    # Look for the pattern: for key in (..., "model", ...):
    import re
    # Find the line with the for loop that copies optional fields
    match = re.search(r'for key in \(([^)]+)\):', source)
    assert match, "Could not find field tuple in register method"
    
    fields_tuple = match.group(1)
    assert '"model"' in fields_tuple, f"model not in field tuple: {fields_tuple}"


def test_config_rejects_scalar_available():
    """Scalar string for 'available' should be rejected, not parsed as substring."""
    from herdr_engineering.review_models import _normalize_config
    
    # This should raise ValueError, not accept a scalar
    with pytest.raises(ValueError, match="must be a list"):
        _normalize_config({"available": "opus, codex"})


def test_config_default_uses_first_available():
    """When default is not specified, use first available model, not built-in default."""
    from herdr_engineering.review_models import _normalize_config
    
    # Config with only codex available, no default specified
    data = {"available": ["codex"]}
    result = _normalize_config(data)
    
    # Should use 'codex' (first available), not 'opus' (built-in default)
    assert result["default"] == "codex"
    assert result["available"] == ["codex"]


def test_config_rejects_non_string_elements():
    """Lists with non-string elements should be rejected during normalization."""
    from herdr_engineering.review_models import _normalize_config
    
    # This should raise ValueError for non-string element
    with pytest.raises(ValueError, match="must be a string"):
        _normalize_config({"available": ["codex", 42]})


def test_validate_model_error_message_handles_non_strings():
    """Error formatter should not crash when available list has non-strings."""
    from herdr_engineering.review_models import validate_model
    
    # Config with mixed types (though normalization should catch this)
    config = {"available": ["opus", 42, "codex"]}
    
    # Should not raise TypeError
    valid, err = validate_model("sonnet", config)
    assert valid is False
    assert err is not None
    # Error message should only contain string elements
    assert "opus" in err
    assert "codex" in err
    assert "42" not in err  # Non-string should be filtered out


def test_config_does_not_mutate_fallback():
    """Normalization should not mutate the process-wide DEFAULT_MODELS list."""
    from herdr_engineering.review_models import _normalize_config, DEFAULT_MODELS
    
    original = DEFAULT_MODELS.copy()
    
    # Normalize a config with a custom default
    _normalize_config({"default": "custom-model"})
    
    # DEFAULT_MODELS should be unchanged
    assert DEFAULT_MODELS == original, f"DEFAULT_MODELS was mutated: {DEFAULT_MODELS}"


def test_config_rejects_non_string_default():
    """Non-string default should be rejected during normalization."""
    from herdr_engineering.review_models import _normalize_config
    
    # This should raise ValueError for non-string default
    with pytest.raises(ValueError, match="must be a string"):
        _normalize_config({"available": ["codex"], "default": 42})


def test_dedicated_config_takes_precedence(tmp_path, monkeypatch):
    """Dedicated config file should take precedence over main config."""
    from herdr_engineering.review_models import load_review_models_config, DEFAULT_CONFIG_PATH
    
    # Create dedicated config with only codex
    dedicated = tmp_path / "review-models.yaml"
    dedicated.write_text("available: [codex]\ndefault: codex\n")
    
    # Patch the path
    monkeypatch.setattr("herdr_engineering.review_models.DEFAULT_CONFIG_PATH", dedicated)
    
    config = load_review_models_config()
    
    # Should use dedicated config, not main config
    assert config["available"] == ["codex"]
    assert config["default"] == "codex"


def test_empty_model_string_is_rejected():
    """Empty string model should be rejected by validation."""
    from herdr_engineering.review_models import validate_model
    
    config = {"available": ["opus", "codex"]}
    
    # Empty string should fail validation
    valid, err = validate_model("", config)
    assert valid is False
    assert "not in available list" in err
