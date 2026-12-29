import json
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "engine.config.json"


def load_config(path=DEFAULT):
    config = json.loads(Path(path).read_text("utf-8"))
    if "phase3c" not in config:
        config["phase3c"] = {}
    return config
