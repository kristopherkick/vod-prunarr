"""Use the real VOD models from the Dispatcharr checkout, so tests follow its schema."""
import os
from pathlib import Path

_path = Path(os.environ["DISPATCHARR_SRC"]) / "apps" / "vod" / "models.py"
exec(compile(_path.read_text(encoding="utf-8"), str(_path), "exec"))
