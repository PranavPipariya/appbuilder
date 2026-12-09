import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
# Unit tests use scripted models; keep their (zero-cost) rows out of the real global cost ledger.
os.environ.setdefault("APPBUILDER_COST_LEDGER_DIR", tempfile.mkdtemp(prefix="ab-test-cost-"))


import pytest


@pytest.fixture(autouse=True)
def _no_live_credit_check(monkeypatch):
    """Tests never ask OpenRouter for the key's balance (F103's check is network)."""
    import appbuilder.models as models
    monkeypatch.setattr(models, "credit_left", lambda: None)
