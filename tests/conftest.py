import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import os
os.environ["KITEBOT_FEEDS"] = "0"     # no network in tests
import tempfile
os.environ["KITE_TOKEN_FILE"] = os.path.join(tempfile.mkdtemp(), "kite_token.json")   # never touch ~/.kitebot
os.environ.pop("KITE_API_KEY", None); os.environ.pop("KITE_API_SECRET", None)
