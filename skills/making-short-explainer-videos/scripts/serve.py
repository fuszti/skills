"""Serve a series' feed on localhost and turn spoken follow-up requests into messages for a Claude Code session.

    bash scripts/explainer-feed <project_dir> [--session <agent-deck id>] [--port 8765] [--voice hub|page] [--no-open]

The page records while the viewer has paused the video by hand, and posts the audio (or typed text) to /ask when they
press play. This server saves it under <project_dir>/requests/ and writes the text with a local Whisper model (stt.py:
mlx-whisper on Apple Silicon, faster-whisper elsewhere; no audio leaves the machine). The session renders follow-up
parts and runs `build.py --site`; the page reads parts.json again every few seconds.

With --voice hub (the default on macOS, or $FEED_VOICE) the handless hub (../../handless) owns the mic and Whisper
instead: this server joins it in the background, and uses the page's mic when it cannot. While the viewer has paused by
hand, the hub sends what it hears to /api/heard, and play sends it to /ask as typed text. While a part plays with
sound, the feed holds the hub, which then drops all talk: the narration reaches the mic.

The request reaches the Claude Code session that started this server through inbox.py: that session runs
`inbox.py <project_dir> --wait` in the background, which exits with the request and so wakes the session.
With --session (default $AGENTDECK_INSTANCE_ID) the server sends it with `agent-deck session send --defer-if-busy`
instead. With neither, requests stay in requests/ with status "queued".
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import imageio_ffmpeg
import numpy as np
import soundfile as sf
import stt

WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MIN_SECONDS = 1.0
_LOCK = threading.Lock()  # one transcription at a time: the model is loaded once and is not thread-safe
DELIVERED_GRACE = 1800  # inbox.py exits on a delivery; the session counts as attached while it answers
HANDLESS = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "handless", "scripts")


def listening(reqs):
    """True while the session's inbox.py waits (its pid lives), or shortly after it delivered a request."""
    try:
        info = json.load(open(os.path.join(reqs, "listener.json")))
    except (OSError, ValueError):
        return False
    if info.get("state") == "waiting":
        try:
            os.kill(int(info["pid"]), 0)
            return True
        except (OSError, TypeError, ValueError):
            return False
    return info.get("state") == "delivered" and time.time() - info.get("at", 0) < DELIVERED_GRACE


def transcribe(path):
    """Decode any browser audio (webm/opus, mp4, wav) to 16 kHz mono with ffmpeg, then run Whisper on the array."""
    raw = subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-loglevel",
            "error",
            "-i",
            path,
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    audio = np.frombuffer(raw, np.float32)
    if len(audio) < MIN_SECONDS * 16000:
        return ""
    with _LOCK:
        out = stt.transcribe(audio, WHISPER_MODEL, language="en")
    return out.get("text", "").strip()


def notify(session, project, req, path):
    """Runs in a thread: `--defer-if-busy` blocks until the session is idle, which can take minutes."""
    msg = (
        f"[shorts follow-up {req['id']}] project={project} part={req['part']} ({req['part_title']}) "
        f"at={req['at']:.0f}s. Viewer asked: {req['text']}\n"
        "Follow making-short-explainer-videos > Follow-up requests."
    )
    r = subprocess.run(
        ["agent-deck", "session", "send", "--defer-if-busy", session, msg], capture_output=True, text=True
    )
    req["status"] = "sent" if r.returncode == 0 else f"send_failed: {r.stderr.strip()[:200]}"
    json.dump(req, open(path, "w"), indent=1)


class HubVoice:
    """Hub mode: hold the handless hub while a part plays with sound, and collect what it hears while the viewer has
    paused the video by hand."""

    def __init__(self):
        self.hub, self.starting = None, True
        self.lock = threading.Lock()
        self.on = self.closing = self.sound = False
        self.gen, self.texts = 0, []
        self.seen = time.monotonic()  # the page reads local.json every 5 s

    def call(self, name, *args):
        """A hub call that never stops the feed: None when there is no hub or it does not answer."""
        try:
            return getattr(self.hub, name)(*args)
        except Exception:
            return None

    def join(self, project, port):
        """Runs in a thread: a hub that is not running takes a while to start."""
        try:
            sys.path.insert(0, HANDLESS)
            from hubclient import HubClient

            title = json.load(open(os.path.join(project, "site", "parts.json"))).get("page", {}).get("title")
            name = os.path.basename(project)
            hub = HubClient(f"shorts:{name}", f"shorts: {title or name}", f"http://127.0.0.1:{port}/api/heard")
            if not hub.connect(start=True, focus=False):
                hub.close()
                hub = None
        except Exception:
            hub = None
        with self.lock:
            self.hub, self.starting = hub, False
            self.call("focus", False)  # the hub makes a new listener active when no app is
            self.call("hold", self.sound)
        print("voice: joined the handless hub" if hub else "voice: page (no handless hub, or it did not start)",
              flush=True)
        if not hub:
            return transcribe_warmup()
        while not hub.stop.wait(5):  # a page that died without pagehide must not keep every app deaf
            if self.sound and time.monotonic() - self.seen > 15:
                self.set_sound(False)

    def set_sound(self, on):
        with self.lock:
            self.sound = bool(on)
            self.call("hold", self.sound)

    def start(self):
        with self.lock:
            self.gen, self.on, self.closing, self.texts = self.gen + 1, True, False, []
            self.call("focus", True)

    def heard(self, text):
        with self.lock:
            kept = self.on and bool(text)
            if kept:
                self.texts.append(text)
            return kept

    def stop(self, settle):
        """The collected text ("" when not listening). settle: the video waits while the viewer's last words come in
        (the hub sends them after 0.7 s of silence and Whisper), so they still find the feed focused and no hold."""
        with self.lock:
            if not self.on or self.closing:
                return ""
            self.closing, gen, texts = True, self.gen, self.texts
        end, idle = time.monotonic() + 2.5, 0
        while settle and idle < 2 and time.monotonic() < end:
            v = self.call("voice")
            idle = 2 if v is None else 0 if v.get("speaking") or v.get("transcribing") else idle + 1
            time.sleep(0.25)
        with self.lock:
            if self.gen == gen:  # no new pause started meanwhile
                self.on = self.closing = False
                self.texts = []
                self.call("focus", False)
        return " ".join(texts)

    def state(self):
        with self.lock:
            out = {"on": self.on, "texts": list(self.texts)}
        v = self.call("voice") if out["on"] else None
        if out["on"]:
            out["hub"] = v is not None
        if v:
            out.update(mic=v.get("mic"), ready=v.get("ready"), mine=v.get("active") == self.hub.id,
                       wake=v.get("wake_word"))
        return out


def make_handler(project, session, voice=None):
    site = os.path.join(project, "site")
    reqs = os.path.join(project, "requests")
    os.makedirs(reqs, exist_ok=True)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=site, **kw)

        def end_headers(self):
            if self.path.split("?")[0].endswith((".json", ".html", "/")):
                self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, fmt, *args):
            if "/ask" in self.path:
                sys.stderr.write("ask: " + fmt % args + "\n")

        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/local.json":
                if voice:
                    voice.seen = time.monotonic()
                hub = voice and (voice.hub or voice.starting)  # page: it could not join
                return self.reply(
                    HTTPStatus.OK,
                    {"local": True, "session": bool(session) or listening(reqs), "voice": "hub" if hub else "page",
                     "starting": bool(hub and voice.starting)},
                )
            if voice and self.path == "/api/listen":
                return self.reply(HTTPStatus.OK, voice.state())
            if self.path == "/requests.json":
                items = []
                for f in sorted(os.listdir(reqs)):
                    if f.endswith(".json") and f != "listener.json":
                        items.append(json.load(open(os.path.join(reqs, f))))
                return self.reply(HTTPStatus.OK, {"requests": items})
            return super().do_GET()

        def do_POST(self):
            if voice and self.path in ("/api/heard", "/api/sound", "/api/listen"):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.path == "/api/heard":  # from the hub: one utterance
                    return self.reply(HTTPStatus.OK, {"kept": voice.heard(str(body.get("text", "")).strip())})
                if self.path == "/api/sound":
                    voice.set_sound(body.get("on"))
                elif body.get("on"):  # the viewer paused by hand
                    voice.start()
                else:
                    return self.reply(HTTPStatus.OK, {"text": voice.stop(settle=not body.get("now"))})
                return self.reply(HTTPStatus.OK, {})
            if self.path.split("?")[0] != "/ask":
                return self.reply(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= MAX_AUDIO_BYTES:
                return self.reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "size"})
            body = self.rfile.read(size)
            q = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
            from urllib.parse import unquote

            meta = {k: unquote(v) for k, v in q.items()}
            rid = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
            req = {
                "id": rid,
                "part": int(meta.get("part", "0") or 0),
                "part_title": meta.get("title", ""),
                "at": float(meta.get("at", "0") or 0),
                "status": "transcribing",
            }
            if self.headers.get("Content-Type", "").startswith("text/plain"):
                req["text"] = body.decode("utf-8", "replace").strip()[:2000]
            else:
                ext = ".webm" if "webm" in self.headers.get("Content-Type", "") else ".audio"
                audio = os.path.join(reqs, rid + ext)
                open(audio, "wb").write(body)
                req["audio"] = os.path.basename(audio)
                try:
                    req["text"] = transcribe(audio)
                except Exception as exc:
                    req["status"] = "stt_failed"
                    json.dump(req, open(os.path.join(reqs, rid + ".json"), "w"), indent=1)
                    return self.reply(
                        HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "stt_failed", "detail": str(exc)[:200]}
                    )
            if not req["text"]:
                req["status"] = "empty"
                json.dump(req, open(os.path.join(reqs, rid + ".json"), "w"), indent=1)
                return self.reply(HTTPStatus.OK, {"id": rid, "status": "empty", "text": ""})
            path = os.path.join(reqs, rid + ".json")
            req["status"] = "sending" if session else "queued"
            json.dump(req, open(path, "w"), indent=1)
            if session:
                threading.Thread(target=notify, args=(session, project, dict(req), path), daemon=True).start()
            shown = "sent" if session or listening(reqs) else "queued"  # inbox.py picks up a queued one within 1 s
            return self.reply(HTTPStatus.OK, {"id": rid, "status": shown, "text": req["text"]})

    return Handler


def main():
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    project = os.path.abspath(args[0])
    opt = {a: args[i + 1] for i, a in enumerate(args) if a in ("--session", "--port", "--voice") and i + 1 < len(args)}
    session = opt.get("--session", os.environ.get("AGENTDECK_INSTANCE_ID", ""))
    port = int(opt.get("--port", 8765))
    if not os.path.exists(os.path.join(project, "site", "parts.json")):
        raise SystemExit("run build.py <project> --site first")
    mode = opt.get("--voice", os.environ.get("FEED_VOICE", "hub" if sys.platform == "darwin" else "page"))
    voice = HubVoice() if mode == "hub" else None
    handler = make_handler(project, session, voice)
    for candidate in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"no free port in {port}-{port + 19}")
    url = f"http://localhost:{candidate}/"
    how = f"agent-deck {session}" if session else f"inbox.py {project} --wait (start it in the background)"
    print(f"feed: {url}  delivery: {how}  voice: {'hub' if voice else 'page'}", flush=True)
    if voice:
        threading.Thread(target=voice.join, args=(project, candidate), daemon=True).start()
    else:
        threading.Thread(target=lambda: transcribe_warmup(), daemon=True).start()
    if "--no-open" not in args:
        webbrowser.open(url)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))  # so that finally leaves the hub at once
    try:
        srv.serve_forever()
    finally:
        if voice and voice.hub:
            voice.hub.close()


def transcribe_warmup():
    """Load the model before the first request, so the first answer does not wait for the download."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            sf.write(f.name, np.zeros(16000 * 2, np.float32), 16000)
            transcribe(f.name)
        print(f"whisper ready: {stt.describe()}", flush=True)
    except Exception as exc:
        print(f"whisper warmup failed: {exc}", flush=True)


if __name__ == "__main__":
    main()
