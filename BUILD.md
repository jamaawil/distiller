# BUILD.md — first session

`CLAUDE.md` is the design reference. This is what you actually build this afternoon.

**Read this first, in full, before opening Claude Code.** The most useful thing in it is the
deferral list.

---

## Scope reality

`CLAUDE.md` describes roughly three to four weeks of work. You have an afternoon.

The temptation — and the way this project dies — is to build it in the order it's written:
discovery, then profiles, then claims, then linking, then the vault, then QuickAdd. Six hours
later you have five half-finished modules, nothing has run end to end, and you haven't learned
the one thing that actually determines whether this is worth building.

Build the **thinnest path that produces one real highlight in Readwise from one real EPUB.**
Everything else is deferred, and most of it should stay deferred for weeks.

---

## Ship criteria for session one

You are done when all five are true:

1. `distiller distill --book <one-epub> --chapters 1` runs and produces 3–5 passages with claims
2. Every returned passage is verbatim — `verify.py` rejects anything that isn't
3. Those passages appear in Readwise, tagged `.AI-pick`, with claim and cite in the note
4. Running the same command twice creates **zero** duplicates
5. You've read the claims and think they're good

Criterion 5 is the real one. The other four are plumbing. If the claims are weak, stop
building and fix the prompt — nothing downstream improves a bad claim.

---

## The afternoon, in order

### Hour 0 — skeleton (30 min)

```bash
mkdir distiller && cd distiller
git init
uv init --python 3.12          # or python -m venv .venv
uv add anthropic requests ebooklib pymupdf rapidfuzz \
       pyyaml python-dotenv structlog click
```

Drop in `CLAUDE.md`, `config.yaml`, `migrations/001_init.sql`, `.env`, `.gitignore`.
`.env` in `.gitignore` before the first commit — not after.

Then the CLI skeleton with every subcommand stubbed to `raise NotImplementedError`:

```
distiller auth | discover | distill | push | promote | link | materialize | learn | cost | status
```

Commit. You now have a shape to fill rather than a blank page.

### Hour 0.5 — prove the token (10 min)

`distiller auth` → `GET https://readwise.io/api/v2/auth/` → expect `204`.

Ten minutes, and it eliminates the most annoying possible cause of confusion later.

### Hour 1 — `client.py` (45 min)

Both API clients, done properly once. Everything depends on this and it's the piece most
likely to be subtly wrong.

**Readwise client:**
- `Authorization: Token <token>` on every request
- On `429`: sleep exactly `Retry-After` seconds. Don't guess, don't use your own backoff.
- On `5xx`: exponential backoff, 5 attempts, then raise
- Separate throttle for `Highlight LIST` / `Book LIST` — **20 req/min**, not the 240 base
- `create_highlights(list) -> list[book]`, capturing `modified_highlights`

**Anthropic client:**
- Sync path for interactive calls
- Batch path: `submit(requests) -> batch_id`, `collect(batch_id) -> iterator`
- **Persist `batch_id` to the DB inside `submit`, before returning.** Losing a batch ID means
  paying for work you can never collect. It is the only unrecoverable failure here.
- Log `usage` from every response to `state/spend.jsonl`, priced at call time

Write it sync-only today. Batching comes in session two; you don't need it for one chapter,
and it doubles the surface area you're debugging.

### Hour 2 — ingest one book (45 min)

Skip discovery. Skip matching. Skip Drive. Take a hardcoded path to one EPUB you own.

`chunk.py`: `ebooklib` → chapters → paragraphs, carrying `(chapter_idx, para_idx, char_offset)`.

Print the paragraph count and three samples with locations. Look at them. EPUBs are messier
than you expect — footnote markers inline, front matter parsed as chapter 1, a table of
contents that looks like prose. **Fix the chunker now**, on this one book, before any of it
reaches a model.

On `location`: EPUBs have no page numbers. Use the running paragraph index. It's stable across
re-parses, sorts correctly in Readwise, and is honest about what it is.

### Hour 3 — the gate (60 min, and take the whole hour)

`score.py`, one chapter, sync, Sonnet 5, no taste model, no prefilter, no batching.

Use **tool use with `tool_choice` forcing the tool** (CLAUDE.md §9b). Do not parse free JSON —
not even for the prototype. It'll work four times and fail on the fifth, and you'll spend an
hour on a bug that this eliminates by construction.

Then read all five passages and all five claims yourself.

Ask: *would I want that claim as a note title in my vault?*

- Claims are noun phrases → the prompt isn't enforcing "declarative proposition"
- Claims describe the passage rather than the world → tighten the "statement about the world"
  instruction
- Passages are fine but unremarkable → raise the score floor, strengthen "prefer returning
  nothing"
- Everything is from the chapter's first third → the chunker is truncating; go back to hour 2

**Iterate here until the claims are good.** This is the highest-leverage hour of the whole
project. Every downstream component is machinery for delivering these; if they're mediocre,
all you've built is efficient delivery of mediocrity.

### Hour 4 — verify, then push (45 min)

`verify.py` first, before anything touches Readwise:
- passage is a literal substring of the chapter text (normalize whitespace only)
- claim has a finite verb, is 5–14 words, contains no "this passage" / "the author"
- claim is filesystem-safe

Then `push.py`. Note field exactly:

```
**Claim:** {claim}
<cite>{author}, {title_truncated}, {location}</cite>
.AI-pick
```

`highlight_url = distiller://{book_uid}/{sha256(text)[:16]}`.

**Then run it twice.** Second run must create nothing. Check the count in Readwise. That test
is the incremental guarantee the whole system rests on, and it's easier to verify now with
five highlights than in November with forty thousand.

### Hour 5 — look at it on your phone (15 min)

Open Daily Review on your phone. Read the five highlights as you would any morning.

Does the claim read well above the passage on a small screen? Is the cite key legible or does
it crowd the quote? This is the actual interface for the next two years and it's worth fifteen
minutes of honest attention before it's load-bearing.

Adjust the note format now. Changing it later means either inconsistent formatting across
tens of thousands of highlights, or a migration script.

---

## Deferred — explicitly not today

Every line here is in `CLAUDE.md` and every line is genuinely useful. None is useful *today*,
and building any of them now costs you the thing that matters, which is a working loop.

| Deferred | Until |
|---|---|
| Drive discovery, `book_uid`, set difference | session 2 |
| Fuzzy matching to the Readwise registry | session 2 |
| Batch API | session 2 — sync is fine for tens of chapters |
| Haiku prefilter | session 3 — it's a cost optimization, and you have no cost yet |
| `taste.md` and the learning loop | week 2 — needs judgment data that doesn't exist |
| Claim dedup and embeddings | week 2 — needs a corpus |
| The connection engine (§4) | week 3 — needs the corpus dedup produces |
| Intra-book linking (§4b) | week 3 |
| Document profiles (§3b) | week 3 — until then, one book type only |
| `materialize` and the vault | week 3 — Readwise's own Obsidian plugin covers you meanwhile |
| QuickAdd macros | **last** — debugging a pipeline through a plugin is genuinely painful |
| launchd | last |

**QuickAdd goes last and it isn't close.** Every hour you spend wiring macros before the CLI
is solid is an hour of debugging through a layer that hides your stack traces.

---

## Traps

**Don't build discovery first.** It's §1, it's the most intricately specified section, and it
looks like the natural starting point. It's a distraction on day one — you have one book and
you know where it is. Discovery matters at book two hundred.

**Don't skip `verify.py` because it's "just validation."** A paraphrase that reaches your vault
is a corrupted quote you will cite in your own writing, believing it's exact. This is the one
failure in the system with consequences outside the system.

**Don't tune the prompt against one chapter forever.** After the third iteration, grab two more
chapters from different books. A prompt tuned to one author's prose overfits fast.

**Don't let Claude Code write all ten modules before you run any of them.** It will happily do
it, and it will be plausible, and you will spend the evening debugging an integrated system
instead of five minutes debugging one function. Make it build one module at a time and run
each before moving on.

**Don't change the note format after week one.** Decide today. It's embedded in every highlight
you'll ever create.

---

## Session two

1. Batch API — `submit` and `collect` as separate commands, `batch_id` persisted on submit
2. Discovery: Drive inventory, `book_uid`, set difference, run-twice test
3. Ten books end to end
4. Haiku prefilter, measure the kill rate (target ~70%)
5. Budget caps and `--dry-run` estimates

Then stop and run it daily for a week before building anything else. A week of real use will
reorder your priorities more usefully than any plan written before the system existed.

---

## Working with Claude Code

Point it at `CLAUDE.md` for design and this file for scope. Then:

- **One module per prompt.** "Write `chunk.py` per §1 and the layout in §9." Not "build the
  pipeline."
- **Run it before moving on.** Every module gets executed against real data before the next
  one is written.
- **Paste real output back when something's off.** A traceback or the actual paragraph dump
  gets a fix; "it doesn't work right" gets a guess.
- **Correct architecture drift immediately.** If it parses free JSON instead of using tool use,
  or writes a bare `except`, or holds `batch_id` in memory — say so on the spot. Those
  decisions compound, and they're cheap to fix in the same turn and expensive to fix in week
  three.
- **`verify.py` and the run-twice test are not optional.** If it wants to skip them to "get to
  a working version," don't.
