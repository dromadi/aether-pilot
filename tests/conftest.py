import pytest

from aether_pilot.screen import ScreenCapture


@pytest.fixture(autouse=True)
def _no_real_screen(monkeypatch):
    """Tests use made-up screens, so do not compare them with the one of this machine."""
    monkeypatch.setattr(ScreenCapture, "peek", None)
