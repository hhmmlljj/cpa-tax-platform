import os
import tempfile
from pathlib import Path

# Point the app at a throwaway SQLite file before it is imported.
_db = Path(tempfile.mkdtemp()) / "test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_db}"
