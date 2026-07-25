# Running Distiller — operations guide

See `CLAUDE.md` for architecture and design rationale, `PROMPTS.md` for the build history.
This is the day-to-day "how do I actually use this" doc.

Every step below is labeled: **[auto]** fires on its own from launchd, **[obsidian]** is a
QuickAdd command from the command palette, **[terminal]** means `cd ~/distiller && uv run
distiller ...` — used for setup and troubleshooting, not daily use.

---

## 1. The shape of a day

```
02:00 [auto]      discover → collect → push → submit — unattended
morning [obsidian/readwise app]   Daily Review in Readwise
whenever [obsidian]  Distiller: Promote — sync verdicts + rebuild the graph
```

Most days you only touch the middle two.

---

## 2. One-time setup (recap — already done; here for disaster recovery)

```bash
git clone https://github.com/jamaawil/distiller.git ~/distiller
cd ~/distiller
uv sync
```

Create `~/distiller/.env` (gitignored — never commit it):

```
READWISE_TOKEN=...
ANTHROPIC_API_KEY=...
```

```bash
uv run distiller auth      # 204 = token valid
uv run distiller init      # creates state/, runs migrations
cp launchd/com.distiller.*.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.distiller.submit.plist
launchctl load ~/Library/LaunchAgents/com.distiller.learn.plist
launchctl list | grep distiller   # both should show up
```

Confirm `_scripts/config.js` in the vault points `PYTHON`/`CLI`/`REPO` at wherever you cloned
the repo. Then `uv run distiller doctor` — every line should read `OK`.

---

## 3. Adding a book

**[obsidian] You have the file in hand:**

1. Drop the EPUB/PDF in `~/Downloads/Books` (wherever `STAGING` points in `config.js`).
2. Command palette → `Distiller: Add Book`.
3. Type title, then author — this is canonical; get it right here.
4. Pick the file from the suggester.
5. It's copied into the library as `Author - Title.epub`, registered (no fuzzy matching
   needed — you supplied the name), and a `02-Sources/` note opens. Picked up by tonight's run.

**[auto] You just drop it in Google Drive:** nothing to do — `discover` runs every night and
finds it by content hash regardless of how it got there. It'll fuzzy-match against your
Readwise library by filename (name it `Author - Title.epub`); below-threshold matches land in
`state/unmatched.yaml` rather than guessing wrong.

---

## 4. What runs overnight [auto]

`launchd/submit.sh`, at 02:00, chains four steps:

| Step | Does | Why this order |
|---|---|---|
| `discover` | Registers anything new | Nothing downstream can see an unregistered book |
| `distill --collect` | Pulls results from **last night's** submission | Batch API allows up to 24h; by tonight it's guaranteed done |
| `push --all` | Drains scored-and-unpushed passages to Readwise, capped at 100/day | So it's ready when you wake up |
| `distill --submit` | Submits today's newly-discovered chapters | Collected/pushed by tomorrow's run |

Practical effect: **one-day lag**. A book discovered Monday is submitted Tuesday 02:00,
collected and pushed Wednesday 02:00, and shows up in Wednesday's Daily Review.

Separately at 23:00, `learn` rebuilds `taste.md`, recomputes metrics, commits
`taste.md`/`config.yaml`/`state/prompts/` to git, and backs up `state/queue.db`.

Logs: `state/logs/submit.log`, `submit.err.log`, `learn.log`, `learn.err.log`. Runs whether or
not Obsidian/terminal is open, as long as the Mac is awake (launchd catches up on wake if it
was asleep at the scheduled time).

---

## 5. Reviewing in Readwise [readwise app]

1. Open Daily Review (app or readwise.io/review).
2. Read the **claim** first — binary question: does this passage prove this claim?
3. Favorite to keep, discard to drop.
4. **Rewrite the note if the claim is wrong but the passage is right** — highest-value action
   available. Edit the `**Claim:**` line; next sync records it as a *correction*, worth more
   to the taste model than fifty discards.

---

## 6. Syncing verdicts & the graph [obsidian]

Command palette → `Distiller: Promote` (see §9 if not set up yet). One command, three steps
chained on purpose (CLAUDE.md: splitting them means eventually forgetting the third):

```
promote  →  sweep --incremental  →  materialize
(diff verdicts)  (embed, link candidates, classify)  (write vault notes)
```

Lands: a note per kept claim in `01-Claims/` with your quote as evidence; a reconstructed
argument note per book in `02-Sources/` (thesis, argument chain, tensions,
`distillation_fidelity` score).

**Never hand-edit inside `<!-- distiller:*:start/end -->` markers** — everything inside gets
overwritten on the next materialize; everything outside (especially `## My notes`) is never
touched by any job.

---

## 7. Reviewing links [obsidian]

Whenever you're actually thinking about a claim, not on a schedule. Command palette →
`Distiller: Review Links`. Up to 20/session.

Each suggestion: accept / reject / flip direction / change predicate. Flip and repredicate
matter more than they look — a near-miss (right relation, wrong direction; right pair, wrong
predicate) teaches the classifier more than a clean accept or reject.

**Why some claims show nothing here at first:** links start as `status='queued'`, and a nightly
drip (`review.link_queue_drip`, default 20/day) promotes the highest-strength ones to
`suggested` — capped on purpose so a big sweep doesn't dump hundreds of suggestions on you at
once. A brand-new claim's link can take a few days to surface this way. To promote a bigger
batch immediately: `uv run distiller link --promote-queued --limit 100` [terminal].

---

## 7b. Finding connections on the open web [obsidian]

Everything above links your own library to itself. This is different: for one claim you're
looking at, search the actual internet for outside sources that bear on it, and add up to 4 as
real claims in the graph — evidence_tier `web` (below `trade`, deliberately: found
automatically, not curated by you), tagged `web-research` rather than `JA-picks` so you can
always tell them apart from anything that came through Readwise review.

Open a note in `01-Claims/`, command palette → `Distiller: Find Web Connections` (see §10 to
set this macro up). A few things worth knowing:

- **On-demand only, never automatic.** Each run is a real web search plus two model calls —
  roughly $0.05–0.10 depending on how much searching it needs. Run it on claims you actually
  care about, not your whole library.
- **It looks for disagreement, not just agreement.** In testing, this surfaced two sources that
  *contradict* a claim from a 1950 cookbook about postwar rationing — exactly the kind of thing
  worth knowing and easy to miss on your own.
- Results land straight in `## Suggested` (no queue delay — this is already a deliberate,
  one-at-a-time action). Review and accept/reject them the same way as any other link, via
  `Distiller: Review Links`.
- Terminal equivalent: `uv run distiller link --web "<exact claim text or node_id>"`.

---

## 8. Checking status & cost

**[obsidian]** `Distiller: Status` — Notice with headline numbers, opens `_meta/status.md` in
a side pane (re-renders live).

**[terminal]** Full health check:

```bash
uv run distiller doctor      # health check; exits non-zero on any failure
uv run distiller cost        # today / month spend vs. caps
```

Caps are hard (`daily_usd_cap: $10`, `monthly_usd_cap: $30`) — a breach **aborts and logs**,
never silently downgrades the model.

---

## 9. Occasional maintenance [terminal]

| Situation | Command |
|---|---|
| Changed the link prompt/threshold | `distiller sweep --reindex --since <date>` |
| Check backfill cost first | `distiller sweep --backfill --dry-run` |
| New legacy Readwise highlights | `distiller backfill --readwise` |
| New notes in your main vault | `distiller backfill --vault` |
| Rewrite every vault note from DB | `distiller materialize` |
| Restore from backup | `cp state/backups/queue-<stamp>.db state/queue.db` |

---

## 10. Adding the new QuickAdd macros

`push --all` and `review-sync` were added to the CLI but aren't wired into Obsidian yet. Five
minutes, once:

1. Settings → QuickAdd → Add Choice → Macro → name it `Distiller: Push`.
2. Click it → Add Command → User Script → `run.js` (same script `Distiller: Distill` uses).
3. Click the gear icon on that step → set **subcommand** to `push --all`.
4. Turn on "Show in command palette" for the choice.
5. Repeat for `Distiller: Promote`, subcommand `review-sync`.

Every future CLI command becomes a macro the same way: new macro → `run.js` → set
`subcommand` via the gear icon.

**`Distiller: Find Web Connections`** needs its own script (it reads the currently-open note's
claim, `run.js`'s generic subcommand can't do that):

1. Add Choice → Macro → name it `Distiller: Find Web Connections`.
2. Add Command → User Script → `webConnect.js` (already in `_scripts/`, no config needed).
3. Turn on "Show in command palette".

---

## 11. Troubleshooting

| Symptom | What's happening | Fix |
|---|---|---|
| Nothing in this morning's Daily Review | Normal day-one lag, or cap already hit by backlog | `distiller status` — check "unpushed passages" |
| Book stuck at `awaiting_text` | In Readwise, no matching file in Drive | Drop the file in Drive or via Add Book |
| Book not auto-matched | Fuzzy score below threshold (90) | Check `state/unmatched.yaml`; `distiller register` manually |
| "another job is already running" | Advisory lock working as intended | Wait, or check `status` for how long |
| Budget error, run aborted | Hit daily/monthly cap | `distiller cost`; raise the cap in config.yaml if warranted |
| PDF: "likely scanned images" | <500 chars extracted, no text layer | Needs OCR first — not retried automatically |
| QuickAdd: "Cannot find module './config.js'" | Relative require doesn't resolve in QuickAdd | Must be an absolute path (already fixed in all scripts) |
| QuickAdd acting on stale code after an edit | Node require-cache | Fully quit and reopen Obsidian |

---

## 12. Full CLI reference [terminal]

`cd ~/distiller && uv run distiller <command> [options]`

| Command | Options | Does |
|---|---|---|
| `auth` | | Verify the Readwise token |
| `init` | | Create `state/`, run pending migrations |
| `register` | `--path --title --author` | Register a book directly, no fuzzy matching |
| `discover` | `--dry-run` | Inventory Drive + Readwise, register new books |
| `chunk` | `--path --show N` | Parse a book into chapters/paragraphs (inspection) |
| `distill` | `--path --chapter --dry` · `--submit [--limit]` · `--collect` · `--dry-run --json` · `--all-chapters` | Select passages, write claims |
| `push` | `--all [--limit]` · `--path --chapter [--limit]` | Push queued passages to Readwise |
| `promote` | `--since` | Diff Readwise verdicts back into the queue |
| `review-sync` | `--since` | promote → sweep --incremental → materialize |
| `link` | `--pending --json --limit` · `--set <id> <verdict> [--predicate]` · `--promote-queued [--limit]` · `--web "<claim>"` | Manage typed connections; drip-promote the queue; on-demand web research |
| `sweep` | `--incremental` · `--backfill [--dry-run]` · `--reindex --since` | (Re)link the whole corpus |
| `materialize` | `--claim <id>` (omit for all) | Write/merge vault notes |
| `backfill` | `--readwise --vault --claims-folder --limit --dry-run` | One-time legacy corpus import |
| `learn` | | Rebuild taste.md, metrics, git-commit, backup |
| `backup` | | Hot-backup state/*.db, prune >30 days |
| `doctor` | `--json` | health check (grows with your job history) |
| `status` | `--json` | Render status note |
| `cost` | `--today --month` | Report spend |
| `claims` | `--stats` | Claim counts and evidence totals |
| `nodes` | `--stats` | Node counts by kind/origin |

---

## 13. Config quick-reference

Everything tunable is in `config.yaml`. Likely to touch:

| Key | Current | Touch it when |
|---|---|---|
| `budget.daily_usd_cap` | $10.00 | Deliberate large batch |
| `budget.max_books_per_run` | 10 | Many books added at once, spread across nights |
| `selection.score_floor` | 0.75 | Daily Review too sparse/crowded |
| `review.daily_highlight_cap` | 100 | Review volume feels wrong |
| `review.link_review_session_cap` | 20 | Link sessions feel too long |
| `selection.criteria_weights.reversal` | 1.2 | Want more/fewer assumption-overturning claims |
| `review.link_queue_drip` | 20/day | Backlog of queued links draining too slow/fast |
| `evidence_tiers.web` | 0.15 | Web-research claims feel over/under-weighted vs. your library |

Anything under `models:`, `thresholds:`, `evidence_tiers:` changes what counts as a good
claim/link — watch `metrics.jsonl` for a week after touching those, not just the next run.

---

## 14. Gotchas

1. **The GitHub repo is public.** No secrets in it (`.env` stays gitignored), but the source
   is visible. Flip to private in GitHub settings if that matters.
2. **Only this Mac should run the Readwise plugin + launchd jobs.** Two machines both syncing
   produces duplicate files and conflict copies that compound fast.
3. **Fiction never enters the evidence graph, by design.** Novels land in `04-Passages/` as
   craft notes — never a link candidate for anything. Not a bug.
4. **launchd needs the Mac awake, not unlocked.** Sleep → catches up on wake. Shutdown → skips
   that day.
5. **Never edit inside `<!-- distiller:*:start/end -->` markers.** Your writing goes below.
