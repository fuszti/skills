"""Join the handless voice hub from another skill's server (grill-deck, the shorts feed). Standard library only.

    sys.path.insert(0, "<skills>/handless/scripts"); from hubclient import HubClient
    hub = HubClient("grill-deck:my-slug", "grill-deck: My subject", "http://127.0.0.1:8790/api/heard")
    if hub.connect(focus=True):  # starts the hub (no browser, no camera) when it is not running yet
        ...  # the hub POSTs {"text": ..., "seconds": ...} to that url for each utterance meant for this app
    hub.focus(False); hub.hold(True); hub.mic(False); hub.voice(); hub.close()

connect() keeps a heartbeat going (the hub drops a listener that stops sending one); close() leaves at once.
The hub stays up after this app stops: other apps share it, and it stops by itself when nothing uses it.
"""

import json
import os
import subprocess
import threading
import urllib.request

HOME = os.path.expanduser("~/.handless")
SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "handless")


def hub_url():
    try:
        port = json.load(open(os.path.join(HOME, "hub.json")))["port"]
    except (OSError, ValueError, KeyError):
        port = 8791
    return f"http://127.0.0.1:{port}"


def _call(path, body=None, timeout=2.0):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(hub_url() + path, data=data, method="GET" if data is None else "POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


class HubClient:
    def __init__(self, lid, name, url, log=print):
        self.id, self.name, self.url, self.log = lid, name, url, log
        self.stop = threading.Event()
        self.connected, self.held = False, False

    @staticmethod
    def alive():
        try:
            return _call("/api/hub", timeout=1.0).get("hub") == "handless"
        except Exception:
            return False

    def connect(self, start=True, focus=False, wait=90):
        """True once registered. Starts the hub when it is not running and start is set; waits up to `wait` s for it."""
        if not self.alive():
            if not start:
                return False
            os.makedirs(HOME, exist_ok=True)
            with open(os.path.join(HOME, "hub.log"), "a") as out:
                subprocess.Popen(["bash", SCRIPT, "--no-open"], stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            self.log("handless: starting the voice hub")
            if not any(self.alive() or self.stop.wait(1) for _ in range(wait)):
                self.log("handless: the voice hub did not start (see ~/.handless/hub.log)")
                return False
        self._register(focus)
        self.connected = True
        threading.Thread(target=self._beat, daemon=True).start()
        return True

    def _register(self, focus=False):
        return _call("/api/listeners", {"id": self.id, "name": self.name, "url": self.url, "focus": focus,
                                        "hold": self.held})  # a restarted hub gets the hold back with the next beat

    def _beat(self):
        while not self.stop.wait(5):
            try:
                self._register()
            except Exception:
                pass  # the hub restarts or stopped; the next beat registers again

    def focus(self, on=True):
        """on: this app gets what is said. off: it stops getting it (if it had it)."""
        _call("/api/listeners/focus", {"id": self.id, "on": bool(on)})

    def hold(self, on):
        self.held = bool(on)
        _call("/api/listeners/hold", {"id": self.id, "on": self.held})

    def mic(self, on):
        _call("/api/mic", {"on": bool(on)})

    def voice(self):
        """The hub's voice state: mic, speaking, active listener, listeners, last heard lines."""
        return _call("/api/voice")

    def close(self):
        self.stop.set()
        if self.connected:
            try:
                _call("/api/listeners/remove", {"id": self.id})
            except Exception:
                pass
