#!/bin/sh
# Nightly 02:00 job. Closes the loop end to end:
#
#   1. discover  — promotes newly-dropped Drive files (and newly-added
#      Readwise books) into state='ready'. Spends nothing (no LLM calls),
#      safe to run every night rather than leaving Drive-only additions to
#      rot unprocessed until someone manually triggers Add Book/discover.
#   2. distill --collect — pulls in the results of LAST night's --submit.
#      The Batch API allows up to 24h to complete; by 02:00 tonight,
#      yesterday's 02:00 submission is guaranteed past its expiry window,
#      so anything still outstanding comes back and gets re-queued rather
#      than silently lost (CLAUDE.md §9b).
#   3. push --all — drains whatever collect just pulled in (plus anything
#      still queued from before) to Readwise, capped at
#      review.daily_highlight_cap, so it's sitting in Daily Review by the
#      time you wake up.
#   4. distill --submit — submits TODAY's newly-discovered work, to be
#      collected and pushed by tomorrow's 02:00 run.
set -e
cd /Users/polymath/distiller
.venv/bin/distiller discover
.venv/bin/distiller distill --collect
.venv/bin/distiller push --all
.venv/bin/distiller distill --submit
