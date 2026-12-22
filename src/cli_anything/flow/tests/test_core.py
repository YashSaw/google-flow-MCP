"""Unit tests: no browser, no network."""
import json
import os

import pytest
from click.testing import CliRunner

from cli_anything.flow.core import options as O
from cli_anything.flow.core import session as S


# ---------------------------------------------------------------- options
@pytest.mark.parametrize("alias,label", [
    ("Nano Banana 3", "Nano Banana 3"), ("nano banana 2.1", "Nano Banana 2.1"),
])
def test_image_model_aliases(alias, label):
    assert O.resolve_model("image", alias) == label


def test_video_model_aliases():
    assert O.resolve_model("video", "omni-flash") == "Omni 1.2 Flash"
    assert O.resolve_model("video", "veo-3.1-lite") == "Veo 3.1 - Lite"
    assert O.resolve_model("video", "veo-3.1-lite-low").endswith("[Lower Priority]")


def test_model_none_and_passthrough():
    assert O.resolve_model("video", None) is None
    assert O.resolve_model("video", "Veo 4 Ultra") == "Veo 4 Ultra"


def test_aspect_image_and_video():
    assert O.validate_aspect("image", "21:9") == "21:9"
    assert O.validate_aspect("video", "9x16") == "9:16"
    assert O.validate_aspect("video", "16/9") == "16:9"
    assert O.validate_aspect("video", None) is None
    with pytest.raises(ValueError):
        O.validate_aspect("video", "1:1")
    with pytest.raises(ValueError):
        O.validate_aspect("image", "7:3")


def test_resolution():
    assert O.validate_resolution("720") == "720p"
    assert O.validate_resolution("360P") == "360p"
    with pytest.raises(ValueError):
        O.validate_resolution("1080p")


def test_seconds_and_outputs_ranges():
    assert O.validate_seconds(3) == 3 and O.validate_seconds(15) == 15
    for bad in (2, 16):
        with pytest.raises(ValueError):
            O.validate_seconds(bad)
    assert O.validate_outputs(4) == 4
    with pytest.raises(ValueError):
        O.validate_outputs(5)
    assert O.validate_outputs(None) is None


def test_parse_project_id():
    u = "00000000-1111-2222-3333-444444444444"
    assert O.parse_project_id(f"https://flow.google.com/project/{u}") == u
    assert O.parse_project_id(u) == u
    assert O.parse_project_id("hello") is None
    assert O.parse_project_id("") is None


def test_parse_credits_and_seconds():
    assert O.parse_credits("Length 7 Sec Generating will use 21 credits") == 21
    assert O.parse_credits("will use 1,200 credits") == 1200
    assert O.parse_credits("Generating will use 0 credits") == 0
    assert O.parse_credits("nothing") is None
    assert O.parse_seconds_label("Length 7 Sec") == 7
    assert O.parse_seconds_label("Length") is None
    assert O.parse_seconds_label("Veo 3.1 - Lite crop_9_16 4s x1") == 4


@pytest.mark.parametrize("text,has_media,state", [
    ("Red apple rotating", True, "done"),
    ("Generating 42%", False, "pending"),
    ("45%", True, "pending"),
    ("Queued", False, "pending"),
    ("Generation failed. Try again", False, "failed"),
    ("", False, "pending"),
])
def test_classify_tile(text, has_media, state):
    assert O.classify_tile(text, has_media)["state"] == state


def test_classify_progress_value():
    assert O.classify_tile("Generating 42%", False)["progress"] == 42


def test_credit_cap():
    O.check_credit_cap(21, 30)
    O.check_credit_cap(None, 5)
    O.check_credit_cap(99, None)
    with pytest.raises(ValueError):
        O.check_credit_cap(42, 30)


def test_safe_filename():
    assert O.safe_filename("Dog / lying: on X-ray?") == "Dog__lying_on_X-ray"
    assert O.safe_filename("") == "flow"
    assert len(O.safe_filename("a" * 300)) == 80


# ---------------------------------------------------------------- session
@pytest.fixture
def spath(tmp_path):
    return tmp_path / "s" / "session.json"


def test_empty_session(spath):
    s = S.load_session(spath)
    assert s == {"version": 1, "project": None, "history": []}


def test_roundtrip(spath):
    s = S.empty_session()
    S.set_project(s, "abc", "Title")
    S.record(s, "generate_video", prompt="p", status="done")
    S.save_session(s, spath)
    s2 = S.load_session(spath)
    assert S.current_project_id(s2) == "abc"
    assert s2["history"][0]["kind"] == "generate_video"


def test_dry_run_does_not_write(spath):
    S.save_session(S.empty_session(), spath, dry_run=True)
    assert not spath.exists()


def test_corrupt_json_recovers(spath):
    spath.parent.mkdir(parents=True)
    spath.write_text("{not json")
    assert S.load_session(spath)["project"] is None


def test_overwrite_shorter_content(spath):
    s = S.empty_session()
    for i in range(50):
        S.record(s, "x", prompt="y" * 100)
    S.save_session(s, spath)
    S.save_session(S.empty_session(), spath)
    json.loads(spath.read_text())  # no leftover bytes from the longer write


def test_history_capped(spath):
    s = S.empty_session()
    for i in range(S.MAX_HISTORY + 25):
        S.record(s, "x", i=i)
    S.save_session(s, spath)
    h = S.load_session(spath)["history"]
    assert len(h) == S.MAX_HISTORY and h[-1]["i"] == S.MAX_HISTORY + 24


def test_clear_project():
    s = S.set_project(S.empty_session(), "a")
    assert S.current_project_id(S.set_project(s, None)) is None


def test_unknown_keys_dropped(spath):
    spath.parent.mkdir(parents=True)
    spath.write_text(json.dumps({"project": {"id": "z"}, "junk": 1, "history": "bad"}))
    s = S.load_session(spath)
    assert "junk" not in s and s["history"] == []


# ---------------------------------------------------------------- CLI (in-process)
@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "SESSION_PATH", tmp_path / "session.json")
    return CliRunner()


def test_cli_help(runner):
    from cli_anything.flow.flow_cli import cli
    r = runner.invoke(cli, ["--help"])
    assert r.exit_code == 0 and "video" in r.output


def test_cli_models_json(runner):
    from cli_anything.flow.flow_cli import cli
    r = runner.invoke(cli, ["--json", "models"])
    d = json.loads(r.output)
    assert "Omni 1.2 Flash" in d["video_models"].values()


def test_cli_project_current_empty(runner):
    from cli_anything.flow.flow_cli import cli
    r = runner.invoke(cli, ["--json", "project", "current"])
    assert r.exit_code == 0 and json.loads(r.output) is None


def test_cli_bad_option_json_error(runner, monkeypatch):
    from cli_anything.flow.flow_cli import cli
    from cli_anything.flow import daemon as D

    def no_browser(*a, **k):
        raise AssertionError("validation must fail before any browser call")

    monkeypatch.setattr(D, "call", no_browser)
    r = runner.invoke(cli, ["--json", "video", "x", "--aspect", "1:1", "--project", "00000000-1111-2222-3333-444444444444"])
    assert r.exit_code == 1
    assert "aspect" in json.loads(r.output)["error"]


def test_validate_generate():
    v = O.validate_generate("video", "p", model="omni-flash", aspect="9x16", resolution="720", seconds=7, outputs=1)
    assert v == {"model": "Omni 1.2 Flash", "aspect": "9:16", "resolution": "720p", "seconds": 7, "outputs": 1}
    for bad in [dict(kind="image", prompt="p", seconds=5), dict(kind="video", prompt="p", start_frame="a.jpg"),
                dict(kind="gif", prompt="p"), dict(kind="video", prompt="  ")]:
        with pytest.raises(ValueError):
            O.validate_generate(**bad)


def test_retired_model_says_what_to_use():
    with pytest.raises(ValueError, match="nano-banana-3"):
        O.resolve_model("image", "Nano Banana Pro")


def test_upload_name_follows_the_picture_not_the_file_name(tmp_path):
    p = tmp_path / "D3.jpg"
    p.write_bytes(b"old picture")
    a = O.upload_name(p)
    assert a == O.upload_name(p) and a.startswith("D3-") and a.endswith(".jpg")
    p.write_bytes(b"fixed picture")
    assert O.upload_name(p) != a
