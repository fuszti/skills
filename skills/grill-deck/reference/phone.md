# The deck on a phone, during a voice call

Use this when the user is on the phone or in a cloud session, where the local server cannot run. The cards are a
private claude.ai artifact (`app/phone.html`). The voice call, or the chat, takes the place of the deck's mic and
judge. The interview itself does not change: same design tree, same cards, the same "facts are your job, decisions are
the user's".

You need the Artifact tools (publish, database, comments). Without them, say so and offer the local deck. This mode has
no `$D`: no probes panel, budget, `check` or `export`. Keep the skeleton topics and the reviewer's view in your head,
and ask fewer, simpler questions than on a desktop.

## Start

1. Publish `app/phone.html` as `index.html` of a new artifact, unchanged and private. Never write the subject into the
   file: it lives in the database.
2. Declare the capabilities. The tool's own description of them wins over this example:
   ```json
   {"db": {"rules": [{"path": "", "read": "admin", "write": "admin"}]}, "sample": {}, "comments": {}, "ui": {"claims": "all"}}
   ```
   `db` holds the cards, `sample` powers "Draw it" and "Explain it", and `comments` lets the Send button wake you.
3. Write the deck, then give the user the link.

## The data

| Document | Fields |
|---|---|
| `meta/now` | `deck` (which deck the page shows), `focus` and `focusAt` (epoch ms): offers to jump to a card you talk about |
| `decks/<id>` | `title`, `lang` (`en`, `hu`), `note` (one line above the cards), `context` (background for "Draw it" and "Explain it"), `round` |
| `decks/<id>/questions/<qid>` | `order`, `topic`, `title`, `body`, `options: [{label, note}]`, `rec` (0-based), `multi`, `stake: "high"`, `why`, `counter`, `flip`, `prereqs: [qid]`, `when: {q, in: [option index]}` |
| `decks/<id>/answers/<qid>` | `pick: [index]`, `note`, `by: "tap"` or `"voice"`, `sent`, `done`, `want: ["visual", "explain"]`, `at` (epoch ms) |
| `decks/<id>/extras/<id>` | `q`, `at`, `title`, `hint`, and `spec` (a drawing) or `text` |

- A card shows when all `prereqs` are answered and `when` matches. It leaves the deck once it is answered and `sent` or
  `done`; the Map brings it back.
- Your write to an answer needs an `at` newer than the stored one, or the page keeps its own version.
- Drawings are data, not HTML. `spec.kind` is `flow`, `compare`, `hub` or `day`; the `SPEC` text in `phone.html` shows
  each shape. Draw one only when structure or time decides the question.
- A language is one table of strings in `phone.html` (`LANGS`).

## Each round

- **Send** posts a comment on the artifact that starts with `[grill-deck <id>]` and wakes the session. Read
  `answers`, not only the comment: the user may have tapped again since.
- **Speech** reaches you as a message. Write what it answers into `answers` with `by: "voice"` and `sent: true`.
- Then, in one write: add the questions that the answers open, reword what they change, delete what became moot, and
  set a short `note`. Confirm in the comment thread in one line.

## What the first users corrected

- **Their words, not your mapping.** A spoken answer goes into `note` as they said it, without the filler. Set `pick`
  only when they clearly chose that option.
- **Say little.** They see the cards. Never read a card, its options or your reasons aloud.
- **Settled cards leave the view**, so what is left to decide stays clear.
- **A rejected idea stays rejected.** Do not bring it back in a later card.
- **Options come first**, drawings below them, so the choice is on the first screen.

## Done

When no card is open, write the decisions down where the user keeps such things, list the steps that are theirs in
order, and leave the page as the record.
