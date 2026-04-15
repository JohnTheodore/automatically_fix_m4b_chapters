# m4b-fix

Fix broken chapter markers in `.m4b` audiobooks.

Many audiobooks ripped from CDs come with chapter markers that correspond to disc boundaries, not actual book chapters. This tool replaces them with real chapter markers by listening to the audio and finding where the narrator says "Chapter One", "Chapter Two", etc.

## How it works

1. **Transcribe** the audiobook using [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (chunked into 10-minute segments to avoid running out of memory)
2. **Search** the transcript for narrator chapter announcements ("Chapter One", "Chapter Two", etc.)
3. **Fill gaps** — if any chapters are missing from the narrator search and you provide an `.epub`, it fuzzy-matches the opening sentences of each missing chapter against the transcript
4. **Snap to silence** — adjusts each chapter boundary to the nearest silence gap so markers land on clean pauses, not mid-word
5. **Remux** — rewrites the `.m4b` with corrected chapter metadata (stream copy, no re-encoding, no quality loss)

The transcript and whisper model are cached locally, so re-runs are instant.

## Requirements

- [Podman](https://podman.io/) (or Docker)

That's it. Everything else runs inside the container.

## Quick start

```bash
# Build the container
podman build -t m4b-fix .

# Create a directory for the whisper model cache
mkdir -p models

# Fix an audiobook (with epub for best results)
podman run --rm -v "$(pwd):/data" m4b-fix \
  "My Audiobook.m4b" detect "My Audiobook.epub"

# Fix an audiobook (narrator detection only, no epub)
podman run --rm -v "$(pwd):/data" m4b-fix \
  "My Audiobook.m4b" detect
```

This produces `My Audiobook_fixed.m4b` alongside the original (which is never modified).

## Commands

| Command   | Description |
|-----------|-------------|
| `detect`  | Auto-detect chapters and produce a fixed `.m4b` in one step |
| `analyze` | Show existing chapter metadata (what's currently in the file) |
| `edit`    | Export existing chapters to `chapters.txt` for manual editing |
| `repair`  | Apply a hand-edited `chapters.txt` and remux |

### detect

The main command. Transcribes the audio, finds chapter boundaries, and remuxes.

```bash
podman run --rm -v "$(pwd):/data" m4b-fix "book.m4b" detect "book.epub"
```

- The `.epub` is optional but recommended — it fills in chapters the narrator search misses
- Use `--model=tiny` for faster (less accurate) transcription, or `--model=small` for slower but better accuracy. Default is `base`.
- The transcript is saved as `*_transcript.json` and reused on subsequent runs
- The whisper model is cached in `./models/`

### analyze

Inspect what's currently in the file:

```bash
podman run --rm -v "$(pwd):/data" m4b-fix "book.m4b" analyze
```

### edit + repair

For manual chapter editing:

```bash
# Generate chapters.txt from existing metadata
podman run --rm -v "$(pwd):/data" m4b-fix "book.m4b" edit

# Edit the file
nano chapters.txt

# Apply
podman run --rm -v "$(pwd):/data" m4b-fix "book.m4b" repair
```

`chapters.txt` format:

```
00:00:00.000 | 00:22:30.280 | Chapter 1
00:22:30.280 | 00:44:20.050 | Chapter 2
```

## Files produced

| File | Purpose |
|------|---------|
| `*_fixed.m4b` | The corrected audiobook |
| `*_transcript.json` | Cached transcript (reused on re-runs) |
| `chapters.txt` | The chapter markers that were applied |
| `models/` | Cached whisper model (~150MB for `base`) |
