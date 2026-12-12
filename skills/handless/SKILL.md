---
name: handless
description: Hands-free development on the Mac - one shared voice hub (native mic, local Whisper, "Computer, …" commands for tabs, URLs and apps) that grill-deck and the shorts feed listen through, and webcam hand control (move, click, drag, scroll, right click in the air). Use when the user types /handless, wants to control the Mac with gestures or voice commands, works from a treadmill, or asks to start, stop or tune the voice hub.
---

# handless

One local hub for working without keyboard and mouse. It runs once per machine and every app shares it:

- **Voice**: one native mic stream, Silero speech detection and one Whisper model. An utterance that starts with the
  wake word ("Computer, switch to the pull request tab") is a **command** the hub runs itself. Any other utterance is
  **talk** and goes to the **active listener**: the app that joined the hub and has the focus (grill-deck, the shorts
  feed). Nothing else loads Whisper, so two apps never hold two models or hear the mic twice.
- **Hands**: the webcam tracks the right hand, and gestures drive the mouse. The camera is open only while hands are on.

The page at `http://localhost:8791/` shows both: where each sentence went, which app listens, the camera with the
tracked hand, and the tuning.

## Start

Run it in the background (Bash `run_in_background`), and tell the user the URL in one line:

```bash
bash <handless base directory>/scripts/handless            # voice only
bash <handless base directory>/scripts/handless --hands    # voice and hand control
```

- A second start finds the running hub, opens its page (with `--hands` it switches hands on) and exits.
- grill-deck and the shorts feed start the hub themselves when they need voice (`scripts/hubclient.py`); then it runs
  without a page or camera.
- It stops by itself after `stop_idle_minutes` (30) with no page, listener or hands, which frees Whisper's 2-4 GB.
  To stop it now: `kill $(python3 -c "import json;print(json.load(open('$HOME/.handless/hub.json'))['pid'])")`.

macOS asks once per permission, always for the terminal app the session runs in (iTerm, for example):
**Microphone** (voice), **Camera** (hands), **Accessibility** (hands move the mouse; restart the hub after granting
it) and **Automation** for the browser (the first tab command). If the page says "accessibility missing", open the
setting with `open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"`.

## Voice

| The user says | What happens |
|---|---|
| "Computer, switch to the pull request tab" | the browser tab whose title or address matches |
| "Computer, tab 3" / "open github.com" / "open localhost 3000" | tab by number, a URL |
| "Computer, new tab / close tab / back / forward / reload / scroll down" | the frontmost browser, or the page |
| "Computer, switch to Slack" / "open Obsidian" | an app, running or installed |
| "Computer, other screen" / "screen 2" / "main screen" | the cursor, and the hand, move to that display |
| "Computer, talk to grill-deck" | that listener gets the talk from now on |
| "Computer, hands on / hands off / stop listening" | hand control, the mic |
| "Computer." … "close tab" | a bare wake word: the next utterance (within 6 s) is the command |
| "Computer, switch to the" … "preview tab" | a command cut by a pause (it ends in "the", "to", "open" …): the next utterance finishes it |
| anything else | talk, to the active listener |

Rules match first and answer in under a second; other phrasings go to Haiku (`claude -p`), which can only pick one of
the same actions or none. A short system sound says done (Tink) or failed (Basso).

The Mac's own sound reaches the mic: there is no echo cancellation. A listener that plays audio sets a **hold**
(the shorts feed does while its video plays): talk is dropped and only rule-matched commands run.

To add a command, add a rule to `scripts/commands.py` (and the action to its Haiku prompt when Haiku may pick it).

## Hands

Switch on with `--hands`, the page or "Computer, hands on". Nothing reaches the Mac until the user switches
**Control** on and holds an open hand still for 1 s (armed). The hand leaving the view, or a touch of the trackpad,
disarms it. The hand drives one display: the one under the cursor when it arms; "Computer, other screen" moves it to the
next one (one box over all screens would make each too small in the camera image). The camera turns off after
`hands_off_minutes` (10) without a hand in view.

The hand works like a trackpad with pointer acceleration (Mapping: relative): a slow hand moves the cursor finely, a
quick sweep moves it far, and a fist lifts the hand (fist, move back, open). Mapping: absolute makes a box of the camera
image the screen instead; it is too sensitive for small targets.

| Gesture | Does |
|---|---|
| 🖐️ open hand | moves the cursor |
| 👌 pinch (thumb + index) | left click; twice is a double click; pinch and move half a hand to drag |
| 🤌 3-finger pinch (thumb + index + middle) | grabs the page and moves it, like a touchscreen |
| ☝️ point (index out, the others curled) | right click (not within 1 s after a scroll: a relaxing hand looks like a point) |
| ✊ fist | rest: the cursor stays while the hand moves |

The built-in rules work for most hands. When two gestures get mixed up, the user presses **Teach gestures** on the
page and shows each for 3 s; from then on gestures are recognised from those examples (`~/.handless/gestures.json`).

## Settings and logs

- `~/.config/handless/config.json`: `wake_words`, `mic`, `whisper_model`, `command_model`, `vad_threshold`,
  `hangover_s`, `sounds`, `stop_idle_minutes`, `hands_off_minutes` (defaults in `scripts/hub.py`). The hand tuning
  lives on the page.
- `~/.handless/voice.jsonl`: every utterance and where it went. Read it when a command or a wake word was missed.
- `~/.handless/runs/<time>/`: hand events per session; with `--log-frames` also landmarks and gestures per frame,
  with `--record` the camera view with the overlay. Read them when the user says a gesture misfired.
- `~/.handless/hub.log`: the hub's output when another app started it.
