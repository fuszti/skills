"""What the hub does with "Computer, <command>".

Rules first: they need no model and answer in well under a second. Anything they do not recognise goes to Haiku
(`claude -p`, no tools), which may only pick one of the same actions; an unknown request does nothing.

Actions: switch_tab, open_url, new_tab, close_tab, back, forward, reload, scroll, focus_app, screen, talk_to, hands, mic,
help.
Browser actions use AppleScript on the frontmost browser (else the first running one of BROWSERS). The first one makes
macOS ask whether the terminal may control that browser (Privacy & Security -> Automation).
"""

import difflib
import json
import os
import re
import subprocess
import urllib.parse

import Quartz

BROWSERS = ("Google Chrome", "Brave Browser", "Microsoft Edge", "Arc", "Safari")
STOP = {"the", "a", "an", "to", "tab", "tabs", "page", "window", "my", "me", "please", "one", "on", "of", "go",
        "switch", "show", "open", "jump", "back", "and"}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
            "last": -1}
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4}
# A command ending in one of these was cut by a pause ("switch to the" ... "preview tab"): the hub waits for the rest.
DANGLING = {"the", "a", "an", "to", "my", "on", "of", "for", "in", "into", "at", "with", "and", "or", "switch", "go",
            "jump", "change", "move", "open", "show", "find", "talk", "speak", "close", "scroll"}
HELP = ("switch to the <name> tab | tab 3 | open <site or localhost 3000> | new tab | close tab | back | forward | "
        "reload | scroll up/down | switch to <app> | other screen | screen 2 | talk to <app> | hands on/off | "
        "stop listening")


def unfinished(cmd):
    w = words(cmd)
    return bool(w) and w[-1] in DANGLING


def osa(script, timeout=8):
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        err = r.stderr.strip()
        if "-1743" in err or "Not authorized" in err:
            raise RuntimeError("macOS blocked it: allow your terminal under Privacy & Security -> Automation")
        raise RuntimeError(err[:200] or "osascript failed")
    return r.stdout.strip()


def words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def running_apps():
    out = osa('tell application "System Events" to get name of every application process whose background only is false')
    return [a.strip() for a in out.split(",") if a.strip()]


def installed_apps():
    names = []
    for d in ("/Applications", "/System/Applications", os.path.expanduser("~/Applications")):
        try:
            names += [f[:-4] for f in os.listdir(d) if f.endswith(".app")]
        except OSError:
            pass
    return names


def frontmost():
    return osa('tell application "System Events" to get name of first application process whose frontmost is true')


class Browser:
    def __init__(self, name):
        self.name = name
        self.safari = name == "Safari"

    @classmethod
    def find(cls, apps):
        try:
            front = frontmost()
        except RuntimeError:
            front = ""
        for b in (front, *BROWSERS):
            if b in BROWSERS and b in apps:
                return cls(b)
        return None

    def tabs(self):
        title = "name" if self.safari else "title"
        out = osa(f'''tell application "{self.name}"
set out to ""
repeat with w from 1 to (count of windows)
  repeat with t from 1 to (count of tabs of window w)
    set out to out & w & "\\t" & t & "\\t" & ({title} of tab t of window w) & "\\t" & (URL of tab t of window w) & "\\n"
  end repeat
end repeat
return out
end tell''')
        rows = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 4:
                rows.append({"w": int(parts[0]), "t": int(parts[1]), "title": parts[2], "url": parts[3]})
        return rows

    def activate_tab(self, w, t):
        if self.safari:
            osa(f'tell application "Safari"\nset current tab of window {w} to tab {t} of window {w}\n'
                f'set index of window {w} to 1\nactivate\nend tell')
        else:
            osa(f'tell application "{self.name}"\nset active tab index of window {w} to {t}\n'
                f'set index of window {w} to 1\nactivate\nend tell')

    def open_url(self, url):
        osa(f'tell application "{self.name}"\nactivate\nopen location "{url}"\nend tell')

    def tab_do(self, what):
        if self.safari:
            js = {"back": "history.back()", "forward": "history.forward()", "reload": "location.reload()"}
            if what == "close":
                osa('tell application "Safari" to close current tab of front window')
            elif what == "new":
                osa('tell application "Safari"\nactivate\ntell front window to set current tab to (make new tab)\nend tell')
            else:
                osa(f'tell application "Safari" to do JavaScript "{js[what]}" in current tab of front window')
            return
        verb = {"back": "go back", "forward": "go forward", "reload": "reload", "close": "close"}
        if what == "new":
            osa(f'tell application "{self.name}"\nactivate\ntell front window to make new tab\nend tell')
        else:
            osa(f'tell application "{self.name}" to tell active tab of front window to {verb[what]}')


def hit(w, hay):
    """1 for the word or a prefix of one, 0.8 for a near miss (Whisper heard "Simpon" for SymphonIQ), else 0."""
    if w in hay or (len(w) >= 3 and any(h.startswith(w) for h in hay)):
        return 1.0
    if len(w) >= 5 and any(difflib.SequenceMatcher(None, w, h[:n]).ratio() >= 0.75
                           for h in hay for n in (len(w), len(w) + 1, len(w) + 2)):
        return 0.8
    return 0.0


def match_tab(query, tabs):
    """The tab whose title and site best match the query's words (a word only in the rest of the address counts
    half); None below half. A tie goes to the tab whose title the query covers most ("SymphonIQ" over a long PR title
    that mentions it)."""
    q = [w for w in words(query) if w not in STOP]
    if not q:
        return None
    best, score = None, 0.0
    for tab in tabs:
        title = set(words(tab["title"]))
        url = urllib.parse.urlsplit(tab["url"])
        site, rest = title | set(words(url.netloc)), set(words(url.path + " " + url.query))
        s = sum(max(hit(w, site), hit(w, rest) / 2) for w in q) / len(q)
        s += 0.1 * sum(1 for h in title if any(hit(w, {h}) for w in q)) / max(len(title), 1)
        if s > score:
            best, score = tab, s
    return best if score >= 0.5 else None


def match_name(query, names):
    q = " ".join(w for w in words(query) if w not in STOP)
    if not q:
        return None
    for n in names:
        if q == " ".join(words(n)):
            return n
    for n in names:
        nw = " ".join(words(n))
        if q in nw or nw in q:
            return n
    return None


def to_url(text):
    t = text.strip().strip(".").lower()
    m = re.match(r"^localhost\s*(?:port\s*)?:?\s*(\d{2,5})(/\S*)?$", t)
    if m:
        return f"http://localhost:{m.group(1)}{m.group(2) or ''}"
    t = re.sub(r"\s+dot\s+", ".", t).replace(" ", "")
    if re.match(r"^(https?://)?[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?$", t):
        return t if t.startswith("http") else "https://" + t
    return None


def scroll(direction, pages=1.0):
    dy = int(600 * pages) * (1 if direction == "up" else -1)
    e = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitPixel, 1, dy)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)


HAIKU_SYSTEM = """You turn one spoken command into one action for a Mac. Reply with JSON only, one object:
{"action": "switch_tab", "window": W, "tab": T} | {"action": "open_url", "url": "..."} |
{"action": "new_tab"} | {"action": "close_tab"} | {"action": "back"} | {"action": "forward"} | {"action": "reload"} |
{"action": "scroll", "direction": "up"|"down"} | {"action": "focus_app", "app": "<one of the running apps>"} |
{"action": "talk_to", "listener": "<one of the listener ids>"} | {"action": "hands", "on": true|false} |
{"action": "screen", "n": <display number, 1 = main> | null for the next one} |
{"action": "none", "why": "..."}
Pick switch_tab only for a tab in the list, focus_app only for an app in the list. When unsure, answer none."""


class Commands:
    def __init__(self, hub):
        self.hub = hub  # listeners, focus(), set_hands(), voice

    def run(self, text, allow_model=True):
        """Returns (ok, what happened) in a few words for the page and the log."""
        try:
            return self._run(text, allow_model)
        except Exception as exc:
            return False, str(exc)[:200]

    def _run(self, text, allow_model):
        t = text.strip().strip(".!?").strip()
        low = " ".join(words(t))
        hub = self.hub
        if re.fullmatch(r"(what can i say|help|commands)", low):
            return True, HELP
        if re.fullmatch(r"(stop listening|mute( the)?( mic)?|mic off|microphone off)", low):
            hub.voice.set_on(False)
            return True, "mic off (switch it on on the page)"
        m = re.fullmatch(r"(?:hands?|hand control|gestures?)\s+(on|off)|(start|stop) (?:the )?(?:hands?|hand control|gestures?)", low)
        if m:
            on = (m.group(1) or m.group(2)) in ("on", "start")
            hub.set_hands(on)
            return True, f"hands {'on' if on else 'off'}"
        m = re.fullmatch(r"(?:talk|speak|listen) to (.+)", low)
        if m:
            lid = match_name(m.group(1), [l["name"] for l in hub.listeners()])
            if lid:
                hub.focus_by_name(lid)
                return True, f"talking to {lid}"
            return False, f"no app called {m.group(1)!r} is listening"
        screen = r"(?:screen|monitor|display)s?"
        m = re.fullmatch(rf"(?:(?:switch|go|move|jump|change) (?:to )?)?(?:the )?"
                         rf"(?:(other|next|main) {screen}|{screen}(?: (\d|one|two|three|four))?)", low)
        if m:  # "other screen" / "switch screens": the next one; "main screen": 1; "screen 2"
            which, num = m.groups()
            n = 1 if which == "main" else (int(NUMBERS.get(num, num)) if num else None)
            i, count = hub.hands.ctl.screen(n)
            return True, f"screen {i + 1} of {count}"
        m = re.fullmatch(r"scroll (up|down)(?: (?:a lot|more))?", low)
        if m:
            scroll(m.group(1), 2.0 if low.endswith(("a lot", "more")) else 1.0)
            return True, f"scrolled {m.group(1)}"
        apps = running_apps()
        browser = Browser.find(apps)
        simple = {"new tab": "new", "open a new tab": "new", "open new tab": "new", "close tab": "close",
                  "close the tab": "close", "close this tab": "close", "go back": "back", "back": "back",
                  "go forward": "forward", "forward": "forward", "reload": "reload", "refresh": "reload",
                  "reload the page": "reload", "refresh the page": "reload"}
        if low in simple:
            if not browser:
                return False, "no browser is running"
            browser.tab_do(simple[low])
            return True, f"{simple[low]} in {browser.name}"
        m = re.fullmatch(r"(?:open|go to)\s+(.+)", t, flags=re.I)
        if m and to_url(m.group(1)):
            if not browser:
                subprocess.run(["open", to_url(m.group(1))])
                return True, f"opened {to_url(m.group(1))}"
            browser.open_url(to_url(m.group(1)))
            return True, f"opened {to_url(m.group(1))} in {browser.name}"
        m = re.fullmatch(r"(?:open|start|launch) (.+)", low)
        if m and not m.group(1).endswith("tab"):
            app = match_name(m.group(1), apps) or match_name(m.group(1), installed_apps())
            if app:
                subprocess.run(["open", "-a", app])
                return True, f"opened {app}"
        m = re.fullmatch(r"(?:switch|go|jump|change) to (.+)|(?:show|open|find) (?:me )?(?:the )?(.+?) tab|tab (\d+)|(.+) tab", low)
        if m:
            target = next(g for g in m.groups() if g)
            tabs = browser.tabs() if browser else []
            n = int(m.group(3)) if m.group(3) else next((v for k, v in ORDINALS.items() if re.fullmatch(f"(the )?{k}( tab)?", target)), None)
            if n and tabs:
                front = [x for x in tabs if x["w"] == 1]
                tab = front[n - 1] if n == -1 or 0 < n <= len(front) else None
                if tab:
                    browser.activate_tab(tab["w"], tab["t"])
                    return True, f"tab {tab['t']}: {tab['title'][:60]}"
            lid = match_name(target, [l["name"] for l in hub.listeners()])
            if lid and not target.endswith("tab"):
                hub.focus_by_name(lid)
                return True, f"talking to {lid}"
            tab = match_tab(target, tabs)
            if tab:
                browser.activate_tab(tab["w"], tab["t"])
                return True, f"tab: {tab['title'][:60]}"
            app = match_name(target, apps)
            if app:
                osa(f'tell application "{app}" to activate')
                return True, f"switched to {app}"
        if not allow_model:
            return False, "not understood"
        return self._haiku(t, apps, browser)

    def _haiku(self, text, apps, browser):
        tabs = browser.tabs()[:60] if browser else []
        ctx = {
            "command": text,
            "browser": browser.name if browser else None,
            "tabs": [{"window": x["w"], "tab": x["t"], "title": x["title"][:80], "url": x["url"][:80]} for x in tabs],
            "running_apps": apps,
            "listener_ids": [l["id"] for l in self.hub.listeners()],
        }
        r = subprocess.run(
            ["claude", "-p", "--model", self.hub.cfg["command_model"], "--output-format", "json", "--system-prompt",
             HAIKU_SYSTEM, "--tools", "", "--disable-slash-commands", "--strict-mcp-config", "--no-session-persistence",
             "--setting-sources", ""],
            input=json.dumps(ctx), capture_output=True, text=True, timeout=45,
        )
        result = json.loads(r.stdout or "{}").get("result", "")
        m = re.search(r"\{.*\}", result, flags=re.S)
        a = json.loads(m.group(0)) if m else {"action": "none", "why": "no answer"}
        act = a.get("action")
        if act == "switch_tab" and browser:
            tab = next((x for x in tabs if x["w"] == a.get("window") and x["t"] == a.get("tab")), None)
            if tab:
                browser.activate_tab(tab["w"], tab["t"])
                return True, f"tab: {tab['title'][:60]} (Haiku)"
        elif act == "open_url" and a.get("url", "").startswith(("http://", "https://")):
            (browser.open_url if browser else lambda u: subprocess.run(["open", u]))(a["url"])
            return True, f"opened {a['url']} (Haiku)"
        elif act in ("new_tab", "close_tab", "back", "forward", "reload") and browser:
            browser.tab_do({"new_tab": "new", "close_tab": "close"}.get(act, act))
            return True, f"{act} (Haiku)"
        elif act == "scroll" and a.get("direction") in ("up", "down"):
            scroll(a["direction"])
            return True, f"scrolled {a['direction']} (Haiku)"
        elif act == "focus_app" and a.get("app") in apps:
            osa(f'tell application "{a["app"]}" to activate')
            return True, f"switched to {a['app']} (Haiku)"
        elif act == "talk_to" and a.get("listener") in ctx["listener_ids"]:
            self.hub.focus(a["listener"])
            return True, f"talking to {a['listener']} (Haiku)"
        elif act == "hands" and isinstance(a.get("on"), bool):
            self.hub.set_hands(a["on"])
            return True, f"hands {'on' if a['on'] else 'off'} (Haiku)"
        elif act == "screen" and (a.get("n") is None or isinstance(a.get("n"), int)):
            i, count = self.hub.hands.ctl.screen(a.get("n"))
            return True, f"screen {i + 1} of {count} (Haiku)"
        return False, "not understood" + (f": {a.get('why')}" if a.get("why") else "")
