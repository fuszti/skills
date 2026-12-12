"""handless hands: control the Mac with one hand in front of the webcam (hub.py runs it; this is the hand part).

Camera -> MediaPipe hand landmarks -> gestures -> Quartz mouse events, on a thread, so it keeps working while another
app has focus. The camera is open only while hands are on.

Nothing reaches the Mac until Control is switched on on the page AND an open hand is held still for a second (armed).
Dropping the hand out of view, or touching the trackpad, disarms it.

Gestures while armed (one name each, on the overlay and the page):
    OPEN HAND        moves the cursor, nothing else (held still for 1 s while not armed: arms)
    PINCH            thumb + index: left click (twice: double click); pinch and move: drag
    3-FINGER PINCH   thumb + index + middle: grab the page and move it, like a touchscreen
    POINT            index out, the others curled: right click
    FIST             rest: nothing happens, the cursor stays

The Teach button records 3 s of each of the 5 gestures (~/.handless/gestures.json); after that the gestures are recognised by
nearest neighbours over those examples instead of by thresholds.

Each time hands go on, ~/.handless/runs/<time>/run.jsonl gets the events (with --log-frames also the landmarks,
features and state per frame), and overlay.mp4 while recording.
"""

import collections
import json
import math
import os
import threading
import time
import traceback
import urllib.request

import AVFoundation
import cv2
import mediapipe as mp
import numpy as np
import Quartz
from mediapipe.tasks.python import BaseOptions, vision

MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/latest/"
    "hand_landmarker.task"
)
MODEL = os.path.expanduser("~/.cache/handless/hand_landmarker.task")
RUNS = os.path.expanduser("~/.handless/runs")

BONES = (
    (0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8), (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16), (13, 17), (17, 18), (18, 19), (19, 20), (0, 17),
)
PALM = [0, 5, 9, 13, 17]

# Live-tunable from the page (POST /api/settings). Distances on the hand are in hand sizes (wrist to middle knuckle).
SETTINGS = {
    "hand": "right",  # right | left | any
    "mapping": "relative",  # relative: a trackpad (fist = lift); absolute: a box of the camera image is the screen
    "box_cx": 0.62,  # absolute: centre of the box (fraction of the image)
    "box_cy": 0.45,
    "box_w": 0.5,  # absolute: box width (fraction of the image width); height follows the screen's shape
    "rel_slow": 36.0,  # relative: cursor points per hand size of movement while the hand moves slowly (precise)
    "rel_fast": 300.0,  # relative: ... while it moves fast (a quick sweep crosses the screen)
    "rel_slow_v": 0.3,  # relative: at or below this hand speed (hand sizes per second) the slow gain applies
    "rel_fast_v": 2.5,  # relative: at or above this one the fast gain
    "rel_floor": 0.05,  # relative: a hand slower than this is jitter, the cursor stays
    "min_cutoff": 0.8,  # One Euro filter (Hz): lower = steadier but laggier when slow
    "beta": 0.004,  # One Euro filter: higher = less lag when fast
    "sticky_px": 6.0,  # the cursor ignores target moves smaller than this
    "pinch_on": 0.30,  # before teaching: thumb tip to index tip below this = a pinch
    "pinch3_on": 0.22,  # before teaching: ... and thumb tip to middle tip below this = a 3-finger pinch
    "reach_min": 1.0,  # before teaching: a pinch needs the index tip this far from the wrist (else it is a fist)
    "reject_x": 4.0,  # after teaching: a shape this many times farther than usual from every example = "other"
    "drag_move": 0.5,  # a pinch becomes a drag once the hand moves this far (a pinch itself shifts it 0.1-0.35)
    "scroll_dead": 0.02,  # the page ignores hand moves smaller than this (fraction of the image height)
    "scroll_gain": 1.0,  # 1 = the page moves as far as the cursor would for the same hand move
    "scroll_invert": False,
    "arm_hold_s": 1.0,
    "arm_drift": 0.8,  # the palm may wander this much (hand sizes) while arming
    "lost_disarm_s": 1.2,
    "after_scroll_s": 1.0,  # a hand relaxing after a scroll looks like a point: no right click this soon after
    "kill_px": 40.0,  # the cursor this far from where handless put it = the trackpad was used: disarm
}
CHOICES = {"hand": ("right", "left", "any"), "mapping": ("absolute", "relative")}


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


class OneEuro:
    def __init__(self, beta=0.0):
        self.beta = beta  # 0: SETTINGS["beta"], tuned for screen points; the palm filter in image px needs its own
        self.x = None
        self.dx = 0.0
        self.t = None

    def reset(self, x=None, t=None):
        self.x, self.dx, self.t = x, 0.0, t

    def __call__(self, x, t):
        if self.x is None or self.t is None:
            self.reset(x, t)
            return x
        dt = max(t - self.t, 1e-3)
        self.t = t

        def alpha(cutoff):
            tau = 1.0 / (2 * math.pi * cutoff)
            return 1.0 / (1.0 + tau / dt)

        self.dx += alpha(1.0) * ((x - self.x) / dt - self.dx)
        cutoff = SETTINGS["min_cutoff"] + (self.beta or SETTINGS["beta"]) * abs(self.dx)
        self.x += alpha(cutoff) * (x - self.x)
        return self.x


# ---------------------------------------------------------------- the Mac side


class Mouse:
    """The hand drives one display at a time (the bounds below): the one under the cursor when the hand arms, or the one
    "Computer, other screen" picks. One box over all of them would make each screen small in the camera image."""

    def __init__(self):
        self.use(*self.pos())

    @staticmethod
    def displays():
        """(x, y, w, h) of every active display, the main one first."""
        _, ids, n = Quartz.CGGetActiveDisplayList(16, None, None)
        main = Quartz.CGMainDisplayID()
        rects = []
        for d in sorted(ids[:n], key=lambda d: d != main):
            b = Quartz.CGDisplayBounds(d)
            rects.append((b.origin.x, b.origin.y, b.size.width, b.size.height))
        return rects

    def use(self, x, y):
        """Drive the display that holds (x, y), else the nearest one. Returns its index in displays()."""
        rects = self.displays()

        def gap(r):
            return math.hypot(max(r[0] - x, 0, x - (r[0] + r[2])), max(r[1] - y, 0, y - (r[1] + r[3])))

        i = min(range(len(rects)), key=lambda i: gap(rects[i]))
        self.ox, self.oy, self.w, self.h = rects[i]
        return i

    @staticmethod
    def access():
        return bool(Quartz.CGPreflightPostEventAccess())

    def pos(self):
        p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return (p.x, p.y)

    def clamp(self, x, y):
        return (min(max(x, self.ox), self.ox + self.w - 1), min(max(y, self.oy), self.oy + self.h - 1))

    def _post(self, kind, x, y, button=Quartz.kCGMouseButtonLeft, clicks=0):
        e = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), button)
        if clicks:
            Quartz.CGEventSetIntegerValueField(e, Quartz.kCGMouseEventClickState, clicks)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)

    def move(self, x, y, dragging=False):
        self._post(Quartz.kCGEventLeftMouseDragged if dragging else Quartz.kCGEventMouseMoved, x, y)

    def down(self, x, y, clicks=1):
        self._post(Quartz.kCGEventLeftMouseDown, x, y, clicks=clicks)

    def up(self, x, y, clicks=1):
        self._post(Quartz.kCGEventLeftMouseUp, x, y, clicks=clicks)

    def right_click(self, x, y):
        self._post(Quartz.kCGEventRightMouseDown, x, y, Quartz.kCGMouseButtonRight, 1)
        self._post(Quartz.kCGEventRightMouseUp, x, y, Quartz.kCGMouseButtonRight, 1)

    def scroll(self, dy, dx=0):
        e = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitPixel, 2, int(dy), int(dx))
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)


# ---------------------------------------------------------------- the hand side

# One name per gesture, used on the overlay, the page and in the log.
GESTURES = ("open", "pinch", "pinch3", "point", "fist")
NAME = {"open": "OPEN HAND", "pinch": "PINCH", "pinch3": "3-FINGER PINCH", "point": "POINT", "fist": "FIST",
        "other": "OTHER", "none": "NO HAND"}
DEBOUNCE = {"open": 2, "pinch": 2, "pinch3": 2, "point": 8, "fist": 3, "other": 3}  # frames a gesture must hold to count; point: a held, deliberate one
TEACH_FILE = os.path.expanduser("~/.handless/gestures.json")
# The hand's shape, independent of its size and position: these 3-D distances divided by wrist -> middle knuckle.
PAIRS = ((4, 8), (4, 12), (4, 16), (4, 20), (8, 5), (12, 9), (16, 13), (20, 17), (8, 0), (12, 0), (16, 0), (20, 0),
         (4, 5), (4, 9), (8, 12))


def features(pts, W, H):
    """pts: 21 normalized landmarks of the mirrored image -> where the palm is and the rule-based measures."""
    P = pts * np.array([W, H])

    def d(a, b):
        return float(np.linalg.norm(P[a] - P[b]))

    s = max(d(0, 9), 1e-6)
    ext = [d(0, tip) > d(0, pip) * 1.1 for tip, pip in ((8, 6), (12, 10), (16, 14), (20, 18))]
    palm = P[PALM].mean(axis=0)
    return {
        "size": s,
        "pinch_i": d(4, 8) / s,
        "pinch_m": d(4, 12) / s,
        "reach": d(0, 8) / s,
        "ext": ext,
        "palm": (float(palm[0] / W), float(palm[1] / H)),
        "palm_px": (float(palm[0]), float(palm[1])),
        "wh": (W, H),
    }


def shape_vector(xyz, W, H):
    P = xyz * np.array([W, H, W])  # MediaPipe's z is in the same units as x
    s = max(float(np.linalg.norm(P[0] - P[9])), 1e-6)
    return np.array([np.linalg.norm(P[a] - P[b]) / s for a, b in PAIRS])


def rule_gesture(f):
    """Until the user teaches the gestures: thresholds, which mix up a fist and a pinch for some hands."""
    S = SETTINGS
    if f["pinch_i"] < S["pinch_on"] and f["reach"] >= S["reach_min"]:
        return "pinch3" if f["pinch_m"] < S["pinch3_on"] else "pinch"
    i, m, r, p = f["ext"]
    if i and not (m or r or p):
        return "point"
    if not any(f["ext"]):
        return "fist"
    return "open"


class Classifier:
    """Nearest neighbours over the user's own examples (the teach step). A shape far from every example is "other"."""

    def __init__(self, path=TEACH_FILE):
        self.path, self.X, self.y, self.spread = path, None, None, None
        if os.path.exists(path):
            d = json.load(open(path))
            if set(d["y"]) == set(GESTURES):  # examples of an older gesture set are ignored: teach again
                self.fit(np.array(d["X"]), d["y"])

    @property
    def taught(self):
        return self.X is not None

    def fit(self, X, y):
        self.X, self.y = np.asarray(X, float), np.asarray(y)
        D = np.linalg.norm(self.X[:, None] - self.X[None], axis=2)
        np.fill_diagonal(D, np.inf)
        self.spread = max(float(np.percentile(D.min(axis=1), 95)), 0.1)  # a very still teach must not reject all

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as fh:
            json.dump({"X": np.round(self.X, 4).tolist(), "y": self.y.tolist(), "t": time.time()}, fh)

    def predict(self, vec):
        d = np.linalg.norm(self.X - vec, axis=1)
        k = min(7, len(d))
        idx = np.argpartition(d, k - 1)[:k]
        near = float(d[idx].min())
        if near > self.spread * SETTINGS["reject_x"]:
            return "other", near
        labels, counts = np.unique(self.y[idx], return_counts=True)
        return str(labels[counts.argmax()]), near


class Teach:
    """25 s: each gesture gets 2 s to get ready and 3 s of examples."""

    STEPS = (("open", "OPEN HAND"), ("pinch", "PINCH: thumb + index"),
             ("pinch3", "3-FINGER PINCH: thumb + index + middle"), ("point", "POINT: index out, others curled"),
             ("fist", "FIST"))
    READY, HOLD = 2.0, 3.0

    def __init__(self, t):
        self.t0, self.X, self.y = t, [], []
        self.prompt, self.progress = "", 0.0

    def tick(self, t, vec):
        """Returns False when done."""
        i, rem = divmod(t - self.t0, self.READY + self.HOLD)
        i = int(i)
        if i >= len(self.STEPS):
            return False
        g, text = self.STEPS[i]
        if rem < self.READY:
            self.prompt = f"{i + 1}/{len(self.STEPS)} get ready: {text}"
        else:
            self.prompt = f"{i + 1}/{len(self.STEPS)} hold {text}, move it a little"
            if vec is not None:
                self.X.append(vec)
                self.y.append(g)
        self.progress = (i + rem / (self.READY + self.HOLD)) / len(self.STEPS)
        return True

    def counts(self):
        return {g: self.y.count(g) for g in GESTURES}


class Controller:
    """Turns one hand per frame into cursor moves, clicks, drags, scrolls and right clicks."""

    def __init__(self, mouse, log, clf=None):
        self.mouse, self.log = mouse, log
        self.clf = clf or Classifier(path="/dev/null/none")
        self.lock = threading.RLock()
        self.control = False  # the page's switch: may handless post events at all
        self.armed = False
        self.gesture, self.raw, self.g_dist = "none", "none", None
        self.cand, self.cand_n = None, 0
        self.latched = False  # after a right click, a drop or a scroll, nothing fires until the hand opens
        self.pinch_palm, self.dragging, self.frozen = None, False, None
        self.last_click = (0.0, 0.0, 0.0, 0)  # t, x, y, count
        self.arm_t0, self.arm_anchor, self.arm_progress = None, None, 0.0
        self.lost_t = None
        self.fx, self.fy = OneEuro(), OneEuro()
        self.sfx, self.sfy = OneEuro(), OneEuro()  # the hand while it holds the page
        self.cursor = None
        self.posted = collections.deque(maxlen=3)
        self.pfx, self.pfy = OneEuro(0.01), OneEuro(0.01)  # relative mapping: the palm in image px
        self.rel = None  # relative mapping: filtered palm, time, hand size and the cursor target since the re-anchor
        self.reanchor = True
        self.scroll_ref, self.scroll_acc, self.scroll_end_t = None, [0.0, 0.0], -1e9
        self.t_prev = None
        self.events = collections.deque(maxlen=40)
        self.f = None

    # ---- bookkeeping

    def event(self, kind, **kw):
        self.events.append({"t": time.time(), "ev": kind, **kw})
        self.log({"k": "e", "t": round(time.monotonic(), 3), "ev": kind, **kw})

    @property
    def state(self):
        return "armed" if self.armed else ("idle" if self.control else "off")

    @property
    def action(self):
        g = self.gesture
        if not self.armed:
            return ""
        if g == "pinch":
            return "drag" if self.dragging else ("-" if self.latched else "left click")
        if g == "pinch3":
            return "drag" if self.dragging else ("-" if self.latched else "scroll")
        if g == "point":
            return "right click"
        if g == "fist":
            return "rest"
        return "move" if g in ("open", "other") else ""

    def set_control(self, on):
        with self.lock:
            self.control = bool(on)
            if not on and self.armed:
                self.disarm("control off")
            self.event("control", on=self.control)

    def arm(self):
        if not Mouse.access():
            self.event("blocked", why="no Accessibility access")
            self.arm_t0 = None
            return
        self.armed = True
        self.cursor = self.mouse.pos()
        self.mouse.use(*self.cursor)
        self.posted.clear()
        self.posted.append(self.cursor)
        self.reanchor, self.latched = True, False
        self.event("arm")

    def disarm(self, why):
        if self.dragging and self.cursor:
            self.mouse.up(*self.cursor)
            self.dragging = False
        self.armed, self.frozen, self.scroll_ref, self.arm_t0 = False, None, None, None
        self.event("disarm", why=why)

    def screen(self, n=None):
        """Move the cursor, and the hand with it, to display n (1 = main) or the next one. Returns (index, count)."""
        with self.lock:
            m, rects = self.mouse, Mouse.displays()
            cur = m.use(*m.pos())
            i = (cur + 1) % len(rects) if n is None else n - 1
            if not 0 <= i < len(rects):
                raise ValueError(f"there are {len(rects)} screens")
            x, y, w, h = rects[i]
            m.use(x + w / 2, y + h / 2)
            if self.armed:
                self.put(x + w / 2, y + h / 2)  # put records it, so the trackpad check does not disarm
                self.reanchor = True
            else:
                m.move(x + w / 2, y + h / 2)
            self.event("screen", n=i + 1)
            return i, len(rects)

    def put(self, x, y):
        x, y = self.mouse.clamp(x, y)
        if self.cursor and dist((x, y), self.cursor) < 0.5:
            return
        self.cursor = (x, y)
        self.mouse.move(x, y, self.dragging)
        self.posted.append(self.cursor)

    def click(self, x, y):
        t0, lx, ly, n = self.last_click
        now = self.t_prev  # frame time
        n = n + 1 if now - t0 < 0.45 and dist((x, y), (lx, ly)) < 12 else 1
        self.mouse.down(x, y, n)
        self.mouse.up(x, y, n)
        self.last_click = (now, x, y, n)
        self.event("left click" if n == 1 else "double click", x=round(x), y=round(y), n=n)

    def drop(self):
        self.mouse.up(*self.cursor)
        self.dragging = False
        self.event("drop", x=round(self.cursor[0]), y=round(self.cursor[1]))

    # ---- per frame

    def step(self, hand, t, W, H):
        with self.lock:
            return self._step(hand, t, W, H)

    def _step(self, hand, t, W, H):
        S = SETTINGS
        self.t_prev = t
        if hand is None:
            self.f, self.gesture, self.raw, self.cand, self.cand_n = None, "none", "none", None, 0
            self.frozen, self.scroll_ref, self.arm_t0, self.arm_progress = None, None, None, 0.0
            if self.dragging:
                self.drop()
            if self.armed:
                self.lost_t = self.lost_t or t
                if t - self.lost_t > S["lost_disarm_s"]:
                    self.disarm("hand out of view")
            self.reanchor = True
            return
        self.lost_t = None
        f = self.f = features(hand["pts"], W, H)
        if self.clf.taught:
            self.raw, self.g_dist = self.clf.predict(shape_vector(hand["xyz"], W, H))
        else:
            self.raw, self.g_dist = rule_gesture(f), None
        if self.raw == self.cand:
            self.cand_n += 1
        else:
            self.cand, self.cand_n = self.raw, 1
        prev = self.gesture
        if self.raw != prev and self.cand_n >= DEBOUNCE[self.raw]:
            self.gesture = self.raw
        g = self.gesture

        if not self.control:
            return
        if not self.armed:
            self._arming(f, t)
            return

        # kill switch: someone else moved the cursor
        cur = self.mouse.pos()
        if self.posted and min(dist(cur, p) for p in self.posted) > S["kill_px"]:
            self.disarm("trackpad")
            return

        if g != prev:
            self._transition(prev, g, f, t)

        if g == "pinch" or (g == "pinch3" and self.dragging):
            if self.latched:
                return
            if not self.dragging:
                if self.frozen and dist(f["palm_px"], self.pinch_palm) / f["size"] >= S["drag_move"]:
                    self.mouse.down(*self.frozen)
                    self.dragging, self.reanchor = True, True
                    self.event("drag", x=round(self.frozen[0]), y=round(self.frozen[1]))
                else:
                    return  # the cursor waits where the pinch began, so the click lands there
            self._move(f, t)
        elif g == "pinch3":
            if not self.latched:
                self._scroll(f)
        elif g in ("point", "fist"):
            self.reanchor = True  # the cursor waits (a right click must land where it was aimed)
        else:
            self._move(f, t)

    def _transition(self, prev, g, f, t):
        # leaving
        if self.dragging and g not in ("pinch", "pinch3"):
            self.drop()
            self.latched = g in ("point", "fist")  # changing the hand to drop must not also right click
        elif prev == "pinch" and g in ("open", "other") and self.frozen and not self.latched:
            self.click(*self.frozen)
        if prev == "pinch3" and self.scroll_ref is not None:
            self.scroll_ref, self.scroll_end_t = None, t
            self.event("scroll end")
        self.frozen = None
        # entering
        if g == "open":
            self.latched, self.reanchor = False, True
        elif g == "pinch":
            if prev == "pinch3":
                self.latched = True  # loosening a 3-finger pinch passes through a pinch: no click
            elif not self.dragging and not self.latched:
                self.frozen, self.pinch_palm = self.cursor, f["palm_px"]
        elif g == "pinch3" and not self.dragging and not self.latched:
            self.scroll_ref, self.scroll_acc = list(f["palm_px"]), [0.0, 0.0]
            self.sfx.reset(f["palm_px"][0], t)
            self.sfy.reset(f["palm_px"][1], t)
            self.event("scroll start")
        elif g == "point" and not self.latched and t - self.scroll_end_t < SETTINGS["after_scroll_s"]:
            self.latched = True
            self.event("right click skipped", why="just scrolled")
        elif g == "point" and not self.latched:
            self.mouse.right_click(*self.cursor)
            self.event("right click", x=round(self.cursor[0]), y=round(self.cursor[1]))
            self.latched = True

    def _arming(self, f, t):
        S = SETTINGS
        if self.gesture == "open":
            if self.arm_t0 is None or dist(f["palm_px"], self.arm_anchor) / f["size"] > S["arm_drift"]:
                self.arm_t0, self.arm_anchor = t, f["palm_px"]
            self.arm_progress = min(1.0, (t - self.arm_t0) / S["arm_hold_s"])
            if self.arm_progress >= 1.0:
                self.arm_progress = 0.0
                self.arm()
        else:
            self.arm_t0, self.arm_progress = None, 0.0

    def _scroll(self, f):
        """Grab the page, like a touchscreen: while the 3-finger pinch holds, the page follows the hand (hand down =
        page down). The grab point trails the hand by a dead zone, so walking bounce smaller than that does nothing."""
        S, m = SETTINGS, self.mouse
        W, H = f["wh"]
        t = self.t_prev
        hx, hy = self.sfx(f["palm_px"][0], t), self.sfy(f["palm_px"][1], t)
        dead = S["scroll_dead"] * H
        moved = []
        for axis, h in ((1, hy), (0, hx)):
            d = h - self.scroll_ref[axis]
            if abs(d) > dead:
                step = d - math.copysign(dead, d)
                self.scroll_ref[axis] += step
                moved.append(step)
            else:
                moved.append(0.0)
        bh = S["box_w"] * W / (m.w / m.h)  # the cursor box's height in image px
        k = m.h / bh * S["scroll_gain"] * (-1 if S["scroll_invert"] else 1)  # screen px per image px
        wheel = []
        for axis, d in ((1, moved[0]), (0, moved[1])):
            self.scroll_acc[axis] += d * k  # positive wheel = the page moves down / right
            step = int(self.scroll_acc[axis])
            self.scroll_acc[axis] -= step
            wheel.append(step)
        if any(wheel):
            self.mouse.scroll(wheel[0], wheel[1])
        self.reanchor = True

    def _move(self, f, t):
        S, m = SETTINGS, self.mouse
        if S["mapping"] == "absolute":
            bw = S["box_w"]
            W, H = f["wh"]
            bh = bw * W / (m.w / m.h) / H  # the box has the screen's shape
            nx = min(max((f["palm"][0] - (S["box_cx"] - bw / 2)) / bw, 0.0), 1.0)
            ny = min(max((f["palm"][1] - (S["box_cy"] - bh / 2)) / bh, 0.0), 1.0)
            tx, ty = m.ox + nx * (m.w - 1), m.oy + ny * (m.h - 1)
            if self.reanchor:
                self.fx.reset(self.cursor[0], t)
                self.fy.reset(self.cursor[1], t)
                self.reanchor = False
        else:  # a trackpad with pointer acceleration: a slow hand moves the cursor finely, a fast one far
            p, r = f["palm_px"], self.rel
            if self.reanchor or r is None or t - r["t"] > 0.2:  # a fist, a click, a gap: start again from here
                self.pfx.reset(p[0], t)
                self.pfy.reset(p[1], t)
                self.rel = {"palm": p, "t": t, "size": f["size"], "pos": self.cursor}
                self.reanchor = False
                return
            sx, sy = self.pfx(p[0], t), self.pfy(p[1], t)  # filter first: summed raw deltas would drift
            dx, dy = sx - r["palm"][0], sy - r["palm"][1]
            v = math.hypot(dx, dy) / max(t - r["t"], 1e-3) / r["size"]  # hand sizes per second
            r["palm"], r["t"] = (sx, sy), t
            r["size"] += 0.1 * (f["size"] - r["size"])
            if v < S["rel_floor"]:
                return
            a = min(max((v - S["rel_slow_v"]) / (S["rel_fast_v"] - S["rel_slow_v"]), 0.0), 1.0)
            k = (S["rel_slow"] + (S["rel_fast"] - S["rel_slow"]) * a * a * (3 - 2 * a)) / r["size"]  # points per px
            r["pos"] = m.clamp(r["pos"][0] + dx * k, r["pos"][1] + dy * k)  # at an edge nothing piles up
            self.put(*r["pos"])  # no sticky zone: on a summed target it would be backlash
            return
        fx, fy = self.fx(tx, t), self.fy(ty, t)
        cx, cy = self.cursor
        d = dist((fx, fy), (cx, cy))
        if d > S["sticky_px"]:
            k = (d - S["sticky_px"]) / d
            self.put(cx + (fx - cx) * k, cy + (fy - cy) * k)


# ---------------------------------------------------------------- camera, drawing, server


def camera_names():
    """Names in OpenCV's index order: its AVFoundation backend sorts the devices by unique ID."""
    try:
        devs = AVFoundation.AVCaptureDevice.devicesWithMediaType_(AVFoundation.AVMediaTypeVideo)
        return [d.localizedName() for d in sorted(devs, key=lambda d: str(d.uniqueID()))]
    except Exception:
        return []


class Camera(threading.Thread):
    """Reads one camera in its usual 16:9 mode, scaled to 640 px wide."""

    def __init__(self, index):
        super().__init__(daemon=True)
        self.want, self.index, self.cap = index, None, None
        self.cond = threading.Condition()
        self.frame, self.seq = None, 0
        self.stop = threading.Event()

    def _open(self, i):
        if self.cap:
            self.cap.release()
        self.cap = cv2.VideoCapture(i, cv2.CAP_AVFOUNDATION)
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        self.index = i

    def run(self):
        while not self.stop.is_set():
            if self.want != self.index:
                self._open(self.want)
            ok, f = self.cap.read()
            if not ok:
                time.sleep(0.02)
                continue
            if f.shape[1] != 640:
                f = cv2.resize(f, (640, round(f.shape[0] * 640 / f.shape[1])), interpolation=cv2.INTER_AREA)
            with self.cond:
                self.frame, self.seq = f, self.seq + 1
                self.cond.notify_all()
        if self.cap:
            self.cap.release()

    def wait(self, after, timeout=1.0):
        with self.cond:
            self.cond.wait_for(lambda: self.seq > after, timeout)
            return (self.frame, self.seq) if self.seq > after else (None, after)


def pick_camera(n):
    """The first camera whose picture is not black (a closed lid or a cover gives ~0 brightness)."""
    for i in range(max(n, 1)):
        cap = cv2.VideoCapture(i, cv2.CAP_AVFOUNDATION)
        frames = [cap.read()[1] for _ in range(15)]
        cap.release()
        frames = [f for f in frames if f is not None]
        if frames and frames[-1].mean() > 25:
            return i
    return 0


# On the mirrored image MediaPipe names the hands the other way round (checked by hand, 2026-12-11).
SWAP = {"Left": "Right", "Right": "Left"}


def parse_hands(res):
    """HandLandmarkerResult -> [{label, score, pts (21x2 normalized), xyz (21x3), world (21x3 metres)}]."""
    worlds = res.hand_world_landmarks or [None] * len(res.hand_landmarks)
    return [
        {
            "label": SWAP[hd[0].category_name],
            "score": float(hd[0].score),
            "pts": np.array([[p.x, p.y] for p in lms]),
            "xyz": np.array([[p.x, p.y, p.z] for p in lms]),
            "world": None if wl is None else np.array([[p.x, p.y, p.z] for p in wl]),
        }
        for lms, hd, wl in zip(res.hand_landmarks, res.handedness, worlds)
    ]


def frame_record(t, W, H, sel, hands, ctl):
    """One run.jsonl line: raw landmarks with depth, the features, and the controller's state."""
    f = ctl.f

    def num(v):
        if isinstance(v, tuple):
            return [round(float(x), 4) for x in v]
        return round(v, 4) if isinstance(v, float) else v

    return {
        "k": "f", "t": round(t, 3), "wh": [W, H], "sel": sel,
        "hands": [{"label": h["label"], "score": round(h["score"], 3), "lm": np.round(h["xyz"], 4).tolist(),
                   "world": None if h["world"] is None else np.round(h["world"], 4).tolist()} for h in hands],
        "f": None if f is None else {k: num(v) for k, v in f.items()},
        "gesture": ctl.gesture, "raw": ctl.raw, "g_dist": None if ctl.g_dist is None else round(ctl.g_dist, 3),
        "state": ctl.state, "drag": ctl.dragging, "latched": ctl.latched,
        "cursor": None if ctl.cursor is None else [round(ctl.cursor[0]), round(ctl.cursor[1])],
    }


STATE_BGR = {"off": (150, 150, 150), "idle": (0, 200, 255), "armed": (80, 220, 80)}


def draw(img, hands, sel, ctl, teach=None):
    H, W = img.shape[:2]
    S = SETTINGS
    st = ctl.state
    col = STATE_BGR[st]
    if S["mapping"] == "absolute" and st != "off":
        m = ctl.mouse
        bw = S["box_w"] * W
        bh = bw / (m.w / m.h)
        x0, y0 = int(S["box_cx"] * W - bw / 2), int(S["box_cy"] * H - bh / 2)
        cv2.rectangle(img, (x0, y0), (int(x0 + bw), int(y0 + bh)), col, 1)
    for i, h in enumerate(hands):
        P = (h["pts"] * np.array([W, H])).astype(int)
        c = col if i == sel else (110, 110, 110)
        for a, b in BONES:
            cv2.line(img, tuple(P[a]), tuple(P[b]), c, 2 if i == sel else 1, cv2.LINE_AA)
        for p in P:
            cv2.circle(img, tuple(p), 3, c, -1, cv2.LINE_AA)
        cv2.putText(img, f"{h['label']} {h['score']:.2f}", (P[0][0] - 30, P[0][1] + 24),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, c, 2, cv2.LINE_AA)
    f = ctl.f
    if f is not None and sel is not None:
        px, py = int(f["palm_px"][0]), int(f["palm_px"][1])
        cv2.circle(img, (px, py), 9, col, 2, cv2.LINE_AA)
        if ctl.arm_progress > 0:
            cv2.ellipse(img, (px, py), (26, 26), -90, 0, int(360 * ctl.arm_progress), (80, 220, 80), 4, cv2.LINE_AA)
        if ctl.scroll_ref is not None:  # the grab point, with the dead zone it trails the hand by
            rx, ry = int(ctl.scroll_ref[0]), int(ctl.scroll_ref[1])
            dz = int(S["scroll_dead"] * H)
            cv2.rectangle(img, (rx - dz, ry - dz), (rx + dz, ry + dz), (255, 180, 0), 2)
    act = ctl.action
    lines = [st.upper(), NAME[ctl.gesture] + (f"  ->  {act}" if act else "")]
    if teach is not None:
        lines = ["TEACH", teach.prompt]
    for k, line in enumerate(lines):
        y = 28 + k * 30
        cv2.putText(img, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 5, cv2.LINE_AA)
        cv2.putText(img, line, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.8, col if k == 0 else (240, 240, 240), 2, cv2.LINE_AA)
    if teach is not None:
        cv2.rectangle(img, (10, H - 18), (10 + int((W - 20) * teach.progress), H - 8), (80, 220, 80), -1)
    return img


class Frames:
    """The latest JPEG for the MJPEG stream."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpg, self.seq = None, 0

    def publish(self, jpg):
        with self.cond:
            self.jpg, self.seq = jpg, self.seq + 1
            self.cond.notify_all()

    def wait(self, after, timeout=2.0):
        with self.cond:
            self.cond.wait_for(lambda: self.seq > after, timeout)
            return (self.jpg, self.seq) if self.seq > after else (None, after)


def ensure_model():
    if not os.path.exists(MODEL):
        os.makedirs(os.path.dirname(MODEL), exist_ok=True)
        urllib.request.urlretrieve(MODEL_URL, MODEL + ".part")
        os.replace(MODEL + ".part", MODEL)


def default_camera(names):
    """The built-in camera by name (an iPhone's Continuity Camera is often listed too), else the first that is not black."""
    for i, n in enumerate(names):
        if "facetime" in n.lower() or "built-in" in n.lower():
            return i
    return pick_camera(len(names))


class Hands:
    """Camera -> hand landmarks -> gestures -> mouse events, on its own thread. The camera is open only while on."""

    def __init__(self, record=False, log_frames=False):
        self.mouse = Mouse()
        self.clf = Classifier()
        self.names = camera_names()
        self.camera = default_camera(self.names)
        self.ctl = Controller(self.mouse, self.log, self.clf)
        self.frames = Frames()
        self.teach, self.cam, self.thread = None, None, None
        self.on, self.stop_ev = False, threading.Event()
        self.recording, self.writer, self.log_frames = record, None, log_frames
        self.fps, self.det_ms, self.hands_seen = 0.0, 0.0, []
        self.access = Mouse.access()
        self.run_dir, self.logf = None, None
        self.log_lock = threading.Lock()

    def log(self, obj):
        with self.log_lock:
            if self.logf:
                self.logf.write(json.dumps(obj, separators=(",", ":")) + "\n")

    def start(self):
        if self.on:
            return
        ensure_model()
        self.run_dir = os.path.join(RUNS, time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(self.run_dir, exist_ok=True)
        self.logf = open(os.path.join(self.run_dir, "run.jsonl"), "a", buffering=1)
        self.stop_ev.clear()
        self.cam = Camera(self.camera)
        self.cam.start()
        self.on, self.hand_t = True, time.monotonic()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.ctl.event("hands on", camera=self.camera)

    def stop(self):
        if not self.on:
            return
        with self.ctl.lock:
            if self.ctl.armed:
                self.ctl.disarm("hands off")
            self.ctl.control = False
        self.stop_ev.set()
        self.cam.stop.set()
        if self.thread:
            self.thread.join(timeout=3)
        self.on, self.teach = False, None
        self.ctl.event("hands off")
        with self.log_lock:
            self.logf.close()
            self.logf = None

    def set_camera(self, index):
        self.camera = index
        if self.cam:
            self.cam.want = index

    def state(self):
        c = self.ctl
        with c.lock:
            return {
                "on": self.on,
                "state": c.state,
                "control": c.control,
                "gesture": c.gesture,
                "gesture_name": NAME[c.gesture],
                "action": c.action,
                "taught": self.clf.taught,
                "teach": None if self.teach is None else {"prompt": self.teach.prompt,
                                                          "progress": round(self.teach.progress, 2)},
                "arm_progress": round(c.arm_progress, 2),
                "hands": self.hands_seen,
                "fps": round(self.fps, 1) if self.on else 0,
                "det_ms": round(self.det_ms, 1),
                "access": self.access,
                "camera": {"index": self.camera, "names": self.names},
                "settings": SETTINGS,
                "recording": self.recording,
                "run_dir": self.run_dir,
                "events": list(c.events)[-15:],
            }

    def loop(self):
        model = vision.HandLandmarker.create_from_options(vision.HandLandmarkerOptions(
            base_options=BaseOptions(model_asset_path=MODEL), running_mode=vision.RunningMode.VIDEO, num_hands=2,
            min_hand_detection_confidence=0.5, min_hand_presence_confidence=0.5, min_tracking_confidence=0.5))
        seq, ts_last, t_fps, n_fps, n = 0, 0, time.monotonic(), 0, 0
        while not self.stop_ev.is_set():
            frame, seq = self.cam.wait(seq)
            if frame is None:
                continue
            img = cv2.flip(frame, 1)  # mirrored, like a selfie, so moving right moves the cursor right
            H, W = img.shape[:2]
            t = time.monotonic()
            ts = max(int(t * 1000), ts_last + 1)
            ts_last = ts
            t0 = time.perf_counter()
            res = model.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(img, cv2.COLOR_BGR2RGB)), ts)
            self.det_ms = 0.9 * self.det_ms + 0.1 * (time.perf_counter() - t0) * 1000
            try:
                hands = parse_hands(res)
                want = SETTINGS["hand"]
                cands = [i for i, h in enumerate(hands) if want == "any" or h["label"].lower() == want]
                sel = max(cands, key=lambda i: hands[i]["score"]) if cands else None
                if self.teach is not None:
                    h = hands[sel] if sel is not None else None
                    if not self.teach.tick(t, None if h is None else shape_vector(h["xyz"], W, H)):
                        self._finish_teach()
                self.ctl.step(hands[sel] if sel is not None else None, t, W, H)
                self.hands_seen = [f"{h['label']} {h['score']:.2f}" for h in hands]
                if hands:
                    self.hand_t = t
                n += 1
                if self.log_frames and (hands or n % 15 == 0):
                    self.log(frame_record(t, W, H, sel, hands, self.ctl))
                out = draw(img, hands, sel, self.ctl, self.teach)
            except Exception:  # one bad frame must not kill the loop or leave a button down
                with self.ctl.lock:
                    if self.ctl.armed:
                        self.ctl.disarm("error")
                self.log({"k": "error", "t": round(t, 3), "trace": traceback.format_exc()})
                print(traceback.format_exc(), flush=True)
                out = img
            ok, jpg = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                self.frames.publish(jpg.tobytes())
            self._record(out)
            n_fps += 1
            if t - t_fps >= 1.0:
                self.fps, n_fps, t_fps = n_fps / (t - t_fps), 0, t
                self.access = Mouse.access()
        self._record(None)

    def start_teach(self):
        self.ctl.set_control(False)
        self.teach = Teach(time.monotonic())
        self.ctl.event("teach start")

    def _finish_teach(self):
        counts, teach = self.teach.counts(), self.teach
        self.teach = None
        if min(counts.values()) < 20:
            self.ctl.event("teach failed", why="the hand was not seen long enough", counts=counts)
            return
        with self.ctl.lock:
            self.clf.fit(np.array(teach.X), teach.y)
            self.clf.save()
        self.log({"k": "teach", "X": np.round(np.array(teach.X), 4).tolist(), "y": teach.y})
        self.ctl.event("taught", counts=counts)

    def _record(self, img):
        if self.recording and img is not None:
            if self.writer is None:
                path = os.path.join(self.run_dir, f"overlay-{time.strftime('%H%M%S')}.mp4")
                self.writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"avc1"), 30, (img.shape[1], img.shape[0]))
                if not self.writer.isOpened():
                    self.writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 30, (img.shape[1], img.shape[0]))
                self.ctl.event("record", path=path)
            self.writer.write(img)
        elif self.writer is not None:
            self.writer.release()
            self.writer = None
