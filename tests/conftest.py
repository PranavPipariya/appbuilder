import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
# Unit tests use scripted models; keep their (zero-cost) rows out of the real global cost ledger.
os.environ.setdefault("APPBUILDER_COST_LEDGER_DIR", tempfile.mkdtemp(prefix="ab-test-cost-"))
