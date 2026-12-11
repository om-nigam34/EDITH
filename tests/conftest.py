import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import fakes  # noqa: E402


@pytest.fixture(autouse=True)
def fake_network(request):
    """Every test except test_live.py gets fake live-data fetchers - no test touches the network."""
    if request.module.__name__.endswith("test_live"):
        yield
        return
    saved = fakes.install()
    yield
    fakes.restore(saved)