# Distiller — build spec (v3)

A pipeline that mines new books for passages worth keeping, attaches a **claim** to each,
pushes them to Readwise for morning judgment, materializes survivors as atomic claim notes
in Obsidian, and proposes **typed connections** between every claim and everything already
in the vault.

Readwise and Anthropic API details verified against live docs 2026-07-24. Don't improvise
endpoints or field names.

Two properties the whole design is built around:

- **Nothing is processed twice.** Adding a book to either source is a trigger; every job is
  re-runnable; identity is content-based, not name- or ID-based.
- **Nothing auto-written is ever lost by hand, and nothing hand-written is ever lost by a
  job.** Every file the pipeline touches has marker-delimited regions it owns.

Operated end-to-end from Obsidian via QuickAdd — see §2b for how, and for the one rule that
keeps the app responsive while it works.

---

## 0. Sources: registry vs. text store

- **Readwise is the registry.** Books there define scope. `GET /api/v2/books/?category=books`
  gives canonical `title`, `author`, `book_id`.
- **Google Drive is the text store.** `year-books/2026/` holds EPUBs and PDFs.

Either source is a valid trigger. The processable set is their union, gated on one thing:
**a book needs body text to be processed.**

| In Readwise | In Drive | State | What happens |
|---|---|---|---|
| ✓ | ✓ | `ready` | Full pipeline. |
| ✗ | ✓ | `ready` | Processed. Readwise creates the book record implicitly on first highlight push — v2 has no book-create endpoint and doesn't need one. |
| ✓ | ✗ | `awaiting_text` | Held. Reported at every run so it doesn't rot silently. |

### Your pre-existing Readwise highlights

Books already in Readwise from before this system — with highlights you made by hand — are a
fourth case, and they're the most valuable data you have on day one.

Do **not** re-mine them. If a book has your own highlights and no EPUB in Drive, leave it at
`awaiting_text`; if it has both, mine the EPUB normally — the distiller's picks and your old
picks coexist, distinguished by tag.

But **do** backfill them into the claim and link index. Every hand-made highlight you've ever
saved is by definition a keep — you selected it yourself, no model involved. That makes them:

- **Seed examples for the taste model.** A cold-start `taste.md` with 200 of your real
  historical highlights is worth more than a month of feedback.
- **Link targets from day one.** Without this the connection engine has an empty graph and
  suggests nothing useful for the first several weeks. With it, book #1 can connect to
  something you highlighted in 2023.

One-time `backfill` job: pull the full corpus via `GET /api/v2/export/` (paginate on
`nextPageCursor`), generate a claim for each highlight with Sonnet 5, embed, and load into
`claims.db`. Tag these `.JA-picks` retroactively so they're indistinguishable from approved
picks going forward — they *are* approved picks.

**Cost.** Highlights are short, so this is cheap: ~200 input and ~30 output tokens each. At
5,000 existing highlights on batched Sonnet 5 that's roughly **$2, once, forever**. On Haiku
4.5, under $1. Embeddings are local and free. This is not where money goes in this system.

Skim the generated claims before loading. These highlights were chosen under whatever
criteria you were using at the time, which may not be the criteria you want now.

### Reaching Drive

Install **Google Drive for Desktop**; the folder mounts as a local path and the integration
collapses to one config line:

```yaml
library_path: ~/Google Drive/My Drive/year-books/2026
```

No OAuth, no service account, no token refresh.

### Matching Drive files to Readwise books

Name files `Author - Title.epub`. Normalize both sides (lowercase, strip punctuation, drop
subtitle after `:`), fuzzy-match with `rapidfuzz` at threshold 90. Below threshold →
`state/unmatched.yaml` for a manual line. A silent mismatch poisons every cite key and claim
downstream and you won't catch it for weeks. Fail loud.

---

## 1. Incremental discovery — never process a book twice

### Identity is the content hash

Not the filename, not the Readwise `book_id`, not the mtime.

```python
book_uid = sha256(file_size + first_64KB + last_64KB)   # fast, ~stable for EPUBs
```

Why each alternative fails:

- **Filename** — you'll rename files. Renamed ≠ new.
- **mtime** — Drive for Desktop rewrites it on re-sync, on machine changes, on nothing at
  all. It will trigger phantom reprocessing.
- **`book_id`** — delete a book from Readwise and re-add it and you get a *new* ID for the
  same book. Content hash sees through this; `book_id` is stored as a mutable attribute
  pointing at the hash, never as the key.

`books` table is keyed on `book_uid`. Everything hangs off that.

### Discovery is a set difference, not a timestamp query

Tempting: `GET /api/v2/books/?updated__gt=<last_run>`. **Don't.** A book's `updated` field
bumps whenever any highlight in it changes — so the moment the distiller pushes highlights,
that book looks "new" again on the next run. Timestamp watermarks on the registry produce an
infinite reprocessing loop.

Instead, every run:

1. Inventory Drive → set of `book_uid`
2. Inventory Readwise registry → set of `book_id` → resolve to known `book_uid`s
3. `new = discovered − already_in_books_table`
4. Insert new rows at state `discovered`. Process only those.

Set difference against durable local state. No clocks, no drift, no double-counting.

### Books are a state machine, not a boolean

```
discovered → matched → chunked → scored → pushed → exhausted
                 ↓         ↓        ↓
            awaiting_text  failed  failed
```

Checkpoint at **chapter** granularity, not book. A 400-page book that dies on chapter 19
resumes at 19. Store `last_chapter_done` on the book row; `chunked`/`scored` are per-chapter
rows in `chapters`.

This matters more than it sounds: at your volume a single run may span hours, and a run that
can't resume is a run you'll be afraid to interrupt.

### Four independent layers of duplicate protection

Each catches what the others miss. Keep all four.

1. **`book_uid` set difference** — a book is never *discovered* twice.
2. **Chapter checkpoints** — a chapter is never *scored* twice, even across crashes.
3. **`highlight_url` upsert key** — `distiller://{book_uid}/{sha256(text)[:16]}`. Same URL
   with different text updates in place rather than creating.
4. **Readwise's own de-dupe** on `(title, author, text, source_url)`. Free, server-side,
   catches anything the first three let through.

What none of these catch: **near-duplicate passages** — a second edition, or an author
quoting themselves across two books. Exact hashing won't see it. That's caught downstream at
the claim layer, where the near-identical claim clusters at ≥0.92 and merges as additional
evidence rather than becoming a second note. Which is the correct outcome anyway.

### Run safety

- **Advisory lock.** SQLite `BEGIN IMMEDIATE` on a `runs` row, or a pidfile. At volume a
  02:00 job can still be running at 02:00 tomorrow; overlapping runs corrupt checkpoints.
- **`--dry-run`** on every subcommand, printing what *would* be processed. You're adding
  books continuously; you'll want this constantly.
- **`state/runs.jsonl`** — one line per run: discovered, processed, skipped, failed,
  token spend. Auditable, and the first thing you'll read when something looks wrong.

---

## 2. Operations — everything triggered from Obsidian

Every job has a QuickAdd command. Full details in §2b; this is the shape of the day.

| Trigger | Job | What it does |
|------|-----|--------------|
| QuickAdd, any time | `add-book` | Copy EPUB → Drive folder, register, create source stub. |
| launchd 02:00 *(or QuickAdd)* | `distill` | Discover new → chunk → prefilter → select + claim. Batched. |
| QuickAdd, morning | `push` | Drain queue → up to 100 `.AI-pick` highlights into Readwise. |
| *(human, Readwise)* | — | Daily Review: keep, discard, or correct the claim. |
| QuickAdd, after review | `promote` | Export diff → retag keepers `.JA-picks`, capture corrections. |
| chained | `link` | Embed new claims → candidates → typed classification. |
| chained | `materialize` | Write/merge claim notes and link blocks into the vault. |
| QuickAdd, whenever | `review-links` | Walk pending suggestions in a suggester modal. |
| launchd 23:00 | `learn` | Rebuild `taste.md` examples; recompute metrics. |
| QuickAdd, weekly | `deep-link` | Cross-cluster analogy pass (§4). |

`promote → link → materialize` chain into one QuickAdd command; they always run together and
splitting them just means forgetting the third.

**Only two jobs need a scheduler:** `distill` at 02:00, so the batch is ready when you wake,
and `learn` at 23:00. Use **launchd**, not cron — it survives wake-from-sleep, and a desktop
that sleeps overnight silently skips cron. Everything else is on-demand from Obsidian.

If you'd rather have nothing scheduled at all, drop both launchd jobs and trigger `distill`
from QuickAdd when you sit down. The batch takes hours either way; the only thing you lose is
having results waiting for you.

---

## 2b. The QuickAdd control layer

QuickAdd is the right control surface for this. It is the wrong execution engine, and the
distinction is what makes the design work.

### The one rule: QuickAdd orchestrates, Python executes

QuickAdd user scripts run on **Obsidian's main renderer thread**. Anything slow you run there
freezes the entire app — no typing, no scrolling, no other panes, spinning beachball. A
`distill` run over twelve books takes hours. If it runs inside a QuickAdd macro, Obsidian is
unusable for those hours.

Three more things force the same conclusion:

- **The Batch API is asynchronous.** You submit, then poll for up to 24 hours. A QuickAdd
  macro is a foreground action bound to a keystroke; it cannot stay open across that. Giving
  up batching to fit the UI model would double your API cost permanently.
- **Local embeddings.** `sentence-transformers` on MPS is Python. The JS equivalent
  (transformers.js on ONNX) works but is far slower, has no Metal acceleration, and would run
  on that same blocking thread.
- **EPUB and PDF parsing.** `ebooklib` and `pymupdf` are mature and fast. Doing this in
  Electron is possible and unpleasant.

So: **every QuickAdd macro is a thin trigger that shells out to the Python CLI and returns
immediately.** You get one place to operate everything from — which is the actual goal — and
Obsidian stays responsive.

### Launching without blocking

This is the single most important line of code in the Obsidian layer:

```js
const { spawn } = require("child_process");

const proc = spawn(PYTHON, [CLI, "distill"], {
  cwd: REPO,
  detached: true,
  stdio: "ignore",
});
proc.unref();                      // Obsidian can now quit; the job survives
new Notice("Distill started — watch _meta/status.md");
```

`detached: true` + `unref()` + `stdio: "ignore"`. **Never `execSync`.** Never `await` a
long job. If you find yourself wanting the macro to return the result, you want the status
note instead.

Reserve synchronous calls for jobs that finish in under two seconds — `cost`, `status`,
`--dry-run` estimates. Those are fine to await and show in a modal.

### Progress without IPC

Python writes `_meta/status.md` as it works. Obsidian re-renders an open note on file change,
so keeping that note in a side pane gives you a live progress view with no message passing,
no sockets, no polling code:

```markdown
# Distiller status
**Running:** distill · started 02:00 · 7 of 12 books
**Spend today:** $0.41 / $2.00
**Last error:** none
```

Same channel for failures. A job that dies writes the traceback there; you'll see it next
time you glance at the pane.

### The commands

Vault scripts live in `_scripts/`. Each is a QuickAdd **Macro** choice bound to a command.

| Command | Sync? | What it does |
|---|---|---|
| `Distiller: Add Book` | yes | File picker → copy EPUB into the Drive folder, prompt for title/author, register in `queue.db`, create the `02-Sources/` stub. |
| `Distiller: Estimate` | yes | `distill --dry-run`. Modal: books, tokens, projected cost vs. cap. |
| `Distiller: Distill` | **no** | Detached batch run. |
| `Distiller: Push` | **no** | Drain queue to Readwise, capped at 100. |
| `Distiller: Promote` | **no** | `promote → link → materialize`, chained. |
| `Distiller: Review Links` | yes | Suggester modal over pending suggestions. |
| `Distiller: Status` | yes | Render `runs.jsonl` + `spend.jsonl` into a dashboard note. |
| `Distiller: Cost` | yes | Month-to-date spend by job and model. |
| `Distiller: Backfill` | **no** | One-time legacy highlight import. |

### `Add Book` — the one job that belongs natively in Obsidian

Everything else is a trigger. This one is genuinely interactive and QuickAdd is the best tool
for it:

```js
module.exports = async (params) => {
  const { quickAddApi: { inputPrompt, suggester }, app } = params;

  const title  = await inputPrompt("Title");
  const author = await inputPrompt("Author");
  // copy the staged EPUB into LIBRARY_PATH as `Author - Title.epub`
  // spawn: python cli register --title --author --path
  // create 02-Sources/{Author} — {Title}.md from a template
};
```

Naming the file at capture time is what makes the fuzzy matcher unnecessary for anything you
add this way — you're supplying the canonical author and title directly, so there's nothing
to guess at. Books you drop into Drive by hand still go through matching.

### `Review Links` — the payoff

The best argument for running this from Obsidian. You're already looking at the note; the
judgment belongs here rather than in a terminal:

```js
const pending = JSON.parse(execSync(`${PYTHON} ${CLI} links --pending --json`));

for (const link of pending) {
  const choice = await quickAddApi.suggester(
    ["✓ accept", "✗ reject", "↔ flip direction", "⤳ change predicate", "skip"],
    ["accept", "reject", "flip", "repredicate", "skip"]
  );
  // write verdict back via: cli links --set <id> <verdict>
}
```

`--pending --json` is fast and bounded, so `execSync` is acceptable here. Cap the batch at 20
per session — link review is more cognitively expensive than highlight review and doesn't
scale to 100.

Note the two verdicts beyond accept/reject: **flip** and **repredicate**. A link with the
right relation and wrong direction, or the right pair and wrong predicate, is a near-miss —
exactly the same category as a corrected claim, and exactly as valuable as training data.
Log all four verdicts distinctly.

### QuickAdd user script contract

```js
module.exports = async (params) => { /* ... */ };
```

`params` gives you `app`, `obsidian`, `variables`, and `quickAddApi` with `inputPrompt`,
`yesNoPrompt`, `suggester`, `checkboxPrompt`. Node's `require` is available in the renderer,
so `child_process`, `fs`, and `path` all work. Vault path via
`app.vault.adapter.basePath`. For any native HTTP, use Obsidian's `requestUrl` rather than
`fetch` — it bypasses CORS.

Put shared config (`PYTHON`, `CLI`, `REPO`, `LIBRARY_PATH`) in a single `_scripts/config.js`
that every macro imports. You will change those paths, and you don't want to hunt through
nine files.

### What stays in Python, permanently

`materialize` writes vault notes directly from Python — not Templater, not QuickAdd
templates. It must run headless from a scheduled `distill`, and it needs the marker-safe
merge logic from §4 that would be miserable to reimplement in a template language.

---

## 3. The claim

A claim is a **declarative proposition the passage is evidence for**. The passage is the
warrant; the claim is what it warrants. Not a topic, not a summary, not a label.

| Bad | Why | Good |
|---|---|---|
| "Neuroplasticity in adults" | noun phrase, no proposition | "Adult brains rewire in response to focused attention" |
| "Doidge on brain change" | about the source, not the world | "Attention, not repetition, drives cortical remapping" |
| "This passage discusses X" | meta-commentary | "X causes Y under condition Z" |

Enforced in `verify.py`: 5–14 words; contains a finite verb; no "this passage"/"the author";
filesystem-safe (strip `: / \ | # ^ [ ] "`); present tense, active voice where possible.

**Why it changes the review.** The morning question stops being *"is this interesting?"* —
vague, slow, exhausting at 100/day — and becomes *"does this passage prove this claim?"*
Binary and fast. That's what makes the volume sustainable.

**The third signal.** Favorite/discard misses the important middle case: good passage, wrong
claim. Rewrite the claim in the Readwise note during review; `promote` sees the note no
longer matches what was pushed and files it as a **claim correction** — hand-written
gold-standard training data. One correction teaches more than fifty discards: it shows the
shape of the right answer, not just the boundary of the wrong one.

### Claim deduplication

Embed each claim, cosine-compare against `state/claims.db`:

- **≥ 0.92** — same claim. Append passage as additional evidence to the existing note.
- **0.70 – 0.92** — candidate for a *typed link* (§4).
- **< 0.70** — unrelated by embedding; may still link via the entity channel (§5).

Embeddings run **locally**: `sentence-transformers` with `BAAI/bge-small-en-v1.5` on the MPS
backend. Comfortable in 16GB, free, no rate limit. Anthropic serves no embeddings endpoint
and a third-party one would be needless complexity here.

---

## 3b. Document profiles — a mixed corpus

Everything above assumes argumentative nonfiction. Your corpus isn't that, and the claim
model doesn't survive contact with all of it unchanged. Route by document type at ingest.

### Detection

Cheap structural heuristics first, one Haiku call only when they're ambiguous:

- DOI in the first page, or a `References`/`Bibliography` section → **paper**
- `Abstract` + `Methods` + `Results` headings → **paper**
- 40k+ words, chapter structure, single sustained argument, `Chapter 2: Literature Review`
  → **thesis**
- No section headings, dialogue markers, past-tense narrative → **fiction**
- Readwise `category` and the source folder are useful priors, not answers

Five profiles, each a YAML file with its own prompt, criteria weights, extraction schema, and
target note type. Config, not code — you'll tune these for months.

### Evidence tiers — the most important addition on this page

Every claim carries an `evidence_tier`. Without it, the link graph is actively misleading.

| Tier | Source | Corroboration weight |
|---|---|---|
| 1 | systematic review, meta-analysis | 1.0 |
| 2 | primary empirical study | 0.8 |
| 3 | theoretical / argumentative scholarship | 0.5 |
| 4 | trade nonfiction, long-form journalism | 0.3 |
| 5 | fiction, memoir, opinion | — (excluded, see below) |

**Here is the failure this prevents, and it will otherwise happen constantly at your volume.**
Twelve pop-science books all cite the same 2004 study. Un-tiered, your graph reports *twelve
independent corroborations* of a claim that rests on a single n=23 experiment. That's not a
minor inaccuracy — it's a confidence signal pointing exactly the wrong direction, and it gets
worse the more you read, because popular books cluster on the same small set of famous
findings.

So corroboration strength is **weighted by tier, and capped by the strongest single source**.
Three tier-4 books never outweigh one tier-1 review. A claim's confidence is driven by its
best evidence, not its most abundant.

Related heuristic worth building: when a tier-4 claim closely matches a tier-1/2 claim you
already hold, suggest `#cites` rather than `#corroborates`. Laundered citations are the most
common way a personal knowledge base becomes confidently wrong.

### Papers — the easiest case, and better than books

Papers state their own claims. Don't generate one — **extract it**, in the authors' framing.
Then capture what books can't give you:

```yaml
claim: "<the paper's own stated finding>"
evidence_tier: 2
design: RCT | cohort | case-control | qualitative | simulation | review
n: 148
effect: "d = 0.42, 95% CI [0.19, 0.65]"
replication: original | replication | failed-replication
doi: 10.1234/...
```

That metadata is what makes the graph trustworthy. A claim with `n: 12, replication: failed`
sitting next to the same claim with `n: 4,200, design: meta-analysis` is a tension you want
to see, and only structured fields will surface it.

Papers also don't need chapter checkpointing — they're short enough to score in one call.

### Theses — mine selectively or you corrupt the graph

Two specific traps:

**The literature review is other people's work.** Extracting claims from chapter 2 of a
thesis produces secondhand assertions attributed to the thesis author. That is a genuine
corruption of provenance and it compounds silently. Section-aware chunking: skip lit review
for extraction entirely, or tag anything from it `#secondhand` with the tier of the *original*
source, not the thesis.

**A thesis is by definition one sustained argument** — precisely the §4b low-fidelity case.
Expect nearly every thesis to land on the "read whole" list. That's correct, not a bug.
Distill them for navigation; read the ones that matter properly.

### Fiction — a different artifact, not a tuned prompt

The claim model doesn't degrade gracefully here, it inverts. Forcing a novel through it
produces one of two failures:

- **Theme labels** — "Obsession destroys the obsessed." Generic, interchangeable across a
  thousand novels, and worse than useless because it *looks* like knowledge.
- **Plot summary as proposition** — "Ahab pursues the whale." Not a claim about the world.

For fiction the passage **is** the artifact; it isn't evidence for anything. So the schema
changes rather than the prompt:

```yaml
passage: "<verbatim>"
note: "<what makes this worth keeping>"     # replaces `claim`
kind: formulation | craft | image | turn
evidence_tier: 5
```

These land in `04-Passages/`, link only to each other and to your own notes, and **never
enter the evidence graph**. A novel corroborating a meta-analysis is a category error that
would quietly degrade every confidence score in the system.

The `formulation` criterion from §6 already does most of the work here — an idea expressed
better than you'd find it anywhere else is exactly what fiction offers a commonplace book.
Given you're writing [[The Whispering Archive]], `craft` is likely the tier you'll actually
mine: how a sentence does its work.

**Worth saying plainly:** fiction resists distillation harder than anything else in your
corpus. A novel's value is largely the experience of reading it in sequence, and a
distilled novel is a book of quotes — a legitimate artifact, but not the novel. I'd keep
fiction in the pipeline for the commonplace-book value and set expectations there, rather
than counting distilled novels toward "books read."

### One graph or two

Tiers 1–4 share the evidence graph. Tier 5 sits beside it with its own linking. The
predicates in §4 assume propositions that can be true or false; `#contradicts` between two
novels means nothing, and letting it exist pollutes every query you'd want to run.

---

## 4. The connection engine

The part that turns a pile of good quotes into something that thinks.

### Predicates — a closed set of six

Six, mutually exclusive, directed. Resist growing this list. A twelve-predicate taxonomy
gets applied inconsistently by the model and ignored by you within a month.

| Predicate | Means | Inverse (written on the other note) |
|---|---|---|
| `#corroborates` | independent support, same conclusion, different source | `#corroborated-by` |
| `#contradicts` | asserts the opposite | `#contradicted-by` |
| `#qualifies` | true only under conditions the other omits | `#qualified-by` |
| `#expands` | same claim, adds mechanism or detail | `#expanded-by` |
| `#exemplifies` | concrete instance of an abstract claim | `#exemplified-by` |
| `#responds-to` | later source explicitly engaging the earlier | `#answered-by` |

**"Proves" is not a predicate — it's a strength.** This is the one design call worth
defending: `proves` and `corroborates` describe the same *relation* at different
*confidences*. Making them separate tags guarantees the model will confuse them and your
graph will be noise. Instead every link carries `strength: 0.0–1.0`, and "proves" is
`#corroborates` at ≥0.85. One axis for kind, one for force. Query on both.

Same reasoning retires "agree" (= `#corroborates`) and "disagree" (= `#contradicts`).

`#qualifies` is the most underrated of the six and the one to watch. Most real intellectual
progress is qualification, not contradiction — and it's the link type that will most often
reveal that two books you thought agreed actually don't.

### Directionality

Links are directed and written on both notes with inverse phrasing, so each note reads
correctly on its own and Dataview queries work from either end:

```
In A:  [[B]] #qualifies      (A qualifies B)
In B:  [[A]] #qualified-by
```

### Candidate generation — the scaling problem

Naive is O(n²): 5,000 claims × 100 new/day = 500,000 LLM comparisons daily. Absurd. So:
**retrieve, then classify.**

1. Embed the new claim (already done for dedup)
2. ANN search `claims.db` → top-20 nearest
3. Keep the 0.70–0.92 band (above = dedup, below = unrelated *by this channel*)
4. One batched Haiku call per new claim classifying all ~5–15 candidates at once

Input is two claim sentences plus their passages — tiny. Haiku 4.5 batched at $0.50/M in.
Call it $2–4/month at your volume.

### The second channel — because embeddings miss the best links

Nearest-neighbor retrieval systematically finds the *obvious* connections and systematically
misses the valuable ones. Two claims that contradict each other are often not lexically
similar. Cross-domain analogies — the single highest-value connection type — are by
definition far apart in embedding space. A system built on cosine similarity alone will
quietly hand you a graph of things you already knew were related.

Two additions fix this:

**Entity channel.** Extract named entities and key concepts per claim; index them; generate
candidates on shared entities *regardless of embedding distance*. Catches Merzenich turning
up in a neuroscience book and a pedagogy book, where the claims share no vocabulary.

**Weekly deep pass (`deep-link`).** Sunday 03:00. Sample claim pairs from *distant* clusters
and ask Opus 4.8 for structural analogy — same shape of argument, different domain. Low
volume (a few hundred pairs), high value, and it's the only part of the system that can find
a connection neither channel was looking for. Budget a few dollars a week.

**Contradictions get a lower threshold than corroborations.** Asymmetric on purpose: a false
positive contradiction costs you five seconds to dismiss; a missed one costs you a wrong
belief you keep citing.

### Linking against your own notes, not just claims

Index everything in the vault — `01-Claims/`, `02-Sources/`, and `03-Notes/` (your own
writing) — into the same embedding store. A claim arriving today can link to something you
wrote six months ago. That's the actual payoff of building a fresh vault around this.

Your own notes are longer than claims, so chunk them by section and embed per-chunk, storing
`(file_path, heading, chunk_idx)`. Links point at the heading anchor, not the whole file.

### Suggestions are not links

The failure mode that kills this feature: fifteen suggestions per claim, half of them junk,
and within a week you stop reading them. Design against it:

- **Precision over recall.** Cap at **5 suggestions per claim.** Threshold hard.
- Suggestions land in `## Suggested`, separate from `## Related` (confirmed). You promote
  them — moving the line is the acceptance.
- **Track link acceptance rate** in `metrics.jsonl`. Same feedback loop as the taste model:
  accepted links become few-shot examples in the classifier prompt, rejected ones become
  negatives. The engine should get quieter and better over months.

### One judgment per surface

Link review does **not** go into Daily Review. Morning is for judging passage↔claim, 100
times, fast. Links get reviewed in Obsidian, asynchronously, whenever you're actually
thinking about that claim. Mixing two judgment types into one queue degrades both.

### Re-linking is incremental and mutates old notes

Claim #4,000 may link to claim #12 from four months ago — so #12's note must be updated.
`materialize` therefore *merges* into existing notes and must never clobber your writing.
Marker-delimited regions, same pattern as `taste.md`:

```markdown
## Related
<!-- distiller:links:start -->
[[Passive exposure does not remap cortex]] #contradicts (0.81)
<!-- distiller:links:end -->

## Suggested
<!-- distiller:suggested:start -->
[[Deliberate practice requires immediate feedback]] #corroborates (0.74)
<!-- distiller:suggested:end -->

## My notes
Anything you write here is never touched.
```

The job reads, replaces only between markers, writes. Anything outside is inviolable. Get
this right before running `materialize` on a vault you care about.

---

## 4b. Intra-book linking — reconstructing the argument

Distillation's real cost isn't losing sentences, it's losing the **through-line**: chapter 9
lands because chapter 3 set it up, and a pile of isolated highlights destroys that. This
section recovers most of it.

Intra-book linking is a genuinely different problem from §4, in four ways that all make it
easier:

1. **Order carries meaning.** Chapter 3 precedes chapter 9; the author built one on the
   other. Between two books there is no such sequence.
2. **One authorial intent.** A contradiction across two books is disagreement. A
   contradiction across two chapters of one book is development, qualification, or genuine
   incoherence — very different, and far more interesting.
3. **The candidate space is tiny.** A book yields ~20 claims — 190 pairs. **You can afford
   exhaustive pairwise comparison.** No ANN retrieval, no thresholds, no candidate
   generation. Which means you don't lose the non-obvious connections the way embedding
   retrieval inevitably does across 15,000 claims.
4. **You already have the context.** When scoring chapter 9, chapters 1–8 have already been
   distilled and are sitting in `queue.db`.

### Two mechanisms, both cheap, both needed

**Streaming context — improves selection.** When scoring chapter *n*, pass the claims already
extracted from chapters 1..*n*−1 in the prompt:

```
<book_so_far>
  ch3: Attention, not repetition, drives cortical remapping
  ch5: Critical periods close through inhibition, not capacity loss
  ...
</book_so_far>
```

Twenty claims is ~300 tokens — mark it `cache_control` and it costs essentially nothing. Two
payoffs: the model stops re-picking passages that restate an existing claim, and it can
recognize when a passage is the **payoff** for something set up earlier, which is exactly the
kind of passage a chapter-blind scorer undervalues.

Add to the return schema:

```json
{"text": "...", "claim": "...",
 "builds_on": [{"chapter": 3, "predicate": "pays-off", "confidence": 0.82}]}
```

**Post-pass — produces the structure.** Once the last chapter is scored, one call over the
book's full claim list, exhaustive pairwise. Input is ~20 short sentences; on batched Haiku
this is a fraction of a cent per book. At 3,650 books the entire feature costs under $10.

### Intra-book predicates

A separate, ordered set. Don't reuse §4's — the semantics genuinely differ.

| Predicate | Means |
|---|---|
| `#builds-on` | the later claim depends on the earlier |
| `#pays-off` | earlier set it up, later delivers |
| `#qualifies-own` | author narrows their own earlier claim |
| `#reverses` | author changes position across the book |
| `#instantiates` | abstract principle earlier, concrete case later |
| `#recurs` | the same claim, restated |

### `#recurs` is the thesis detector

The most valuable of the six, and nearly free. **A claim the author returns to in four
separate chapters is the book's thesis** — not because anyone declared it, but because that's
what returning to something means. Detecting recurrence hands you the spine of the argument,
which is precisely the thing distillation normally destroys.

Merge recurrences into one claim note with `recurrence: 4` and all four passages as evidence.
Sort a book's claims by recurrence and you have its argument in priority order.

### The book argument note

`02-Sources/{book}.md` stops being a list of highlights and becomes a reconstruction:

```markdown
---
thesis: "Attention, not repetition, drives cortical remapping"
recurrence: 4
claims: 19
internal_tension: 1
distillation_fidelity: 0.62
---

# Doidge — The Brain That Changes Itself

## Thesis
[[Attention, not repetition, drives cortical remapping]] · ch. 3, 5, 9, 11

## Argument
1. [[Critical periods close through inhibition, not capacity loss]] — ch. 5
   └─ #builds-on → [[Attention, not repetition, drives cortical remapping]] (ch. 3)
2. [[Stroke recovery requires constraint of the working limb]] — ch. 9
   └─ #pays-off → ch. 3
   └─ #instantiates → ch. 5

## Internal tension
[[Passive exposure produces measurable remapping]] (ch. 11)
  ↔ #reverses [[Attention, not repetition...]] (ch. 3) — **needs reading**
```

### Internal tension means "read this properly" — not "the author is wrong"

When chapter 11 contradicts chapter 3, there are three possible causes and **the system
cannot tell them apart**:

- the author developed their thinking mid-book (interesting, real)
- your distillation picked two passages that misrepresent the argument (a pipeline failure)
- the book is genuinely inconsistent (rare, worth knowing)

So never resolve it. Flag `#tension-internal` and surface it. This is a signal to go read
those two chapters properly, and it's a feature, not a caveat.

Which gives you the best thing in this section: **the system can generate its own
"read whole" list.** Compute a `distillation_fidelity` score per book from the density of the
dependency graph, the count of internal tensions, and the ratio of `#builds-on` links to
standalone claims. A book that's mostly independent evidence distills cleanly and scores
high. A book that's one sustained argument produces a dense chain and scores low — and that
low score is the system telling you it couldn't compress this one, so read it yourself.

Query the vault for `distillation_fidelity < 0.5` and you have the short list of books worth
your actual reading hours. At 3,650 books that list might be 200 — and knowing *which* 200
is worth more than the other 3,450 combined.

### Review policy: auto-accept, unlike §4

Intra-book links are much higher precision than cross-book ones — shared authorial context,
exhaustive comparison rather than retrieval, and a candidate pool of 190 instead of 15,000.
So **auto-accept above 0.75 and don't spend review budget on them.** Route only
`#reverses` and `#tension-internal` to `Review Links`.

This matters: if intra-book links went through the same five-suggestion cap as §4, a single
book would consume your entire daily link-review budget and crowd out the cross-book
connections, which are the ones that actually need your judgment.

---

## 4c. Backfill and reindex — linking the whole corpus

§4 and §4b describe what happens to a claim *when it arrives*. This section is about
everything that arrived before: claims already in `01-Claims/`, highlights already in
Readwise, and notes already in your vault. Without it the graph only ever knows about the
last book you processed.

### Everything linkable is a node

One table, one embedding space, three kinds:

| kind | origin | text is | Where it comes from |
|---|---|---|---|
| `claim` | `distiller` | a proposition | the pipeline |
| `claim` | `readwise_legacy` | a proposition | claim generated for a pre-existing highlight |
| `passage` | `distiller` | a fiction passage | §3b fiction profile |
| `note_chunk` | `vault` | your own prose | a section of a note you wrote |

`links` references `nodes`, not `claims`. That one indirection is what lets a claim from
tonight's book connect to a paragraph you wrote in 2023.

### The three backfill sources

**1. Claims already in `01-Claims/`.** If notes exist that the current `claims` table doesn't
know about — hand-written claim notes, or notes from a run before a schema change — parse
the frontmatter `claim:` field and register them as nodes. Match on `note_path` so you never
double-register.

**2. Highlights already in Readwise.** Your hand-made highlights, going back years. Pull via
`GET /api/v2/export/`, generate a claim for each, register as
`kind=claim, origin=readwise_legacy`. Every one of these is by definition a keep — you chose
it yourself — so tag them `.JA-picks` and weight them accordingly in `taste.md`.

Set `evidence_tier` from the book's category where you can infer it, and default to `trade`
where you can't. Don't let an unknown tier default to something authoritative.

**3. Notes already in Obsidian.** Walk every path in `config.paths.index_paths` — a list, so
you can index the new vault *and* point it read-only at your existing one. Chunk by heading,
embed per chunk, store `path#heading@idx` as `source_ref`.

Chunking matters here: a 3,000-word essay embedded as one vector matches nothing well. Split
at H2/H3, cap at ~300 words, and carry the heading into the embedded text so a chunk knows
what section it belongs to.

`content_hash` on every node means re-running the indexer skips unchanged notes entirely. You
can run it nightly for pennies of local compute.

### `#bears-on` — the link that actually changes your work

Claim → `note_chunk` needs its own predicate, because the §4 vocabulary doesn't fit. A claim
doesn't "corroborate" a draft; it's *relevant to* it.

```
#bears-on      claim → note_chunk   this claim is evidence for something you're writing
#complicates   claim → note_chunk   this claim cuts against something you've written
```

`#complicates` is the more valuable of the two by a wide margin. A new claim that
**contradicts a draft you're working on** is the single most actionable thing this system can
surface — and the thing you're least likely to find on your own, because you don't reread
your drafts looking for reasons they're wrong.

Given how many live threads you're running, these should **bypass the five-suggestion cap and
surface immediately** rather than queueing with archival links. Route them somewhere you'll
see them — a `_meta/bears-on.md` note, or straight into the affected note's `## Suggested`
block. They're actionable, not archival, and they go stale.

### The links table is the memo

This is what makes corpus-wide sweeps affordable rather than quadratic.

**A row in `links` — any status, including `rejected` and `none` — means that pair has been
judged.** Never re-classify it. Candidate generation ends with an anti-join against `links`,
so a sweep over 15,000 nodes after the first one costs almost nothing: the pairs are already
decided, and only genuinely new adjacencies get an API call.

Write a `status='none'` row for pairs the classifier looked at and found unrelated. Storing
the negative is the whole point — without it you re-ask the same question forever.

### Three sweep modes

```
distiller sweep --incremental        # today's new nodes vs everything  (nightly)
distiller sweep --backfill           # everything vs everything, memo-skipped  (once)
distiller sweep --reindex --since <prompt_version>   # after a prompt or threshold change
```

`--reindex` is the one you'll want and won't anticipate. When you change the link prompt, add
the entity channel, or lower the contradiction threshold, previously-rejected pairs deserve a
second look. Scope it by `links.judged_at` or the `sweep_id` that produced them, and clear
only `status='none'` rows — never re-ask about links you personally rejected.

### Throttle the first sweep or you'll drown

A full backfill over several thousand legacy highlights will produce hundreds of suggestions
in one night. Dumped into review, that queue is unreviewable, and you'll abandon the feature
in week one — which is the failure mode from §4, arriving all at once instead of gradually.

So the first sweep writes `status='queued'`, not `'suggested'`, and a nightly job promotes at
most `review.link_queue_drip` per day (start at 20) into the review queue, highest strength
first. The backlog drains over weeks at a rate you can actually think about.

`#complicates` links skip the queue. They're the exception worth interrupting for.

### Cost

The one-time backfill is small and worth being specific about, since it looks alarming:

| Step | Cost |
|---|---|
| Claim generation, ~5,000 legacy highlights | ~$2 batched |
| Embedding all nodes (local, MPS) | $0 |
| Vault note chunking and indexing | $0 |
| First full sweep, ~50k candidate pairs after banding | $3–5 batched Haiku |
| Every subsequent sweep | cents — the memo absorbs it |

Under $10, once. The expensive part isn't the tokens, it's the review queue — which is
exactly what the drip throttle protects.

### Dedup across origins

A hand-highlight from Book X and a pipeline passage from the same book can be the same text.
Two existing mechanisms already catch this; make sure both are wired for legacy nodes too:
exact `content_hash` on the node, and claim-level dedup at `claim_dedup` similarity. When
they merge, keep the **earlier** node and increment `evidence_count` — your 2023 highlight
predates the pipeline and should own the claim.

---

## 5. Models

| Model | Input | Output | Batch in | Batch out |
|---|---|---|---|---|
| Claude Sonnet 5 | $2 (→$3 after Aug 31 2026) | $10 (→$15) | $1 | $5 |
| Claude Haiku 4.5 | $1 | $5 | $0.50 | $2.50 |
| Claude Opus 4.8 | $5 | $25 | $2.50 | $12.50 |

- **Haiku 4.5** — chapter prefilter (drops ~70%: front matter, transitions, recaps) and link
  classification.
- **Sonnet 5** — selects the passage *and* writes the claim in one call. Splitting them would
  double input cost (the chapter is the expensive part) and sever the claim from the
  reasoning that chose the passage.
- **Opus 4.8** — weekly `deep-link` analogy pass and the weekly taste-model rewrite. Low
  volume, high reasoning.

Levers, stacking: **Batch API** halves everything and every scheduled job here is
asynchronous — always batch. **Prompt caching** bills reads at 0.1x, and `taste.md` is
identical across every chapter of every book in a run — mark it `cache_control`.

Total at 1,000 books/year including claims, links, and the weekly deep pass: **$150–200/year.**
Model cost is not your constraint.

---

## 6. API contracts (verified)

### 6.1 Create — `POST https://readwise.io/api/v2/highlights/`

Header `Authorization: Token <READWISE_TOKEN>`. Body `{"highlights": [...]}`.

| Field | Type | Notes |
|---|---|---|
| `text` | string | Verbatim passage. **Max 8191 chars.** Required. |
| `title` | string | Max 511. Canonical title from registry. |
| `author` | string | Max 1024. |
| `note` | string | Claim + cite + tag. Max 8191. |
| `location` | integer | Sort order within book. |
| `location_type` | string | `page`, `location`, `none`, `order`, `offset`, `time_offset` |
| `category` | string | `books` |
| `source_type` | string | `distiller` (3–64 chars, no spaces) |
| `highlight_url` | string | Stable synthetic ID. Max 4095. |
| `highlighted_at` | string | ISO 8601. |

Note payload — claim leads, it's what you read first in review:

```
**Claim:** Adult brains rewire in response to focused attention
<cite>Doidge, The Brain That Changes Itself, 214</cite>
.AI-pick
```

Response `200`; each book object carries `modified_highlights` — the IDs created or updated.
Capture them; the tag endpoints need them.

### 6.2 Tags

Inline `.tagname` in a note works on create, **but the docs warn inline tagging won't
recreate a tag after deletion.** Promotion deletes `.AI-pick`, so use inline only on create
and the dedicated endpoints after:

```
POST   /api/v2/highlights/<id>/tags/      {"name": "JA-picks"}   → 200
DELETE /api/v2/highlights/<id>/tags/<tag_id>                     → 204
GET    /api/v2/highlights/<id>/tags                              → list w/ ids
```

Write `.AI-pick` in Readwise; it renders `#AI-pick` in Obsidian. Don't write the `#`.

### 6.3 Export — `GET https://readwise.io/api/v2/export/`

Params `updatedAfter` (ISO 8601), `pageCursor`, `ids`, `includeDeleted`. Paginate on
`nextPageCursor` until null. Per highlight:

```json
{
  "id": 456, "text": "...", "note": "**Claim:** ...", "location": 1,
  "tags": [], "is_favorite": false, "is_discard": false,
  "readwise_url": "https://readwise.io/open/456"
}
```

`is_favorite` → keep. `is_discard` → reject. `note` changed → claim correction.

Here `updatedAfter` **is** the right watermark — you want everything touched since the last
promote, and re-seeing an already-promoted highlight is harmless (the tag swap is idempotent).

### 6.4 Daily Review

```
GET  /api/v2/review/           → { review_id, review_url, highlights: [...] }
POST /api/v2/review/complete/  → marks complete
```

Confirm in settings that Daily Review goes to 100/day — the email digest caps lower than the
web app. If not, review at `review_url` in the browser.

### 6.5 Rate limits

Base **240 req/min** per token. `Highlight LIST` and `Book LIST` **20 req/min** — throttle
registry inventory and export. On `429` read `Retry-After` (seconds) and back off. Implement
once, in `client.py`.

---

## 7. The taste model

`taste.md` — hand-written above the marker, machine-appended below.

```markdown
# Standing directives
<!-- HAND-WRITTEN. The pipeline never edits above this line. -->
## What I'm reading for
## What makes a good claim
## Never surface

<!-- AUTO-GENERATED BELOW — rebuilt nightly by `learn`. Do not hand-edit. -->
# Learned examples
## Corrected claims (n=18)      ← highest weight, all of them, never truncated
## Kept (n=240)                 ← 20 sampled, stratified by domain
## Discarded (n=1,110)          ← 20 sampled, weighted toward near-misses
## Accepted links (n=64)        ← few-shot for the link classifier
## Rejected links (n=190)
```

Sample discards toward **near-misses** — a passage scored 0.9 that you threw out teaches far
more than one scored 0.76. That's where the model's map of you is wrong.

Keep in git. The diff history is a readable record of how your taste drifted.

Metrics in `state/metrics.jsonl`, one line per day:

- **precision@100** — of 100 reviewed, how many kept. Should climb; plateau below ~40% means
  the rubric weights need work, not more examples.
- **claim correction rate** — share of keepers whose claim you rewrote. Tells you whether the
  system understands what you read *for*, not just what's quotable. Should fall faster than
  precision rises.
- **link acceptance rate** — suggestions promoted to `## Related`. Below ~30% means tighten
  thresholds, not add candidates.

---

## 8. The Obsidian vault

```
vault/
├── 00-Inbox/      ← Readwise plugin writes here, one file per book
├── 01-Claims/     ← one atomic note per claim  ← the knowledge base
├── 02-Sources/    ← one note per book, links to its claims
├── 03-Notes/      ← your own writing (indexed for linking)
└── _meta/taste.md ← symlinked from the repo
```

### Claim note

```markdown
---
claim: "Adult brains rewire in response to focused attention"
evidence_count: 3
first_seen: 2026-07-24
sources: ["Doidge — The Brain That Changes Itself", "Merzenich — Soft-Wired"]
tags: [JA-picks, neuroplasticity]
---

# Adult brains rewire in response to focused attention

## Evidence
<!-- distiller:evidence:start -->
> {passage}
> — <cite>Doidge, The Brain That Changes Itself, 214</cite>
<!-- distiller:evidence:end -->

## Related
<!-- distiller:links:start -->
<!-- distiller:links:end -->

## Suggested
<!-- distiller:suggested:start -->
<!-- distiller:suggested:end -->

## My notes
```

Filename is the sanitized claim. Multiple books converge on one note. After a few hundred
books, `evidence_count` sorted descending is a map of what your reading actually established
— and a claim carrying heavy weight in your thinking on a single source is worth knowing about.

### Obsidian Sync — the one rule

**The iMac is the only machine running the Readwise plugin and the cron jobs.** On every
other device, plugin off or not installed. Obsidian Sync propagates the vault; the plugin
writes into it. Two devices doing both produces duplicate files and conflict copies that are
miserable to untangle once they've compounded for a week. The desktop is right anyway —
always plugged in, always awake.

### Readwise plugin config

Sync **only** highlights tagged `JA-picks`, or unreviewed `.AI-pick` material accumulates and
the filtering premise leaks.

---

## 9. Repo layout

```
distiller/
├── CLAUDE.md
├── config.yaml            ← paths, weights, caps, model IDs, thresholds, predicates
├── taste.md
├── src/
│   ├── discover.py        ← Drive + registry inventory, book_uid, set difference
│   ├── registry.py        ← Readwise books → scope
│   ├── ingest/{base,drive,match}.py
│   ├── chunk.py           ← paragraph split, chapter + location metadata
│   ├── score.py           ← Haiku prefilter → Sonnet 5 select+claim, batched + cached
│   ├── verify.py          ← verbatim substring + claim-is-declarative checks
│   ├── claims.py          ← embed, dedup, cluster
│   ├── link.py            ← candidates (ANN + entity), typed classification
│   ├── deep_link.py       ← weekly cross-cluster analogy pass
│   ├── push.py            ← v2/highlights/, queue drain, daily cap
│   ├── promote.py         ← export diff → tag swap + claim-correction capture
│   ├── materialize.py     ← marker-safe merge into vault notes
│   ├── learn.py           ← rebuild taste.md, recompute metrics
│   └── client.py          ← HTTP w/ 429 Retry-After + backoff
├── state/
│   ├── queue.db           ← books, chapters, passages, claims, links, judgments
│   ├── claims.db          ← claim + note-chunk embeddings
│   ├── entities.db        ← entity → claim inverted index
│   ├── unmatched.yaml
│   ├── runs.jsonl
│   ├── spend.jsonl
│   └── metrics.jsonl
└── tests/fixtures/        ← one real chapter, checked in, for offline iteration
```

And inside the vault:

```
vault/
└── _scripts/
    ├── config.js          ← PYTHON, CLI, REPO, LIBRARY_PATH — imported by all
    ├── addBook.js
    ├── estimate.js
    ├── run.js             ← generic detached launcher: run.js("distill")
    ├── reviewLinks.js
    └── status.js
```

`run.js` takes the subcommand as an argument, so `Distill`, `Push`, `Promote`, and `Backfill`
are all one script with different QuickAdd bindings. Four macros, one file to debug.

### The CLI contract

Every Python subcommand must satisfy these, or the Obsidian layer gets ugly:

- `--json` on anything Obsidian reads back (`links --pending`, `cost`, `status`)
- `--dry-run` on anything that spends money
- exit `0` success, `1` handled failure, `2` config error — the macro branches on this
- **all human-readable progress goes to `_meta/status.md`, not stdout.** A detached process's
  stdout goes nowhere; if you debug by printing, you'll be debugging blind.

Core tables:

```sql
books(book_uid PK, book_id, title, author, path, state, last_chapter_done, discovered_at)
chapters(book_uid, idx, state, scored_at, PRIMARY KEY(book_uid, idx))
passages(highlight_url PK, book_uid, chapter_idx, text, claim, location, score,
         criterion, pushed_at, readwise_id, judged_at, verdict, corrected_claim)
books(book_uid PK, book_id, title, author, path, doc_type, evidence_tier, state,
      last_chapter_done, discovered_at)
chapters(book_uid, idx, section_kind, state, scored_at, PRIMARY KEY(book_uid, idx))
passages(highlight_url PK, book_uid, chapter_idx, text, claim, location, score,
         criterion, pushed_at, readwise_id, judged_at, verdict, corrected_claim)
claims(claim_id PK, text, embedding, note_path, doc_type, evidence_tier, secondhand,
       evidence_count, recurrence, first_seen)
links(src_claim_id, dst_claim_id, scope, predicate, strength, status,
      PRIMARY KEY(src_claim_id, dst_claim_id))
papers(claim_id PK, design, n, effect, replication, doi)
```

`chapters.section_kind` is what lets you skip a thesis's literature review. Set it during
chunking, not later.

`links.status ∈ {suggested, accepted, rejected, flipped, repredicated}` — that column is the
whole feedback loop.

`links.scope ∈ {intra, inter}` — separate predicate vocabularies (§4b vs §4), separate review
policies, separate display sections. One table, but never mix the two when querying.

---

## 9b. Production engineering

The parts that decide whether this survives month three.

### Force the schema — never parse free JSON

The single most common failure mode in LLM pipelines is a model returning almost-valid JSON:
a trailing comma, a markdown fence, a chatty preamble. At 3,650 books you will hit every
variant. Regex-repairing model output is a losing game.

**Use tool use to force the schema.** Define the extraction as a tool and require it:

```python
tools = [{
    "name": "record_passages",
    "description": "Record the selected passages from this chapter.",
    "input_schema": {
        "type": "object",
        "properties": {
            "passages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text":      {"type": "string"},
                        "claim":     {"type": "string"},
                        "location":  {"type": "integer"},
                        "score":     {"type": "number"},
                        "criterion": {"type": "string",
                                      "enum": ["argument","evidence","formulation","reversal"]},
                        "builds_on": {"type": "array", "items": {...}},
                    },
                    "required": ["text", "claim", "location", "score", "criterion"],
                },
            }
        },
        "required": ["passages"],
    },
}]

resp = client.messages.create(
    model=MODEL, max_tokens=4096, tools=tools,
    tool_choice={"type": "tool", "name": "record_passages"},
    system=[...], messages=[...],
)
data = next(b.input for b in resp.content if b.type == "tool_use")
```

`tool_choice` forcing the tool means the model cannot return prose, cannot fence the output,
and cannot omit a required field. Enums are enforced. This removes an entire class of bug for
about 500 extra system-prompt tokens.

Empty result: an empty `passages` array, not a refusal to call the tool.

### Batch API mechanics

```python
batch = client.messages.batches.create(requests=[
    Request(custom_id=f"{book_uid}:{chapter_idx}",
            params=MessageCreateParamsNonStreaming(...))
    for chapter in pending
])
# persist batch.id against those chapter rows IMMEDIATELY, before anything else can fail
```

Then poll `client.messages.batches.retrieve(id)` every 30–60s until
`processing_status == "ended"`, and stream results with `client.messages.batches.results(id)`.

Five things that will bite you:

1. **Results are not in request order.** Match on `custom_id`. Make it
   `{book_uid}:{chapter_idx}` so a result is self-locating with no lookup table.
2. **Per-request failures are inline**, each with `result.type` of `succeeded`, `errored`,
   `canceled`, or `expired`. A batch "ending" does not mean everything worked — walk every
   line and branch on type.
3. **Batches expire 24 hours after creation.** Anything unfinished comes back `expired` and
   must be resubmitted. Your poller has to handle a batch that ends with 40 expired requests.
4. **Persist `batch.id` before doing anything else.** If the process dies between submitting
   and recording the ID, you've paid for work you can never collect. This is the one
   unrecoverable failure in the whole system.
5. **Chunk submissions** to ~1,000 requests. Smaller batches complete faster, fail smaller,
   and are far easier to reason about when something goes wrong.

Batch state lives in a table, not memory:

```sql
batches(batch_id PK, kind, submitted_at, status, n_requests, collected_at)
```

`distill` becomes two independent jobs — `submit` and `collect` — and `collect` is safe to
run at any time. That separation is what makes the pipeline crash-tolerant.

### Prompt versioning

Every passage row stores `prompt_version`. Non-negotiable, and easy to skip until it's too
late to add.

When you change the selector prompt, claims produced before and after are not comparable.
Without this field your precision metric silently mixes two populations, and you'll spend a
weekend chasing a quality regression that's actually a prompt change from three weeks back.

Version = a short hash of the rendered system prompt including `taste.md`. Bump
automatically, log the mapping in `state/prompts/`, and segment every metric by it.

### Failure modes

| Failure | Detection | Response |
|---|---|---|
| DRM'd EPUB | `ebooklib` raises on open | `state = drm_blocked`, report, never retry |
| Malformed EPUB | zero or one chapter parsed | `state = parse_failed`, dump structure for inspection |
| PDF is scanned images | extracted text < 500 chars | `state = needs_ocr`; don't silently produce nothing |
| Model returns non-verbatim text | `verify.py` substring check | drop passage, log, count — a rising rate means prompt drift |
| Readwise 5xx | status code | exponential backoff, 5 attempts, then park the queue |
| Readwise 429 | status code | sleep `Retry-After` exactly; never guess |
| Batch expired | `result.type == "expired"` | resubmit those `custom_id`s in the next batch |
| Budget cap hit | spend ledger | **abort the run**, never downgrade the model silently |
| Two runs overlap | advisory lock | second exits `2` immediately with a clear message |

Every one of these writes to `_meta/status.md`. A failure you can't see is a failure you'll
discover in November.

### Test without spending money

You'll iterate on prompts dozens of times. None of it should require network or tokens.

```
tests/fixtures/
├── argument_chapter.txt     ← dense nonfiction
├── narrative_chapter.txt    ← fiction
├── paper.txt                ← full short paper
├── lit_review.txt           ← the section that must be skipped
└── expected/                ← your hand-picked passages for each
```

`--replay` reads recorded API responses from `tests/cassettes/` instead of calling out.
Record once, iterate forever. Then a scoring harness: run the selector over each fixture and
report overlap with `expected/`. That number is how you tell whether a prompt change actually
helped, instead of eyeballing five passages and trusting a hunch.

Hand-pick those expected passages yourself this afternoon. Twenty minutes now, and every
prompt decision for the next two years gets measurably better.

### Schema migrations from day one

You will change the schema. At 3,650 books you cannot rebuild — reprocessing is hundreds of
dollars and days of wall time.

```sql
CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT);
```

Numbered `.sql` files in `migrations/`, applied in order on startup. Alembic if you prefer,
but plain SQL files are enough here and won't fight you. Never edit a shipped migration.

### Backup — the genuinely irreplaceable part

The vault is covered by Obsidian Sync. **`state/` is not**, and after a year it holds your
entire judgment history: every keep, discard, claim correction, and link verdict. That's the
one asset you cannot regenerate at any price.

Nightly: `sqlite3 queue.db ".backup state/backups/queue-$(date +%F).db"`, keep 30 days, and
put the directory somewhere replicated. Use `.backup`, not `cp` — copying a live SQLite file
gives you a corrupt one often enough to matter.

Also: `taste.md`, `config.yaml`, and `state/prompts/` belong in git, committed nightly by
`learn`. The diff history is a record of how your judgment moved.

### Observability

Structured JSON logs, not prints — `structlog` or stdlib `logging` with a JSON formatter.
Every line carries `run_id`, `book_uid`, `job`. When something goes wrong in month six you'll
grep six months of logs for one book, and free-text prints won't survive that.

`_meta/status.md` is the human surface. Logs are the forensic one. Keep both.

---

## 10. Build order

Nothing past step 5 matters if step 5 fails. **Build the whole Python CLI before touching
QuickAdd** — debugging a pipeline through a plugin macro is far worse than debugging it in a
terminal, and the macros are thin enough to add in an hour once the CLI is solid.

1. `client.py` + auth — `GET /api/v2/auth/` → `204`. Five minutes, proves the token.
2. `discover.py` with `--dry-run` against your real Drive folder and registry. Print the
   discovery table. Run it **twice** and confirm the second run reports zero new books.
   That single test is the incremental guarantee; everything else assumes it.
3. `ingest` + `match.py`. Print the match table. Fix the naming convention now, at ten books,
   not at three hundred.
4. `chunk.py` on one book. Paragraph count, sample with locations.
5. `score.py` on **one chapter** — non-batched, Sonnet 5, no taste model. Read all five
   passages and all five claims by hand. **This is the gate.** If the claims aren't sentences
   you'd want as note titles, fix the prompt before writing another module.
6. `verify.py` — before anything reaches Readwise. A paraphrase in the vault is a corrupted
   quote forever and very hard to find later.
7. `push.py` for those five. Check them in Daily Review on your phone — confirm the claim
   reads well above the passage on a small screen. That's the real UI for this system.
8. `materialize.py` for one claim note, then run it again on the same note with a hand-written
   paragraph in `## My notes` and confirm the paragraph survives. Marker safety before volume.
9. `claims.py` dedup, then `link.py`, then `promote`, `learn`.
10. **Now** the QuickAdd layer. Start with `run.js` + `Distiller: Distill` and verify the
    critical property directly: launch it, then type in Obsidian while it runs. If the editor
    stutters, `detached`/`unref` isn't right and nothing else in this layer is worth building
    until it is.
11. `status.js` and the `_meta/status.md` pane. You'll want this before the first long run,
    not after.
12. `addBook.js`, then `reviewLinks.js`, then launchd for the two overnight jobs.

---

## 11. Environment

```
READWISE_TOKEN=       # readwise.io/access_token
ANTHROPIC_API_KEY=    # platform.claude.com
VAULT_PATH=           # ~/Obsidian/<vault>
LIBRARY_PATH=         # ~/Google Drive/My Drive/year-books/2026
```

`.env` + `python-dotenv`, `.env` in `.gitignore` from the first commit.

---

## 12. Cost control

Build these before the first batched run, not after the first surprising invoice.

### Hard ceilings in config

```yaml
budget:
  daily_usd_cap: 2.00        # abort the run, don't degrade silently
  monthly_usd_cap: 30.00
  max_books_per_run: 10      # a 200-book dump doesn't become one enormous night
  max_chapters_per_book: 60  # guards against a malformed EPUB parsed as 4,000 chapters
```

Cap breach **aborts and logs**. It must not silently downgrade the model or truncate the
chapter — a quiet quality drop is worse than a failed run, because you won't notice it for
weeks and every claim produced under it is suspect.

### Spend ledger

Every API response returns a `usage` block. Log it — model, input, output, cached, batch —
one line per call in `state/spend.jsonl`, priced at call time. Then `distiller cost --month`
answers "what am I actually spending" in a second, instead of you guessing from the console
dashboard a month later.

### Dry-run estimate before every batch

`distiller distill --dry-run` should print, without calling any model:

```
12 new books · 3,847 chapters · ~1.2M prefilter tokens · ~310k selection tokens
estimated: $0.94   (cap: $2.00)
```

Token counts come from a local tokenizer over already-chunked text. Zero cost to run, and it
turns "I'm afraid of waste" into a number you look at before committing.

### Where the money actually goes

In descending order, so you know what to cut first if you need to:

1. **Selection pass over un-prefiltered text.** If the Haiku prefilter underperforms and 60%
   of chapters reach Sonnet instead of 30%, cost doubles. Monitor prefilter kill-rate as a
   metric — it should sit near 70%.
2. **Un-batched runs.** Batch is exactly 50% off. Any job that isn't interactive must batch.
   Forgetting this on one job doubles that job's cost permanently and silently.
3. **Un-cached `taste.md`.** Cache reads bill at 0.1x. The taste model is identical across
   every chapter of every book in a run — uncached, you pay full input price for it thousands
   of times a night.
4. **Weekly `deep-link` Opus pass.** A few dollars a week. The only genuinely optional line
   item here — cut it first if you're tightening, restore it once the graph is dense enough
   to be worth mining.

### The largest waste isn't tokens

At these prices the real waste is **your attention**. A run that produces 100 mediocre
highlights costs a dollar and an hour of your morning; the hour is the expensive half. Every
threshold in this spec — score floor at 0.75, "prefer returning nothing over returning
something adequate," five link suggestions maximum — is a cost control aimed at that budget
rather than the API one.
