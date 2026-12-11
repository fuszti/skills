"""The hub's ears: one native mic stream, Silero speech detection, one Whisper model.

    v = Voice(cfg, on_text=lambda text, seconds, held: ..., log=print, held=lambda: False)
    v.start(); v.set_on(False)  # closes the mic stream, so macOS's mic indicator goes off

`held` is asked on every chunk of an utterance: if it was true at any moment while the words were spoken, the
utterance arrives with held=True (an app was playing sound then), however late Whisper finishes.

Speech is cut into utterances (speech starts after 2 chunks of 32 ms above the threshold, keeps 0.3 s before it and ends
after `hangover_s` of silence), then transcribed one at a time on a worker thread, so capture never waits for Whisper.
Whisper is grill-deck's stt.py (mlx-whisper on Apple Silicon, faster-whisper elsewhere), loaded once at start.
"""

import collections
import os
import queue
import sys
import threading
import time

import numpy as np
import sounddevice as sd
from pysilero_vad import SileroVoiceActivityDetector

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "grill-deck", "scripts"))
import stt  # noqa: E402

RATE, CHUNK = 16000, 512  # Silero takes 512 samples at 16 kHz


class Voice:
    def __init__(self, cfg, on_text, log, held=lambda: False):
        self.cfg, self.on_text, self.log, self.held = cfg, on_text, log, held
        self.on = cfg["mic"]
        self.speaking, self.level, self.ready, self.error = False, 0.0, False, ""
        self.busy = False  # Whisper is transcribing
        self.chunks = queue.Queue()
        self.jobs = queue.Queue()
        self.stream = None
        self.lock = threading.Lock()
        self.stop = threading.Event()

    # ---- control

    def start(self):
        threading.Thread(target=self._transcriber, daemon=True).start()
        threading.Thread(target=self._segmenter, daemon=True).start()
        self.set_on(self.on)

    def set_on(self, on):
        with self.lock:
            self.on = bool(on)
            if self.on and self.stream is None:
                try:
                    self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=CHUNK,
                                                 callback=self._callback)
                    self.stream.start()
                    self.error = ""
                except Exception as exc:  # no mic, or macOS refused it
                    self.stream, self.on, self.error = None, False, str(exc)[:200]
            elif not self.on and self.stream is not None:
                self.stream.stop()
                self.stream.close()
                self.stream = None
                self.speaking = False

    def shutdown(self):
        self.stop.set()
        self.set_on(False)
        self.jobs.put(None)

    # ---- capture -> utterances

    def _callback(self, data, frames, t, status):
        self.chunks.put(data[:, 0].copy())

    def _segmenter(self):
        vad = SileroVoiceActivityDetector()
        c = self.cfg
        pre = collections.deque(maxlen=max(1, int(0.3 * RATE / CHUNK)))
        cur, run, quiet, held = None, 0, 0, False
        hang = int(c["hangover_s"] * RATE / CHUNK)
        while not self.stop.is_set():
            try:
                x = self.chunks.get(timeout=0.5)
            except queue.Empty:
                continue
            if len(x) != CHUNK:
                continue
            self.level = 0.8 * self.level + 0.2 * float(np.sqrt((x ** 2).mean()))
            p = vad.process_samples(x.tolist())
            speech = p >= c["vad_threshold"]
            if cur is None:
                run = run + 1 if speech else 0
                pre.append(x)
                if run >= 2:
                    cur, quiet, self.speaking, held = list(pre), 0, True, self.held()
                continue
            cur.append(x)
            held = held or self.held()
            quiet = 0 if speech else quiet + 1
            seconds = len(cur) * CHUNK / RATE
            if quiet >= hang or seconds >= c["max_speech_s"]:
                audio = np.concatenate(cur[: len(cur) - quiet + min(quiet, 4)])
                cur, run, self.speaking = None, 0, False
                pre.clear()
                vad.reset()
                if len(audio) / RATE >= c["min_speech_s"]:
                    self.jobs.put((audio, held))

    # ---- utterances -> text

    def _transcriber(self):
        model = self.cfg["whisper_model"]
        try:
            stt.transcribe(np.zeros(RATE, np.float32), model)  # load once, before the first word
            self.ready = True
            self.log(f"whisper ready: {stt.describe()}")
        except Exception as exc:
            self.error = f"whisper: {exc}"[:200]
            self.log(self.error)
            return
        while not self.stop.is_set():
            job = self.jobs.get()
            if job is None:
                return
            audio, held = job
            self.busy = True
            try:
                out = stt.transcribe(audio.astype(np.float32), model, condition_on_previous_text=False)
                segs = [s for s in out.get("segments", [])
                        if not (s.get("no_speech_prob", 0) > 0.6 and s.get("avg_logprob", 0) < -1)]
                text = " ".join(s["text"].strip() for s in segs).strip()
                if text:
                    self.on_text(text, len(audio) / RATE, held)
            except Exception as exc:
                self.log(f"transcription failed: {exc}")
            finally:
                self.busy = False
