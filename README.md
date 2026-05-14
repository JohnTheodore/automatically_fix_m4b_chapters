# m4b-fix

Replace broken chapter markers in `.m4b` audiobooks with real ones — automatically.

Many audiobooks ripped from CDs ship with chapter markers that correspond to disc boundaries, not actual book chapters. This tool listens to the audio with [faster-whisper](https://github.com/SYSTRAN/faster-whisper), reads the matching `.epub` if you have one, and produces a new `.m4b` with chapter markers where they belong. The original file is never modified.

---

## Example

```
$ podman run --rm -v "$(pwd)/data:/data" m4b-fix
[INFO]  Found m4b: The Fellowship of the Ring.m4b
[INFO]  Found epub: The Fellowship of the Ring.epub
[INFO]  Audio duration: 22:38:20.694
[INFO]  Loading cached transcript (14273 segments)
[OK]    Found 20 narrator chapter announcements across 2 books
[OK]    Found openings for 22 chapters across 2 books in epub
[OK]      Book 1 Ch 9 at 08:02:02  (epub, score=0.81)
[OK]      Book 2 Ch 6 at 18:01:28  (epub, score=0.88)
[OK]    Front matter: 3 section(s)
[INFO]    Opening Credits at 00:00:00
[INFO]    Foreword at 00:01:09
[INFO]    Prologue at 00:13:40
[OK]    All chapters found across 2 books (25 total)
[OK]    Created: The Fellowship of the Ring_fixed.m4b
```

```
  #         Start           End  Title
  1  00:00:00.000  00:01:09.037  Opening Credits
  2  00:01:09.037  00:13:39.915  Foreword
  3  00:13:39.915  01:02:48.246  Prologue
  4  01:02:48.246  02:14:27.467  Book 1 Chapter 1
  …
 25  21:51:20.695  22:38:20.694  Book 2 Chapter 10
```

Total runtime on a first pass: ~30–45 min for 22h of audio (mostly transcription, which is cached). Re-runs take seconds.

---

## Requirements

- [Podman](https://podman.io/) or Docker
- An `.m4b` audiobook
- Optionally, the matching `.epub` (significantly improves accuracy)

Everything else runs inside the container.

---

## Quick start

```bash
# 1. Clone and build
git clone https://github.com/<you>/m4b-fix.git
cd m4b-fix
podman build -t m4b-fix .

# 2. Put your audiobook + epub in ./data/
mkdir -p data
mv ~/Downloads/MyAudiobook.m4b  data/
mv ~/Downloads/MyAudiobook.epub data/   # optional but recommended

# 3. Run
podman run --rm -v "$(pwd)/data:/data" m4b-fix
```

The container auto-detects the `.m4b` and `.epub` in the mounted directory — no filename arguments needed. Output appears alongside the originals as `*_fixed.m4b`.

Drop this in your shell rc to skip typing:

```bash
m4bfix() { podman run --rm -v "$(pwd)/data:/data" m4b-fix "$@"; }
```

Then from the project root just run `m4bfix`.

---

## How it works

The detection pipeline runs in stages, each one filling gaps left by the previous:

1. **Transcribe** the audio with faster-whisper in 10-minute chunks. The transcript is saved to `*_transcript.json` and reused on subsequent runs — switching whisper models is the only thing that triggers re-transcription.

2. **Find narrator chapter announcements** in the transcript. Looks for patterns like "Chapter One", "Chapter Two", "Chapter 1", "Book 2 Chapter 1", and so on. Filters out spurious in-prose mentions (a character referring to "chapter three" mid-narration won't fool it) by requiring monotonic chapter numbers within a book.

3. **Detect book boundaries** automatically. For multi-book audiobooks like the full LOTR trilogy, where each book has its own Chapter 1, the detector notices chapter-number resets and labels chapters globally as `Book N Chapter M` rather than collapsing them.

4. **Fill gaps from the epub.** If the narrator's "Chapter Nine" announcement wasn't transcribed cleanly (whisper sometimes renders it as `"Chapter IX"`, drops it during a musical sting, or just mishears), the tool reads the EPUB's table of contents (`toc.ncx` or `nav.xhtml`), pulls the opening sentence of each chapter from the spine documents, and fuzzy-matches it against the transcript in the time window between known chapters. Confidence threshold is 0.35; typical scores are 0.75–0.90.

5. **Detect front matter** before the first real chapter — Foreword, Prologue, Introduction, Note on the Text, etc. The filter accepts a keyword if it's preceded by either segment-start or sentence-ending punctuation, which separates "Prologue. Concerning Hobbits..." from prose mentions like "the introduction to his Herb Law." Mid-segment announcements have their timestamps interpolated from the keyword's character position within the segment.

6. **Snap to silence.** Every chapter boundary is adjusted to the nearest silence (≥1.5s, ≤−30 dB) within a 15-second window. Chapter markers end up landing on clean pauses instead of mid-word.

7. **Remux** the m4b with the new chapter metadata. Stream copy only — no re-encoding, no quality loss, no perceptible time penalty.

---

## Commands

| Command | What it does |
|---------|-------------|
| `detect` *(default)* | Run the full pipeline. Auto-detects `.m4b` and `.epub` in `/data`. Produces `*_fixed.m4b` and `chapters.txt`. |
| `analyze` | Print the existing chapter metadata in the input file. Read-only. |
| `edit` | Export the current chapter metadata to `chapters.txt` for manual editing. |
| `repair` | Apply a hand-edited `chapters.txt` and remux. Skips transcription entirely. Fast. |

Run a specific command by passing it as an argument:

```bash
podman run --rm -v "$(pwd)/data:/data" m4b-fix analyze
podman run --rm -v "$(pwd)/data:/data" m4b-fix edit
nano data/chapters.txt
podman run --rm -v "$(pwd)/data:/data" m4b-fix repair
```

---

## Configuration

### Whisper model

Default is `base`. For better accuracy at the cost of time, pass `--model=<size>`:

```bash
podman run --rm -v "$(pwd)/data:/data" m4b-fix detect --model=small
```

| Model | Size on disk | Relative speed | Quality |
|-------|-------------:|---------------:|---------|
| tiny | 75 MB | 4× | Poor |
| **base** | **145 MB** | **1×** | **Default — usually enough with epub gap-fill** |
| small | 488 MB | 0.4× | Good |
| medium | 1.5 GB | 0.2× | Better |
| large-v3-turbo | 1.6 GB | 0.3× | Near-best, recommended if epub is unavailable |
| large-v3 | 3.0 GB | 0.1× | Best |

Switching to a larger model deletes the transcript cache and forces re-transcription. The first run with `large-v3` on 22 hours of audio takes several hours on a laptop.

### `chapters.txt` format

```
# Comments start with #
# Format: START | END | TITLE
00:00:00.000 | 00:01:09.037 | Opening Credits
00:01:09.037 | 00:13:39.915 | Foreword
00:13:39.915 | 01:02:48.246 | Prologue
01:02:48.246 | 02:14:27.467 | Book 1 Chapter 1
```

Timestamps are `HH:MM:SS.mmm`. Delete a line to remove that chapter; insert a new line to add one.

---

## Mount layout

The container expects `/data` to contain your audiobook files. Recommended host layout:

```
project/
├── data/
│   ├── MyAudiobook.m4b           ← input
│   ├── MyAudiobook.epub          ← input (optional)
│   ├── MyAudiobook_fixed.m4b     ← output
│   ├── MyAudiobook_transcript.json  ← cached, reused on re-runs
│   ├── chapters.txt              ← chapter markers applied
│   └── models/                   ← whisper model cache (~150MB for `base`)
├── Dockerfile
├── detect_chapters.py
├── entrypoint.sh
└── README.md
```

If you'd rather keep the whisper model cache outside the audiobook directory (e.g., shared across many books), use two mounts:

```bash
podman run --rm \
  -v "$(pwd)/data:/data" \
  -v "$(pwd)/models:/data/models" \
  m4b-fix
```

---

## Limitations

- **Title-style announcements without punctuation** like "Foreword to the Second Edition" (no period, lowercase "to" after the keyword) are not detected as front matter. The detector accepts a keyword followed by punctuation, capital letter, or end-of-segment — none of those apply here. Rare in practice; manually addable via `repair` if you care.
- **Audiobooks the narrator never announces by chapter** (just continuous reading with no spoken section breaks) require an `.epub` for any detection to work at all. With one, the fuzzy matcher finds boundaries from the opening prose; without one, you get nothing useful.
- **EPUBs without a TOC** (`toc.ncx` or `nav.xhtml`) fall back to heading-based detection in spine documents, which is less reliable. EPUBs with neither will produce zero openings.
- **Tested primarily on the Andy Serkis Lord of the Rings audiobooks** (~22 hours, multi-book, mixed-quality whisper transcription, complex front matter). Other audiobooks may surface new edge cases the detector hasn't seen.

---

## Files in this repo

| File | Purpose |
|------|---------|
| `Dockerfile` | Builds the container with ffmpeg + Python + faster-whisper |
| `entrypoint.sh` | Auto-detects files, dispatches to the right action, handles the remux step |
| `detect_chapters.py` | The detection pipeline — transcription, narrator search, epub matching, front-matter detection, silence snapping |
| `README.md` | This file |

---

## Acknowledgments

- [faster-whisper](https://github.com/SYSTRAN/faster-whisper) for fast, resumable speech recognition
- [ffmpeg](https://ffmpeg.org/) for everything else

---

## License

MIT
