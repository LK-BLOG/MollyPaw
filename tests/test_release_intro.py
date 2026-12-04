import json

from agent import release_intro, version


def test_intro_is_only_dismissed_for_matching_version(monkeypatch):
    assert release_intro.status()["show"] is True
    assert release_intro.dismiss("wrong-version")["ok"] is False
    assert release_intro.status()["show"] is True
    assert release_intro.dismiss(version.APP_VERSION)["ok"] is True
    assert release_intro.status()["show"] is False
    # A new release must get its own introduction.
    monkeypatch.setattr(version, "APP_VERSION", "9.9.9")
    assert release_intro.status()["show"] is True


def test_intro_acknowledgment_preserves_config_and_survives_reload(isolated_data_dir):
    import importlib
    from pathlib import Path
    config = Path(isolated_data_dir) / "config.json"
    config.write_text('{"api_key":"test-only-do-not-touch"}', encoding="utf-8")
    before = config.read_bytes()
    release_intro.dismiss(version.APP_VERSION)
    importlib.reload(release_intro)
    assert release_intro.status()["show"] is False
    assert config.read_bytes() == before


def test_invalid_intro_state_recovers(isolated_data_dir):
    from pathlib import Path
    state = Path(isolated_data_dir) / "release-intro.json"
    for malformed in ("{", "[]", '{"seen_versions":null}'):
        state.write_text(malformed, encoding="utf-8")
        assert release_intro.status()["show"] is True
        assert release_intro.dismiss(version.APP_VERSION)["ok"] is True
        assert json.loads(state.read_text())["seen_versions"] == [version.APP_VERSION]
