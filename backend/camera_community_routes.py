"""Explicit, bounded review submission. No GitHub token is persisted or returned."""
import io
import json
import os
import re
import secrets
import threading
import time
from urllib import request as http, parse

from backend.camera_community import catalog, catalog_entries, pack, issue_body
from backend.sony_registry_operations import valid_browser_origin

REPOSITORY = "eermel/SolarTrigger"
CLIENT_ID_ENV = "SOLARTRIGGER_GITHUB_CLIENT_ID"
# Public OAuth application identifier, not a credential. An empty override disables submission.
DEFAULT_CLIENT_ID = "Ov23lifHXUksT6UCzTZ8"
DEVICE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
ISSUE_URL = f"https://api.github.com/repos/{REPOSITORY}/issues"


class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_post(url, data, token=None):
    headers = {"Accept": "application/json", "User-Agent": "SolarTrigger-camera-community"}
    if token:
        headers.update(Authorization="Bearer " + token, **{"Content-Type": "application/json"})
        body = json.dumps(data).encode()
    else:
        body = parse.urlencode(data).encode()
    req = http.Request(url, data=body, headers=headers, method="POST")
    with http.build_opener(NoRedirect()).open(req, timeout=8) as response:
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError("Oversized GitHub response")
        return json.loads(raw)


class Submission:
    """One bounded in-memory authorization; polling never retries issue creation."""
    def __init__(self, post=github_post, clock=time.monotonic):
        self.post = post
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = None

    def start(self, client_id, doc):
        with self.lock:
            now = self.clock()
            if self.pending and self.pending["expires"] > now:
                raise ValueError("Another authorization is pending; cancel or wait for expiry")
            self.pending = None
            body = issue_body(pack(doc))
            response = self.post(DEVICE_URL, {"client_id": client_id, "scope": "public_repo"})
            if response.get("verification_uri") != "https://github.com/login/device":
                raise ValueError("Unexpected GitHub authorization URL")
            interval = max(5, int(response["interval"]))
            expires = min(900, int(response["expires_in"]))
            if not 0 < expires <= 900 or not 5 <= interval <= 60:
                raise ValueError("Invalid GitHub authorization lifetime")
            code = response["user_code"]
            if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9-]{4,16}", code):
                raise ValueError("Invalid GitHub authorization code")
            sid = secrets.token_urlsafe(32)
            self.pending = dict(id=sid, client_id=client_id, device_code=response["device_code"],
                                expires=self.clock()+expires, interval=interval, next=self.clock()+interval,
                                title=f"Camera characterization: {doc['profile']['model']} ({doc['transport']})",
                                body=body)
            return dict(session=sid, user_code=code, verification_uri=response["verification_uri"],
                        interval=interval, expires_in=expires)

    def poll(self, sid):
        with self.lock:
            p = self.pending
            if not p or not isinstance(sid, str) or not secrets.compare_digest(p["id"], sid):
                raise ValueError("Unknown authorization")
            now = self.clock()
            if now >= p["expires"]:
                self.pending = None
                return {"status": "expired"}
            if now < p["next"]:
                return {"status": "pending", "interval": max(1, int(p["next"]-now)+1)}
            p["next"] = now+p["interval"]
            r = self.post(TOKEN_URL, {"client_id": p["client_id"], "device_code": p["device_code"],
                                     "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            if r.get("error") in ("authorization_pending", "slow_down"):
                if r["error"] == "slow_down":
                    p["interval"] += 5
                    p["next"] = now+p["interval"]
                return {"status": "pending", "interval": p["interval"]}
            self.pending = None
            token = r.get("access_token")
            if not token:
                return {"status": "denied"}
            # Consume before the irreversible call. Never retry an uncertain POST.
            try:
                result = self.post(ISSUE_URL, {"title": p["title"], "body": p["body"]}, token)
                number = result["number"]
                if type(number) is not int or number <= 0:
                    raise ValueError("Invalid issue number")
            except Exception:
                return {"status": "unknown", "message": "Check GitHub issues before trying again."}
            return {"status": "submitted", "url": f"https://github.com/{REPOSITORY}/issues/{number}"}

    def cancel(self, sid):
        with self.lock:
            if self.pending and isinstance(sid,str) and secrets.compare_digest(self.pending["id"],sid):
                self.pending = None


def local_reference(action, key=None):
    docs = catalog()
    return catalog_entries(docs) if action == "list" else docs.get(key)


def register_camera_community(app, idle, reference=local_reference):
    from flask import jsonify, request, send_file
    submission = Submission()

    @app.post("/api/camera-community/<action>")
    def camera_community(action):
        if not valid_browser_origin(request.headers.get("Origin"), request.host_url,
            remote_addr=request.remote_addr, forwarded_proto=request.headers.get("X-Forwarded-Proto"),
            fetch_site=request.headers.get("Sec-Fetch-Site")):
            return jsonify(error="Cross-origin request rejected"), 403
        if not request.is_json or request.content_length is None or request.content_length > 4096:
            return jsonify(error="Invalid JSON request"), 400
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Invalid request"), 400
        try:
            if action == "cancel":
                submission.cancel(payload.get("session"))
                return jsonify(status="cancelled")
            if not idle():
                return jsonify(error="Stop Trigger and maintenance before sharing"), 409
            if action == "poll":
                return jsonify(submission.poll(payload.get("session")))
            if action not in ("list", "export", "start"):
                return jsonify(error="Unknown action"), 404
            client_id = os.environ.get(CLIENT_ID_ENV, DEFAULT_CLIENT_ID).strip()
            if action == "list":
                return jsonify(github_available=bool(client_id), cameras=reference("list"))
            key = payload.get("id")
            doc = reference("get", key) if isinstance(key, str) else None
            if doc is None:
                return jsonify(error="Reference changed or not available; refresh list"), 409
            if action == "export":
                return send_file(io.BytesIO(pack(doc)), mimetype="application/zip", as_attachment=True,
                                 download_name=f"solartrigger-camera-{key[:12]}.zip")
            if not client_id:
                return jsonify(error="GitHub application client ID is not configured; export ZIP instead"), 503
            if payload.get("confirmed") is not True:
                return jsonify(error="Public contribution confirmation required"), 400
            return jsonify(submission.start(client_id,doc))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return jsonify(error="Invalid, unavailable or oversized contribution; refresh or export ZIP"), 400
        except Exception:
            # Never log or forward raw OAuth responses, credentials or paths.
            return jsonify(error="Contribution service unavailable; no automatic retry"), 503
