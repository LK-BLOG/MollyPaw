"""Remember dismissed release introductions separately from API configuration."""
import json
import os
import tempfile
import threading

from agent.paths import data_dir
from agent import version

_lock = threading.Lock()


def _seen_versions():
    try:
        with open(os.path.join(data_dir(), "release-intro.json"), encoding="utf-8") as stream:
            data = json.load(stream)
        seen = data.get("seen_versions", [])
        return [item for item in seen if isinstance(item, str)] if isinstance(seen, list) else []
    except (OSError, ValueError, AttributeError):
        return []


def status():
    with _lock:
        return {"ok": True, "version": version.APP_VERSION,
                "show": version.APP_VERSION not in _seen_versions()}


def dismiss(release_version):
    with _lock:
        if release_version != version.APP_VERSION:
            return {"ok": False, "error": "Release version does not match this application."}
        seen = _seen_versions()
        if release_version not in seen:
            seen.append(release_version)
        path = os.path.join(data_dir(), "release-intro.json")
        fd, temporary = tempfile.mkstemp(prefix="release-intro-", suffix=".tmp", dir=data_dir())
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"seen_versions": seen[-32:]}, stream)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {"ok": True}
