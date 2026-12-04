---
name: architecting-texts
description: Use when putting a text together with the user before it is drafted - a post, thread, essay, newsletter, article, talk or announcement - deciding what to say and how to organize and tell it, including grilling the user about a text (grill-deck, grilling), or when a draft does not land and its structure needs a diagnosis.
---

# Architecting texts

A text has a backend. Under the words sit nine layers, and each layer is a set of decisions. Settle them bottom-up,
like a software spec: what the text must do to whom, then the message tree and its argument, then the arrangement
and flow, then the surface, media and package. Write the draft from the settled spec. Test the draft top-down.

Each decision is one of three kinds of work:

- **Pull:** the material belongs to the author: what happened, what they believe, their scenes and numbers. Ask for
  it. Claude structures it and never supplies it.
- **Choose:** the structure is a choice: the pattern, the order, the register, the role of an image. Claude proposes
  2–4 options built from the author's material, with a recommendation. The author picks.
- **Look up:** facts about the world are Claude's job: the platform's fold and limits, what others already published,
  whether a number may go public.

## The layers

The order: first the raw material (see "Pulling material"), then the layers. The **After** column says which
layers must be settled before a layer opens.

| # | Layer | Settle | Kind | After | Done when |
|---|---|---|---|---|---|
| 1 | Intent | the reader's state before the first line and after the last (knows, believes, feels, does); the promise the opening makes | pull | – | "Before: …" and "After: …", one sentence each |
| 2 | Reader | one specific reader; what they already know and wrongly believe; where the text meets them; the terms and steps the author takes for granted (curse of knowledge) | pull | 1 | the reader in one line, and the list of terms to explain or cut |
| 3 | Message | the **governing thought**: one sentence, a claim someone could disagree with, not a topic. Under it 1–4 **pillars** that do not overlap and together carry it. A one-sentence gist per section. Look up whether the claim is already a common take | pull, then Claude phrases | 1, 2 | the author accepts the governing thought in their own words; each pillar answers "why or how is that true?" |
| 4 | Argument | per pillar: **grounds** (the author's own scene, number or example), **warrant** (the unstated bridge from grounds to claim: does this reader share it?), qualifier (how sure), rebuttal (the strongest objection and its answer) | pull | 3 | every pillar has grounds the author owns; the strongest objection has an answer, or the claim shrinks |
| 5 | Arrangement | the deep pattern and its moves: answer first (SCQA, inverted pyramid), story (orientation → complication → evaluation → resolution → coda), turn (kishōtenketsu), numbered chain (thread) | choose | 3, 4 | each move maps to a node of layers 3–4, and no node is left out |
| 6 | Flow | **but** or **therefore** at each joint between moves, never "and then"; the gap the opening opens (concrete, moderate) and the move that closes it; a payoff for every setup | choose | 5 | a but or therefore named for each joint; each opened gap closes |
| 7 | Surface | register and voice for this reader; how sure it sounds (hedges, boosters) against the qualifiers of layer 4; a concrete example within reach of each abstract claim (claim → example → lesson); the language | choose | 2, 5 | a sample paragraph the author accepts as theirs |
| 8 | Media | per image, clip or slide: hook, proof (grounds) or explanatory model; which carries the point, the image or the text; the text then anchors the image instead of repeating it | choose | 4, 5 | every medium has a role; a decorative one is cut |
| 9 | Package | the platform and its **fold**: the preview (first lines, subject + preheader, title + first paragraph) is a second text that earns the click alone; title and headings that, read alone, give the governing thought and pillars; links, tags, alt text, timing; what must not be exposed and who signs off | look up, then choose | 3, 5 | the preview stands alone; the headings alone retell the message |

A layer the text does not need settles as `n/a: <why>` (a text-only post has no media). Depth follows the genre:

| Genre | Full depth | Light |
|---|---|---|
| Post | 1–3, 5, 6, 9 | 4 (one grounds per pillar, one objection), 7, 8 |
| Thread | 1–3, 5, 6 (a gap and a payoff per unit), 9 (unit 1 is the preview) | 4, 7, 8 |
| Essay, article, talk, one-essay newsletter | all; for email, 9 is the sender, subject and preheader | – |
| Newsletter of several modules | 1, 2, 7 (the voice holds the modules together), 9 (subject + preheader); 3–6 per module | – |

## Pulling material

Material comes before structure. The governing thought is found in the author's material, never picked from a menu
Claude wrote before hearing it. Open with one open request for the raw material ("Tell me the story behind this"),
then pull with these:

- **The last specific time:** "Walk me through the last time this happened." A "usually" or "always" in the answer is
  the cue to ask for one specific time.
- **Scene before meaning:** get what happened before asking why it matters. A "why" asked first gets a slogan.
- **One example per claim:** after a general statement, "for example?"
- **Change point:** the biggest obstacle, and how they got past it: the before and after.
- **So what, again:** "Why does that matter, and to whom?" until the answer is something the reader cares about. This
  climbs from a topic to the governing thought.
- **The objector:** "Who would disagree, and what would they say?" It gives the rebuttal, and often the turn.
- **Lean questions:** one question at a time, with no opinion in it.

Play the material back as a numbered list in the author's words, and build the candidates for the governing thought
from it.

## The spec

The settled layers are the text spec: first the numbered material in the author's words, then one section per
layer, each decision with its done-when test. Keep it in a file
next to the draft (`<slug>.spec.md`; with grill-deck, in the session folder), in the language of the text. Write the
draft from the spec alone. When drafting finds a gap (a move without grounds, a joint without a but or therefore),
that is a spec bug: reopen that layer.

## Testing a draft

Run these on every draft. A failure names the layer to reopen.

1. **Retell:** from the draft alone, the governing thought in one sentence (3).
2. **Preview:** read only what shows before the fold. Would this reader open it? (9)
3. **Joints:** a but or therefore at each joint, and every gap closed (6).
4. **Ladder:** a concrete example under each abstract claim (7).
5. **Headings:** read only the title and headings. Do they give the message? (9)
6. **Promise:** the end delivers what the opening promised, and the After state of layer 1 (1).
7. **Cold reader:** a fresh agent reads the draft as the reader of layer 2, with the prompt in
   `reference/cold-reader.md`. A retell that differs from the governing thought is the top finding.

To diagnose a draft someone brings, run the same tests and report by layer, the lowest broken layer first: better
flow cannot save a missing governing thought. Ask only the frontier: the decisions of the lowest broken layers. The
layers after them wait until those settle.

## With a grilling session

The layers are the design tree, and the After column gives the prereqs. Pulled material and choices are the user's
to give; look-ups are research.

- **grill-deck:** for a text, the nine layers are the skeleton topics (`skeleton: true`, ids `intent`, `reader`,
  `message`, `argument`, `arrangement`, `flow`, `surface`, `media`, `package`), and they replace the software ones
  (`goal`, `behavior`, …). `check` only counts the topics you send.
  - **Round 1:** the depth card sized to the genre (a post needs a few rounds, not 25), the intent and reader cards,
    and one open card for the raw material. Later rounds follow the After column.
  - **Cards:** pull layers get open cards without `options`. Choose layers get options built from the author's
    material. Look-ups go to `--kind web` agents. Each card's `verify` is its layer's done-when test.
  - **Visuals:** the message tree (layer 3) and the move sequence with its joints (layers 5–6) are structural, so
    each gets a visual.
  - **Reviewer pre-mortem:** draft the text from the settled tree, then dispatch the cold reader registered as
    `--kind review`, with `reference/cold-reader.md` in place of `reviewer-agent.md`. Each finding becomes a card.
  - **Done:** the ledger's decisions, regrouped by layer, are the spec.
- **grilling or plain chat:** one question at a time, in layer order; show the spec as each layer settles.

## Common mistakes

| Mistake | Fix |
|---|---|
| Hook, voice or hashtags asked before the governing thought settles | follow the After column: the surface waits for the message |
| A topic as the governing thought ("onboarding") | a claim: "New engineers ramp up faster when their first week ships a fix than when it reads the wiki" |
| Candidate claims, stories or numbers that Claude made up, offered as options | pull the material first, then build the options from the author's words |
| "We usually…" accepted as material | ask for the last specific time |
| Grounds with a warrant this reader does not share | state the bridge, or pick grounds this reader already accepts |
| "And then" between two sections | find the but or therefore, or merge or cut the section |
| A stock image "for reach" | give it a role (hook, proof, model), or no image |
| The fold or a length limit quoted from memory | look it up; `reference/layers.md` has dated starting values |
| The software skeleton topics on a text deck | the nine layers are the skeleton |
| A failed retell patched sentence by sentence | reopen the layer the test names |

## Reference

`reference/layers.md` has the theory behind each layer (van Dijk & Kintsch, Minto, Toulmin, Labov, Daneš,
Loewenstein, Hyland, Barthes, Mayer, NN/g), the genre weighting, the sources of the pulling questions and dated
platform values. Read it when a layer is contested, when the user asks why, or when you diagnose a draft and need the
vocabulary.
