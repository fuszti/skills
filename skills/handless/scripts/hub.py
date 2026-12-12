"""handless: the local hub for hands-free development - one voice for every app, and hand control.

    bash handless [--hands] [--no-open] [--record] [--log-frames]

Voice: one native mic stream, one Whisper (voice.py). "Computer, <command>" runs a command (commands.py); anything
else goes to the active listener - an app such as grill-deck or the shorts feed that joined with hubclient.py and
gets each utterance as POST {"text", "seconds"}. A listener that plays audio sets a hold: while it is on, talk is
dropped (the Mac's own sound reaches the mic) and only rule-based commands run. The hold counts for words spoken
while it was on, whenever Whisper finishes them, so a listener can drop its hold the moment its sound stops.

Hands (hand.py): off until --hands, the page or "Computer, hands on". The camera is open only while hands are on.

Only one hub runs: a second start finds the first on its port (~/.handless/hub.json) and exits. It stops itself when
no page, listener or hands used it for `stop_idle_minutes`, which frees Whisper's memory.
Settings: ~/.config/handless/config.json (or $HANDLESS_CONFIG), keys as in DEFAULTS.
"""

import argparse
import collections
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import Quartz

import commands
import hand
import voice

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
HOME = os.path.expanduser("~/.handless")
CONFIG = os.environ.get("HANDLESS_CONFIG", os.path.expanduser("~/.config/handless/config.json"))
DEFAULTS = {
    "port": 8791,
    "mic": True,
    "wake_words": ["computer", "kompjuter", "kompjúter"],
    "whisper_model": "mlx-community/whisper-large-v3-turbo",
    "command_model": "haiku",
    "vad_threshold": 0.5,  # Silero speech probability
    "hangover_s": 0.7,  # silence that ends an utterance
    "min_speech_s": 0.35,
    "max_speech_s": 30,
    "command_window_s": 6,  # after a bare "Computer" or an unfinished command, the next utterance is (the rest of) it
    "sounds": True,  # a short system sound when a command ran or failed
    "stop_idle_minutes": 30,
    "hands_off_minutes": 10,  # the camera turns off after this long without a hand in view
    "listener_timeout_s": 20,  # a listener that stopped sending heartbeats is dropped
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.load(open(CONFIG)))
    except (OSError, ValueError):
        pass
    return cfg


def sound(name, on=True):
    path = f"/System/Library/Sounds/{name}.aiff"
    if on and os.path.exists(path):
        subprocess.Popen(["afplay", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Hub:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.listeners_ = {}  # id -> {id, name, url, seen, hold}
        self.active = None
        self.heard = collections.deque(maxlen=40)
        self.command_until = 0.0
        self.command_head = ""  # an unfinished command ("switch to the") waiting for the next utterance
        self.last_use = time.monotonic()
        os.makedirs(HOME, exist_ok=True)
        self.voice_log = open(os.path.join(HOME, "voice.jsonl"), "a", buffering=1)
        self.commands = commands.Commands(self)
        words = "|".join(re.escape(w) for w in cfg["wake_words"])
        self.wake = re.compile(rf"^\W*(?:(?:hey|ok|okay)\W+)?(?:{words})\b[\s,.!?:;-]*(?P<rest>.*)$", re.I | re.S)
        self.voice = voice.Voice(cfg, self.on_text, self.log, held=self.held)
        self.hands = hand.Hands(record=args.record, log_frames=args.log_frames)

    def log(self, msg):
        print(msg, flush=True)

    # ---- listeners

    def listeners(self):
        with self.lock:
            self._expire()
            return [dict(v) for v in self.listeners_.values()]

    def _expire(self):
        now = time.monotonic()
        for lid in [k for k, v in self.listeners_.items() if now - v["seen"] > self.cfg["listener_timeout_s"]]:
            del self.listeners_[lid]
            if self.active == lid:
                self.active = None

    def register(self, lid, name, url, focus, hold):
        with self.lock:
            new = lid not in self.listeners_
            self.listeners_[lid] = {"id": lid, "name": name or lid, "url": url, "seen": time.monotonic(),
                                    "hold": bool(hold)}
            if focus or (new and self.active is None):
                self.active = lid
            self.last_use = time.monotonic()

    def remove(self, lid):
        with self.lock:
            self.listeners_.pop(lid, None)
            if self.active == lid:
                self.active = None

    def focus(self, lid, on=True):
        with self.lock:
            if on:
                self.active = lid if lid in self.listeners_ else self.active
            elif self.active == lid:
                self.active = None

    def focus_by_name(self, name):
        with self.lock:
            for v in self.listeners_.values():
                if v["name"] == name:
                    self.active = v["id"]

    def hold(self, lid, on):
        with self.lock:
            if lid in self.listeners_:
                self.listeners_[lid]["hold"] = bool(on)

    def held(self):
        """An app is playing sound now (checked per audio chunk, so it counts when the words were spoken)."""
        with self.lock:
            return any(v["hold"] for v in self.listeners_.values())

    def set_hands(self, on):
        if on:
            if not hand.Mouse.access():
                Quartz.CGRequestPostEventAccess()
            self.hands.start()
        else:
            self.hands.stop()

    # ---- the router

    def on_text(self, text, seconds, held=None):
        """held: whether an app played sound while the words were spoken (None, for typed text: now)."""
        if held is None:
            held = self.held()
        m = self.wake.match(text)
        now = time.monotonic()
        if m or now < self.command_until:
            cmd = (m.group("rest") if m else f"{self.command_head} {text}").strip(" ,.!?")
            if not cmd or commands.unfinished(cmd):  # a pause mid-sentence splits it: wait for the rest
                self.command_head = cmd
                self.command_until = now + self.cfg["command_window_s"]
                sound("Pop", self.cfg["sounds"])
                return self._heard(text, seconds, "waiting for the rest of the command" if cmd else "waiting for the command")
            self.command_until, self.command_head = 0.0, ""
            threading.Thread(target=self._command, args=(text, cmd, seconds, held), daemon=True).start()
            return
        if held:
            return self._heard(text, seconds, "dropped: an app was playing sound")
        with self.lock:
            self._expire()
            target = self.listeners_.get(self.active)
        if not target:
            return self._heard(text, seconds, "no app is listening")
        threading.Thread(target=self._deliver, args=(target, text, seconds), daemon=True).start()

    def _command(self, text, cmd, seconds, held):
        self._heard(text, seconds, "command: …")
        ok, what = self.commands.run(cmd, allow_model=not held)
        sound("Tink" if ok else "Basso", self.cfg["sounds"])
        self._heard(text, seconds, ("command: " if ok else "command failed: ") + what, replace=True)

    def _deliver(self, target, text, seconds):
        try:
            req = urllib.request.Request(target["url"], data=json.dumps({"text": text, "seconds": seconds}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
            self._heard(text, seconds, f"→ {target['name']}")
        except Exception as exc:
            self._heard(text, seconds, f"→ {target['name']} failed: {exc}"[:160])

    def _heard(self, text, seconds, to, replace=False):
        row = {"t": time.time(), "text": text, "seconds": round(seconds, 1), "to": to}
        with self.lock:
            if replace and self.heard and self.heard[-1]["text"] == text:
                self.heard[-1] = row
            else:
                self.heard.append(row)
        self.voice_log.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ---- state

    def voice_state(self):
        v = self.voice
        with self.lock:
            self._expire()
            return {
                "mic": v.on,
                "ready": v.ready,
                "error": v.error,
                "speaking": v.speaking,
                "transcribing": v.busy,
                "level": round(v.level, 4),
                "wake_word": self.cfg["wake_words"][0],
                "waiting_for_command": time.monotonic() < self.command_until,
                "active": self.active,
                "listeners": [{k: v_[k] for k in ("id", "name", "hold")} for v_ in self.listeners_.values()],
                "heard": list(self.heard)[-12:],
            }

    def state(self):
        return {"voice": self.voice_state(), "hands": self.hands.state()}

    def idle(self):
        with self.lock:
            self._expire()
            busy = bool(self.listeners_) or self.hands.on
        return not busy and time.monotonic() - self.last_use > self.cfg["stop_idle_minutes"] * 60


def make_handler(hub):
    hands = hub.hands

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=HTTPStatus.OK):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                body = open(os.path.join(APP, "index.html"), "rb").read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/stream.mjpg":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seq = 0
                try:
                    while True:
                        jpg, seq = hands.frames.wait(seq)
                        if jpg is None:
                            continue
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg))
                        self.wfile.write(jpg + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
            elif path == "/api/hub":
                self._json({"hub": "handless"})
            elif path == "/api/state":  # an open page polls it: that counts as use, unlike what the mic hears
                hub.last_use = time.monotonic()
                self._json(hub.state())
            elif path == "/api/voice":
                self._json(hub.voice_state())
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, HTTPStatus.BAD_REQUEST)
            p = self.path.split("?")[0]
            if p == "/api/listeners":
                if not body.get("id") or not body.get("url"):
                    return self._json({"error": "id and url are required"}, HTTPStatus.BAD_REQUEST)
                hub.register(body["id"], body.get("name"), body["url"], bool(body.get("focus")), body.get("hold"))
                return self._json({})
            if p == "/api/listeners/remove":
                hub.remove(body.get("id"))
            elif p == "/api/listeners/focus":
                hub.focus(body.get("id"), body.get("on", True))
            elif p == "/api/listeners/hold":
                hub.hold(body.get("id"), body.get("on"))
            elif p == "/api/mic":
                hub.voice.set_on(body.get("on"))
            elif p == "/api/say":  # typed text, routed like speech
                hub.on_text(str(body.get("text", ""))[:2000], 0.0)
            elif p == "/api/hands":
                hub.set_hands(bool(body.get("on")))
            elif p == "/api/control":
                hands.ctl.set_control(body.get("on") and hands.on)
            elif p == "/api/settings":
                with hands.ctl.lock:
                    for k, v in body.items():
                        if k not in hand.SETTINGS:
                            continue
                        if k in hand.CHOICES:
                            if v in hand.CHOICES[k]:
                                hand.SETTINGS[k] = v
                        elif isinstance(hand.SETTINGS[k], bool):
                            hand.SETTINGS[k] = bool(v)
                        else:
                            hand.SETTINGS[k] = float(v)
                    hands.ctl.reanchor = True
                    hands.ctl.event("settings", **body)
            elif p == "/api/camera":
                hands.set_camera(int(body.get("index", 0)))
                hands.ctl.event("camera", index=hands.camera)
            elif p == "/api/record":
                hands.recording = bool(body.get("on"))
            elif p == "/api/access":
                Quartz.CGRequestPostEventAccess()
            elif p == "/api/teach":
                if hands.on:
                    hands.start_teach()
            else:
                return self.send_error(HTTPStatus.NOT_FOUND)
            self._json(hub.state())

    return Handler


def running(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/hub", timeout=1) as r:
            return json.load(r).get("hub") == "handless"
    except Exception:
        return False


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description="handless: one voice for every app, and hand control")
    ap.add_argument("--hands", action="store_true", help="start with hand control on (camera on)")
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--record", action="store_true", help="record the hand overlay video")
    ap.add_argument("--log-frames", action="store_true", help="log landmarks and gestures per frame")
    args = ap.parse_args()

    try:
        known = json.load(open(os.path.join(HOME, "hub.json")))["port"]
    except (OSError, ValueError, KeyError):
        known = cfg["port"]
    for port in dict.fromkeys((known, cfg["port"])):
        if running(port):
            url = f"http://localhost:{port}/"
            print(f"handless: already running at {url}", flush=True)
            if args.hands:
                urllib.request.urlopen(urllib.request.Request(f"{url}api/hands", data=b'{"on": true}', method="POST",
                                                              headers={"Content-Type": "application/json"}))
            if not args.no_open:
                webbrowser.open(url)
            return

    hub = Hub(cfg, args)
    port = cfg["port"]
    try:  # one port only: two apps starting the hub at once must not end up with two hubs (two Whispers)
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(hub))
    except OSError:
        if any(running(port) or time.sleep(1) for _ in range(20)):
            print(f"handless: already running at http://localhost:{port}/", flush=True)
            return
        raise SystemExit(f"handless: port {port} is taken; set another \"port\" in {CONFIG}")
    server.daemon_threads = True
    json.dump({"port": port, "pid": os.getpid()}, open(os.path.join(HOME, "hub.json"), "w"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://localhost:{port}/"
    print(f"handless: {url}", flush=True)
    hub.voice.start()
    print(f"voice: mic {'on' if hub.voice.on else 'off'}{', ' + hub.voice.error if hub.voice.error else ''}; "
          f"say \"{cfg['wake_words'][0].capitalize()}, ...\" for a command", flush=True)
    if args.hands:
        hub.set_hands(True)
        print(f"hands: on, camera {hub.hands.camera}; accessibility "
              f"{'granted' if hand.Mouse.access() else 'missing: asking macOS'}", flush=True)
    if not args.no_open:
        webbrowser.open(url)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    try:
        while not stop.wait(15):
            if hub.hands.on and time.monotonic() - hub.hands.hand_t > cfg["hands_off_minutes"] * 60:
                print("handless: no hand in view, camera off", flush=True)
                hub.set_hands(False)
            if hub.idle():
                print("handless: idle, stopping", flush=True)
                break
    except KeyboardInterrupt:
        pass
    finally:
        hub.hands.stop()
        hub.voice.shutdown()
        server.shutdown()
        try:
            if json.load(open(os.path.join(HOME, "hub.json"))).get("pid") == os.getpid():
                os.remove(os.path.join(HOME, "hub.json"))
        except (OSError, ValueError):
            pass
        print("handless: stopped", flush=True)


if __name__ == "__main__":
    main()
