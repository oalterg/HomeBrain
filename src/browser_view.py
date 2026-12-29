"""The page where a person uses the agent's browser: /browser/<token>.

The agent asks for it (scripts/mcp-browser.py: browser.handover) when a site
wants a person: a sign-in, a code, an "I am human" box. config/camofox/handover
lends the browser and remembers the token. The token is the only key, because
household members have no dashboard password: it is random, good for one
handover, and works at home and over the private network only.

The picture is VNC: noVNC in the page, a WebSocket to here, and x11vnc started
in the container for this one viewer. It talks over stdin and stdout, so no
port is open that a website or another program could reach.
"""
import hmac
import json
import logging
import secrets
import socket
import subprocess
import threading
import time

import requests
from flask import jsonify, render_template, request

import integrations
import mesh
import names

CAMOFOX = "http://127.0.0.1:9377"
CONTAINER = "homebrain-camofox-1"
CHECK_SECONDS = 3  # how soon a viewer notices that the handover is over


def register(app, sock, get_env, is_local_mode):
    def camofox(method, path, body=None):
        r = requests.request(method, CAMOFOX + path, json=body, timeout=60,
                             headers={"Authorization": f"Bearer {get_env().get('CAMOFOX_ACCESS_KEY', '')}"})
        return r.status_code, r.json()

    def lent(token):
        """True while this token's handover is on."""
        try:
            current = camofox("GET", "/handover")[1].get("token") or ""
        except (requests.RequestException, ValueError):
            return False
        return bool(current) and hmac.compare_digest(current.encode(), token.encode())

    @app.route("/api/integrations/self/browser/handover", methods=["POST"])
    def self_browser_handover():
        if not integrations._check_bearer():
            return jsonify({"error": "unauthorised"}), 401
        body = request.get_json(silent=True) or {}
        token = secrets.token_urlsafe(24)
        try:
            code, out = camofox("PUT", "/handover", {
                "userId": body.get("user"), "tabId": body.get("tab"), "token": token})
        except (requests.RequestException, ValueError):
            code, out = 502, {}
        if code != 200:
            return jsonify({"error": "Somebody else is using this browser right now. Try again in a few minutes."
                            if code == 423 else out.get("error") or "The browser cannot be handed over."}), code
        env = get_env()
        links = {"home_link": f"{names.HOME_URLS['dashboard']}/browser/{token}"}
        if env.get("MESH_DOMAIN") and not is_local_mode():
            links["link"] = f"{mesh.urls(env['MESH_DOMAIN'])['dashboard']}/browser/{token}"
        return jsonify({**links, "minutes": out.get("minutes")})

    @app.route("/browser/<token>")
    def browser_view(token):
        on = lent(token)
        return render_template("browser.html", on=on), 200 if on else 410, {
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"}

    @app.route("/browser/<token>/done", methods=["POST"])
    def browser_view_done(token):
        if lent(token):
            camofox("DELETE", "/handover")
            threading.Thread(target=_answer, args=(token,), daemon=True).start()
        return jsonify({"ok": True})

    @sock.route("/browser/<token>/screen")
    def browser_view_screen(ws, token):
        if not lent(token):
            return
        code, view = camofox("POST", "/handover/view", {
            "width": request.args.get("width", type=int), "height": request.args.get("height", type=int)})
        if code != 200:  # it has just ended
            return
        ours, theirs = socket.socketpair()
        # -noxdamage: Firefox's updates do not all arrive as damage events.
        viewer = subprocess.Popen(
            ["docker", "exec", "-i", "-e", f"DISPLAY={view['display']}", CONTAINER, "socat", "-",
             f"EXEC:x11vnc -inetd -q -nopw -noxdamage -clip {view['width']}x{view['height']}+0+0"],
            stdin=theirs, stdout=theirs, stderr=subprocess.DEVNULL)
        theirs.close()

        def to_person():
            try:
                while data := ours.recv(65536):
                    ws.send(data)
                ws.close()
            except Exception:  # either side is gone
                pass

        threading.Thread(target=to_person, daemon=True).start()
        try:
            check = time.monotonic() + CHECK_SECONDS
            while True:
                data = ws.receive(timeout=CHECK_SECONDS)
                if data:
                    ours.sendall(data if isinstance(data, bytes) else data.encode())
                if time.monotonic() > check:
                    if not lent(token):
                        break
                    check = time.monotonic() + CHECK_SECONDS
        except Exception:  # either side is gone
            pass
        finally:
            ours.close()  # ends socat, and with it x11vnc
            try:
                viewer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                viewer.kill()


def _answer(token):
    """Press "Ready to recheck" in the chat for the person: the agent waits for
    that (OpenClaw's ask_user), and they have just pressed Done."""
    def call(method, params):
        r = integrations._openclaw_cli(["gateway", "call", method, "--params", json.dumps(params), "--json"], timeout=60)
        return json.loads(r.stdout) if r.returncode == 0 else {}

    try:
        for asked in call("question.list", {}).get("questions", []):
            parts = asked.get("questions") or []
            if asked.get("status") == "pending" and token in json.dumps(parts):
                first = {q["questionId"]: [q["options"][0].get("value") or q["options"][0]["label"]] for q in parts}
                call("question.resolve", {"id": asked["id"], "answers": {"answers": first}})
    except (OSError, ValueError, LookupError, subprocess.SubprocessError) as e:
        logging.warning("browser handover: could not tell the agent: %s", e)
