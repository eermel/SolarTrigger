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


@pytest.mark.parametrize("slug", [
    "sony_sony_alpha_a6600_pc_control_842dd38c",
    "sony_sony_ilce_7m5_pc_control_f5c04507",
])
def test_legacy_usb_separate_measurements(slug):
    from backend.camera_community import catalog
    p = json.loads((ROOT / "configs/camera_profiles" / (slug + ".json")).read_text())
    t = json.loads((ROOT / "configs/camera_timing" / (slug + ".json")).read_text())
    old = document("usb", p)
    t["serial_number"] = "PRIVATE123"
    if t.get("timing_trials"):
        t["timing_trials"][0]["reason"] = "private log"
    d = document("usb", p, usb_timing=t)
    assert d["evidence"] == "usb_legacy_timing"
    assert d["usb_timing"]["timing"] == t["timing"]
    assert d["usb_timing"]["raw_timing"] == t["raw_timing"]
    assert d["measurement_sha256"] != old["measurement_sha256"]
    assert "PRIVATE123" not in json.dumps(d)
    assert "private log" not in json.dumps(d)
    assert unpack(pack(d)) == d
    assert from_issue(issue_body(pack(d))) == d
    assert review(d, [old])["decision"] == "REVIEW_REQUIRED"
    assert review(d, [d])["incoming_timing"] == d["usb_timing"]
    assert any(v["profile"]["backend"] == p["backend"] and
               v["evidence"] == "usb_legacy_timing" for v in catalog().values())
    d["usb_timing"]["timing"]["set_iso_ms"] += 1
    with pytest.raises(ValueError):
        verify(d)
    t["model"] = "Other model"
    with pytest.raises(ValueError):
        document("usb", p, usb_timing=t)


def test_legacy_timing_rejects_invalid_values():
    slug = "sony_sony_alpha_a6600_pc_control_842dd38c"
    p = json.loads((ROOT / "configs/camera_profiles" / (slug + ".json")).read_text())
    t = json.loads((ROOT / "configs/camera_timing" / (slug + ".json")).read_text())
    t["timing"]["set_iso_ms"] = -1
    with pytest.raises(ValueError):
        document("usb", p, usb_timing=t)


@pytest.mark.parametrize("override, expected", [
    (None, "Ov23lifHXUksT6UCzTZ8"),
    ("  alternative-public-id  ", "alternative-public-id"),
    ("", ""),
    ("   ", ""),
])
def test_github_default_and_override_offline(monkeypatch, override, expected):
    from flask import Flask
    from backend import camera_community_routes as routes

    if override is None:
        monkeypatch.delenv(routes.CLIENT_ID_ENV, raising=False)
    else:
        monkeypatch.setenv(routes.CLIENT_ID_ENV, override)

    starts = []
    def start(self, client_id, doc):
        starts.append(client_id)
        return {"session": "test"}
    monkeypatch.setattr(routes.Submission, "start", start)
    # Listing and exporting must never initiate authorization.
    p = json.loads(next((ROOT / "configs/camera_profiles").glob("*.json")).read_text())
    doc = document("usb", p)
    key = doc["measurement_sha256"]
    idle = [True]
    app = Flask(__name__)
    routes.register_camera_community(
        app, lambda: idle[0],
        reference=lambda action, identifier=None: (
            routes.catalog_entries({key: doc}) if action == "list"
            else doc if identifier == key else None
        ),
    )
    client = app.test_client()
    prefix = "/api/camera-community/"
    response = client.post(prefix + "list", json={})
    assert response.status_code == 200
    assert response.json["github_available"] is bool(expected)
    exported = client.post(prefix + "export", json={"id": key})
    assert exported.status_code == 200
    assert unpack(exported.data) == doc
    assert starts == []
    idle[0] = False
    assert client.post(prefix + "list", json={}).status_code == 409
    assert client.post(prefix + "start", json={"id": key, "confirmed": True}).status_code == 409
    assert starts == []
    idle[0] = True
    response = client.post(prefix + "start", json={"id": key, "confirmed": True})
    assert response.status_code == (200 if expected else 503)
    assert starts == ([expected] if expected else [])
