"""Pure helpers (no browser): option validation, model aliases, parsing of Flow's on-page text."""
from __future__ import annotations

import re

COMMANDS = {"image": "/image", "video": "/video", "animate": "/animate"}

# Menu labels as Flow shows them (Dec 2026). Matching is by case-insensitive substring, so a
# renamed model ("Nano Banana 3.1") still matches an alias's core words when possible.
IMAGE_MODELS = {
    "nano-banana-3": "Nano Banana 3",
    "nano-banana-2.1": "Nano Banana 2.1",
    "nano-banana-2-lite": "Nano Banana 2 Lite",
}
RETIRED_MODELS = {"nano-banana-pro": "nano-banana-3"}  # Flow stopped offering it on Dec 22 2026
VIDEO_MODELS = {
    "omni-flash": "Omni 1.2 Flash",
    "veo-3.1-lite": "Veo 3.1 - Lite",
    "veo-3.1-lite-low": "Veo 3.1 - Lite [Lower Priority]",
}
IMAGE_ASPECTS = ["8:1", "4:1", "21:9", "16:9", "3:2", "4:3", "5:4", "1:8", "1:4", "9:16", "2:3", "3:4", "4:5", "1:1"]
VIDEO_ASPECTS = ["16:9", "9:16"]
RESOLUTIONS = ["360p", "720p"]
VIDEO_SECONDS = (3, 15)
OUTPUTS = (1, 4)

PROJECT_RE = re.compile(r"/project/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
CREDITS_RE = re.compile(r"use\s+([\d,]+)\s+credits?", re.I)
SECONDS_RE = re.compile(r"(\d+)\s*(?:Sec|s\b)", re.I)
PERCENT_RE = re.compile(r"(?<!\d)(\d{1,3})\s?%")
FAIL_RE = re.compile(r"\b(failed|couldn.t generate|could not generate|try again|violat|policy|unable to generate|error)\b", re.I)
PENDING_RE = re.compile(r"\b(generating|queued|in queue|pending|starting|uploading|processing)\b", re.I)


def resolve_model(kind: str, model: str | None) -> str | None:
    """Alias or label -> the label to click. None = keep Flow's current choice."""
    if not model:
        return None
    table = IMAGE_MODELS if kind == "image" else VIDEO_MODELS
    key = model.strip().lower().replace(" ", "-")
    if key in table:
        return table[key]
    if key in RETIRED_MODELS:
        raise ValueError(f"Google Flow no longer offers {model!r}. Use {RETIRED_MODELS[key]!r} instead.")
    for label in table.values():
        if model.strip().lower() == label.lower():
            return label
    # Unknown: pass through, matched as substring against the live menu.
    return model.strip()


def validate_aspect(kind: str, aspect: str | None) -> str | None:
    if not aspect:
        return None
    a = aspect.strip().replace("x", ":").replace("/", ":")
    allowed = IMAGE_ASPECTS if kind == "image" else VIDEO_ASPECTS
    if a not in allowed:
        raise ValueError(f"aspect {aspect!r} not offered for {kind}; choose one of {', '.join(allowed)}")
    return a


def validate_resolution(res: str | None) -> str | None:
    if not res:
        return None
    r = res.strip().lower()
    if not r.endswith("p"):
        r += "p"
    if r not in RESOLUTIONS:
        raise ValueError(f"resolution {res!r} not offered; choose {', '.join(RESOLUTIONS)}")
    return r


def validate_seconds(sec: int | None) -> int | None:
    if sec is None:
        return None
    lo, hi = VIDEO_SECONDS
    if not lo <= int(sec) <= hi:
        raise ValueError(f"length {sec}s out of range; Flow offers {lo}-{hi} s")
    return int(sec)


def validate_outputs(n: int | None) -> int | None:
    if n is None:
        return None
    lo, hi = OUTPUTS
    if not lo <= int(n) <= hi:
        raise ValueError(f"outputs {n} out of range; Flow offers x{lo}-x{hi}")
    return int(n)


def parse_project_id(text: str) -> str | None:
    m = PROJECT_RE.search(text or "")
    if m:
        return m.group(1)
    t = (text or "").strip()
    return t if re.fullmatch(r"[0-9a-f-]{36}", t) else None


def parse_credits(text: str) -> int | None:
    m = CREDITS_RE.search(text or "")
    return int(m.group(1).replace(",", "")) if m else None


def parse_seconds_label(text: str) -> int | None:
    m = SECONDS_RE.search(text or "")
    return int(m.group(1)) if m else None


def classify_tile(text: str, has_media: bool) -> dict:
    """Decide a tile's state from its visible text and whether a thumbnail/video is present."""
    t = text or ""
    pct = PERCENT_RE.search(t)
    if FAIL_RE.search(t) and not has_media:
        return {"state": "failed", "progress": None}
    if pct and int(pct.group(1)) < 100:
        return {"state": "pending", "progress": int(pct.group(1))}
    if PENDING_RE.search(t) and not has_media:
        return {"state": "pending", "progress": None}
    if has_media:
        return {"state": "done", "progress": 100}
    return {"state": "pending", "progress": None}


def check_credit_cap(credits: int | None, max_credits: int | None) -> None:
    if max_credits is None or credits is None:
        return
    if credits > max_credits:
        raise ValueError(f"this generation would use {credits} credits, over the cap of {max_credits}")


def safe_filename(name: str, default: str = "flow") -> str:
    s = re.sub(r"[^\w.\- ]+", "", name or "").strip().replace(" ", "_")
    return (s or default)[:80]


def validate_generate(kind: str, prompt: str, model=None, aspect=None, resolution=None, seconds=None,
                      outputs=None, start_frame=None, end_frame=None, **_) -> dict:
    """All option checks that need no browser. Returns the normalized values."""
    if kind not in COMMANDS:
        raise ValueError(f"kind must be one of {list(COMMANDS)}")
    if not prompt or not prompt.strip():
        raise ValueError("prompt is empty")
    media = "image" if kind == "image" else "video"
    if kind == "image" and (resolution or seconds):
        raise ValueError("resolution/seconds apply to video only")
    if kind != "animate" and (start_frame or end_frame):
        raise ValueError("start/end frames need kind 'animate' (or pass the still as an ingredient to 'video')")
    return {"model": resolve_model(media, model), "aspect": validate_aspect(media, aspect),
            "resolution": validate_resolution(resolution), "seconds": validate_seconds(seconds),
            "outputs": validate_outputs(outputs)}


def upload_name(path) -> str:
    """Name a local picture gets in Flow: its own name plus a fingerprint of its contents."""
    import hashlib
    from pathlib import Path
    p = Path(path)
    return f"{p.stem[:60]}-{hashlib.sha256(p.read_bytes()).hexdigest()[:8]}{p.suffix.lower()}"
