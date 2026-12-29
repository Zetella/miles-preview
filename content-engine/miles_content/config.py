import json
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "engine.config.json"


def load_config(path=DEFAULT):
    config = json.loads(Path(path).read_text("utf-8"))
    if config["safety"]["allowPaidCalls"]:
        raise ValueError("Paid calls are not permitted in Phase 1; leave safety.allowPaidCalls false.")
    return config
