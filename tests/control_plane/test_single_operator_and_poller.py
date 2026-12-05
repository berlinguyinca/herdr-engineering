"""Single-operator mode (the open listener acts as the operator) and the GitHub App permission allowlist."""
import pytest

from herdr_engineering import github_auth
from herdr_engineering.control_plane.api import ControlPlaneServer
from herdr_engineering.control_plane.repo import ControlPlaneRepo


def test_the_server_refuses_single_operator_together_with_api_keys():
    with pytest.raises(ValueError, match="single_operator"):
        ControlPlaneServer(ControlPlaneRepo(), api_keys={"k" * 20: "operator"}, single_operator=True)
    ControlPlaneServer(ControlPlaneRepo(), single_operator=True)               # loopback, no keys: fine
    assert ControlPlaneServer(ControlPlaneRepo()).single_operator is False


def test_the_allowlist_gained_pull_requests_read_and_nothing_writable():
    assert github_auth._permissions({"pull_requests": "read", "metadata": "read"}) == {"metadata": "read", "pull_requests": "read"}
    for bad in ({"pull_requests": "write"}, {"pull_requests": "admin"}, {"statuses": "read"}, {"contents": "write"}):
        with pytest.raises(ValueError):
            github_auth._permissions(bad)
