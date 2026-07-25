#!/bin/sh
# Nightly 02:00 job. `distill --submit` only picks up books already in
# state='ready' — discover is what promotes newly-dropped Drive files (and
# newly-added Readwise books) into that state, and it spends nothing (no
# LLM calls), so it's safe to run every night ahead of submit rather than
# leaving Drive-only additions to rot unprocessed until someone manually
# triggers Add Book or discover from Obsidian.
set -e
cd /Users/polymath/distiller
.venv/bin/distiller discover
.venv/bin/distiller distill --submit
