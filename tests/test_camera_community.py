import io
import json
import zipfile
from pathlib import Path

import pytest

from backend.camera_community import document, pack, unpack, issue_body, from_issue, verify
from tools.camera_community_validate import review

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("profile", sorted((ROOT / "configs/camera_profiles").glob("*.json")))
def test_usb_export(profile):
    p = json.loads(profile.read_text())
    p["serial_number"] = "PRIVATE123"
    p["warnings"] = ["private log"]
    d = document("usb", p)
    raw = pack(d)
    assert unpack(raw) == d
    assert b"PRIVATE123" not in json.dumps(d).encode()
    assert from_issue(issue_body(raw)) == d
    assert review(d, [d])["decision"] == "DUPLICATE"


def test_sony_export_no_identity_and_recomputed():
    path = next((ROOT / "configs/sony_wifi_references/models").glob("*.json"))
    p = json.loads(path.read_text())
    p["credentials"] = {"password": "SECRET"}
    d = document("wifi", p)
    assert "mac_address" not in d["profile"]
    assert p["mac_address"] not in json.dumps(d)
    assert "SECRET" not in json.dumps(d)
    assert unpack(pack(d)) == d
    assert review(d, [])["decision"] == "REVIEW_REQUIRED"
    d["profile"]["timing_contract"]["set_overhead_ms"] += 50
    with pytest.raises(ValueError):
        verify(d)


def test_archive_rejects_traversal():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr("../characterization.json", "{}")
    with pytest.raises(ValueError):
        unpack(stream.getvalue())


def test_public_issue_once_and_no_token_retention():
    from backend.camera_community_routes import Submission, DEVICE_URL, TOKEN_URL, ISSUE_URL
    p = json.loads(next((ROOT / "configs/camera_profiles").glob("*.json")).read_text())
    d = document("usb", p)
    calls = []
    now = [0]
    def post(url, payload, token=None):
        calls.append(url)
        if url == DEVICE_URL:
            return dict(verification_uri="https://github.com/login/device", user_code="ABC-DEF",
                        interval=5, expires_in=600, device_code="private")
        if url == TOKEN_URL:
            return {"access_token": "token"}
        assert url == ISSUE_URL and token == "token"
        return {"number": 123}
    flow = Submission(post=post, clock=lambda: now[0])
    started = flow.start("id", d)
    assert "device_code" not in started
    assert flow.poll(started["session"])["status"] == "pending"
    now[0] = 5
    status = flow.poll(started["session"])
    assert status["status"] == "submitted"
    assert flow.pending is None
    with pytest.raises(ValueError):
        flow.poll(started["session"])
    assert calls.count(ISSUE_URL) == 1
