"""Where the dashboard and each app answer. config/names.json is the one list:

    home   the name on the home network (Caddy, mDNS), HTTPS without a port
    short  the word an owner types after the box's bare name: http://homebrain/nc/
    port   the port on the box's private-network name (mesh.py)

The shell reads the same file through common.sh:name_of. config/Caddyfile is
static and repeats the home names; test_lan_https.sh compares the two.
"""
import json
import os

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "names.json"),
          encoding="utf-8") as f:
    NAMES = json.load(f)

HOME = [n["home"] for n in NAMES.values()]
HOME_URLS = {app: f"https://{n['home']}" for app, n in NAMES.items()}
SHORT = {n["short"]: app for app, n in NAMES.items()}
