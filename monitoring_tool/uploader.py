"""Settings and upload to the model-training API."""
import json
from pathlib import Path
import requests

CONFIG = Path.home() / ".buildguard" / "config.json"
DEFAULTS = dict(port="", baud=921600, data_dir=str(Path.home() / "BuildGuardData"),
                use_script_dir=False, min_rate=80.0, max_loss=2.0, url="", auth_header="Authorization",
                token="", file_field="file", meta_field="metadata", timeout=60,
                auto_upload=False)


def data_dir(cfg):
    """Folder for recordings: data/ beside the scripts, or the configured path."""
    return Path(__file__).resolve().parent / "data" if cfg["use_script_dir"] else Path(cfg["data_dir"])


def load():
    try:
        return {**DEFAULTS, **json.loads(CONFIG.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save(cfg):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2))


def upload(cfg, path):
    """POST one session as multipart form data. Returns (ok, message)."""
    if not cfg["url"]:
        return False, "Set the upload URL in Settings first."
    side = path.with_suffix(".json")
    try:
        meta = json.loads(side.read_text())
        headers = {cfg["auth_header"]: cfg["token"]} if cfg["token"] else {}
        with path.open("rb") as f:
            r = requests.post(cfg["url"], headers=headers, timeout=cfg["timeout"],
                              files={cfg["file_field"]: (path.name, f, "text/csv")},
                              data={cfg["meta_field"]: json.dumps(meta)})
        if not r.ok:
            return False, f"Server answered {r.status_code}: {r.text[:200]}"
        meta["uploaded"] = True
        side.write_text(json.dumps(meta, indent=2))
        return True, f"Uploaded {path.name}"
    except (OSError, ValueError, requests.RequestException) as exc:
        return False, f"Upload failed: {exc}"
