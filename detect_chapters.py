#!/usr/bin/env python3
"""
detect_chapters.py — Find chapter boundaries in an m4b audiobook.

1. Transcribe audio with faster-whisper (chunked to avoid OOM, resumable)
2. Detect silence gaps with ffmpeg
3. Search transcript for narrator saying "Chapter One", "Chapter Two", etc.
4. Fill any gaps by fuzzy-matching epub chapter openings against transcript
5. Snap all boundaries to nearest silence, write chapters.txt
"""

import subprocess, re, sys, os, json, gc, zipfile, tempfile, shutil
from html.parser import HTMLParser
from difflib import SequenceMatcher

# ── Logging ──────────────────────────────────────────────────────────────────
C, G, Y, R, B, N = (f"\033[{c}m" for c in ["0;36","0;32","1;33","0;31","1","0"])

def info(msg):  print(f"{C}[INFO]{N}  {msg}", flush=True)
def ok(msg):    print(f"{G}[OK]{N}    {msg}", flush=True)
def warn(msg):  print(f"{Y}[WARN]{N}  {msg}", flush=True)
def err(msg):   print(f"{R}[ERROR]{N} {msg}", file=sys.stderr, flush=True)

def fmt(t):
    return f"{int(t//3600):02d}:{int((t%3600)//60):02d}:{t%60:06.3f}"

def normalize(text):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", "", text.lower())).strip()


# ── Number words for matching narrator announcements ─────────────────────────
_NW = {
    "one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,
    "nine":9,"ten":10,"eleven":11,"twelve":12,"thirteen":13,"fourteen":14,
    "fifteen":15,"sixteen":16,"seventeen":17,"eighteen":18,"nineteen":19,
    "twenty":20,"twenty-one":21,"twenty one":21,"twenty-two":22,"twenty two":22,
    "twenty-three":23,"twenty three":23,"twenty-four":24,"twenty four":24,
    "twenty-five":25,"twenty five":25,
}
# Also match digits
for i in range(1, 26):
    _NW[str(i)] = i


# ═════════════════════════════════════════════════════════════════════════════
# TRANSCRIPTION — chunked to avoid OOM, resumable via JSON checkpoint
# ═════════════════════════════════════════════════════════════════════════════

def get_duration(audio_path):
    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_format", "-print_format", "json", audio_path],
        capture_output=True, text=True,
    )
    return float(json.loads(probe.stdout)["format"]["duration"])


def transcribe(audio_path, model_dir, model_size="base", chunk_min=10):
    """Transcribe audio in 10-min WAV chunks. Resumes from checkpoint."""
    from faster_whisper import WhisperModel

    done_path = os.path.splitext(audio_path)[0] + "_transcript.json"
    part_path = os.path.splitext(audio_path)[0] + "_transcript_partial.json"

    # Already done?
    if os.path.exists(done_path):
        with open(done_path) as f:
            data = json.load(f)
        if data.get("complete"):
            info(f"Loading cached transcript ({len(data['segments'])} segments)")
            return data["segments"], data["duration"]

    total = get_duration(audio_path)
    chunk_s = chunk_min * 60
    n_chunks = -(-int(total) // chunk_s)  # ceil division
    info(f"Transcribing in {n_chunks} chunks of {chunk_min} min")

    # Resume partial?
    segments, done_chunks = [], set()
    if os.path.exists(part_path):
        with open(part_path) as f:
            p = json.load(f)
        segments, done_chunks = p["segments"], set(p["completed"])
        info(f"Resuming from chunk {len(done_chunks)+1}/{n_chunks}")

    # Load model
    local = os.path.join(model_dir, model_size)
    model_ref = local if os.path.isdir(local) else model_size
    if model_ref == model_size:
        info(f"Downloading whisper model '{model_size}' to {model_dir}...")
    else:
        info("Loading whisper model from cache")
    model = WhisperModel(model_ref, device="cpu", compute_type="int8", download_root=model_dir)

    tmp = tempfile.mkdtemp(prefix="m4b_")
    try:
        for ci in range(n_chunks):
            if ci in done_chunks:
                continue
            offset = ci * chunk_s
            dur = min(chunk_s, total - offset)
            wav = os.path.join(tmp, f"c{ci:04d}.wav")

            info(f"Chunk {ci+1}/{n_chunks}: {fmt(offset)} — {fmt(offset+dur)}")
            subprocess.run([
                "ffmpeg","-y","-v","warning",
                "-ss",str(offset),"-t",str(dur),"-i",audio_path,
                "-ar","16000","-ac","1","-f","wav",wav
            ], check=True)

            segs, _ = model.transcribe(
                wav, language="en", beam_size=1,
                vad_filter=True, vad_parameters=dict(min_silence_duration_ms=500),
            )
            chunk_segs = [
                {"start": round(offset+s.start,3), "end": round(offset+s.end,3), "text": s.text.strip()}
                for s in segs
            ]
            segments.extend(chunk_segs)
            done_chunks.add(ci)
            os.remove(wav)
            gc.collect()

            # Checkpoint
            with open(part_path, "w") as f:
                json.dump({"segments": segments, "completed": sorted(done_chunks), "duration": total}, f)
            info(f"  → {len(chunk_segs)} segments ({len(segments)} total)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    segments.sort(key=lambda s: s["start"])
    with open(done_path, "w") as f:
        json.dump({"segments": segments, "duration": total, "complete": True}, f)
    if os.path.exists(part_path):
        os.remove(part_path)

    ok(f"Transcription complete: {len(segments)} segments")
    return segments, total


# ═════════════════════════════════════════════════════════════════════════════
# SILENCE DETECTION
# ═════════════════════════════════════════════════════════════════════════════

def find_silences(audio_path, noise_db=-30, min_dur=1.5):
    info(f"Detecting silences (>{min_dur}s, <{noise_db}dB)...")
    r = subprocess.run(
        ["ffmpeg","-i",audio_path,"-af",f"silencedetect=noise={noise_db}dB:d={min_dur}","-f","null","-"],
        capture_output=True, text=True,
    )
    starts = re.findall(r"silence_start:\s*([\d.]+)", r.stderr)
    ends = re.findall(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", r.stderr)

    silences = []
    for i, (e, d) in enumerate(ends):
        end, dur = float(e), float(d)
        start = float(starts[i]) if i < len(starts) else end - dur
        silences.append({"start": start, "end": end, "duration": dur})

    ok(f"Found {len(silences)} silences")
    return silences


def snap_to_silence(t, silences, max_dist=15):
    """Snap a timestamp to the end of the nearest preceding silence."""
    best, best_d = t, float("inf")
    for s in silences:
        d = t - s["end"]
        if -2 < d < max_dist and abs(d) < best_d:
            best, best_d = s["end"], abs(d)
    return best


# ═════════════════════════════════════════════════════════════════════════════
# NARRATOR CHAPTER DETECTION — find "Chapter One", "Chapter Two", etc.
# ═════════════════════════════════════════════════════════════════════════════

def find_narrator_chapters(transcript):
    """Search transcript for the narrator saying 'Chapter X'.

    Handles multi-book audiobooks (e.g., LOTR FOTR = Book I + Book II, each
    with its own Chapter 1..N) by detecting chapter-number resets in time
    order and renumbering globally.

    Also filters out spurious in-prose 'Chapter N' mentions (false positives
    from the narrator referencing a chapter mid-text) by requiring chapter
    numbers to advance monotonically within a book.
    """
    info("Searching for narrator chapter announcements...")
    raw = []  # ALL hits, time-ordered, NOT deduped by number

    for i, seg in enumerate(transcript):
        lo = seg["text"].lower().strip()
        for word, num in _NW.items():
            if re.search(r'\bchapter\s+' + re.escape(word) + r'\b', lo):
                raw.append({"time": seg["start"], "num": num, "text": seg["text"].strip()})
                break
            # Cross-segment: previous ends with "chapter", current starts with number
            if i > 0:
                prev = transcript[i-1]["text"].lower().strip()
                if prev.endswith("chapter") and lo.startswith(word):
                    raw.append({"time": transcript[i-1]["start"], "num": num,
                                "text": transcript[i-1]["text"].strip()+" "+seg["text"].strip()})
                    break

    if not raw:
        warn("No narrator chapter announcements found")
        return []

    raw.sort(key=lambda h: h["time"])

    # Collapse near-duplicate hits (same announcement caught in adjacent segments)
    collapsed = [raw[0]]
    for h in raw[1:]:
        if h["num"] == collapsed[-1]["num"] and h["time"] - collapsed[-1]["time"] < 30:
            continue
        collapsed.append(h)

    # Filter spurious in-prose mentions: within a book, real chapter announcements
    # arrive in increasing order (Ch N → Ch N+1, occasionally skipping if whisper
    # misses one). A jump *backward* by more than a couple of slots is suspicious
    # UNLESS it's a reset to a low number (book boundary).
    cleaned, expected = [], 1
    for h in collapsed:
        if h["num"] == expected:
            cleaned.append(h); expected += 1
        elif expected > 1 and h["num"] <= 2:
            # Book boundary — narrator started a new book at Ch 1 (or Ch 2 if Ch 1 missed)
            cleaned.append(h); expected = h["num"] + 1
        elif h["num"] > expected and h["num"] - expected <= 3:
            # Whisper missed a chapter or two — accept and fast-forward
            warn(f"  Gap: jumped from expected Ch {expected} to Ch {h['num']} at {fmt(h['time'])}")
            cleaned.append(h); expected = h["num"] + 1
        else:
            # Suspicious — looks like a false positive (mid-prose reference)
            warn(f"  Ignoring 'Chapter {h['num']}' at {fmt(h['time'])} "
                 f"(expected Ch {expected}); text: \"{h['text'][:50]}\"")

    # Detect book boundaries via chapter-number resets, assign global numbering
    results, book = [], 1
    for h in cleaned:
        if results and h["num"] <= results[-1]["book_chapter"]:
            book += 1
        results.append({
            "chapter_num":  len(results) + 1,    # global, 1..N
            "book":         book,
            "book_chapter": h["num"],            # what the narrator said
            "time":         h["time"],
            "text":         h["text"],
            "source":       "narrator",
        })

    n_books = max((r["book"] for r in results), default=0)
    if n_books > 1:
        ok(f"Found {len(results)} narrator chapter announcements across {n_books} books")
    else:
        ok(f"Found {len(results)} narrator chapter announcements")
    for r in results:
        if n_books > 1:
            label = f"Ch {r['chapter_num']:>2}  (Book {r['book']} Ch {r['book_chapter']:>2})"
        else:
            label = f"Chapter {r['chapter_num']:>2}"
        info(f"  {label}  at {fmt(r['time'])}  \"{r['text'][:55]}\"")
    return results


# ═════════════════════════════════════════════════════════════════════════════
# EPUB CHAPTER EXTRACTION
# ═════════════════════════════════════════════════════════════════════════════

class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self._out, self._skip = [], False
    def handle_starttag(self, tag, attrs):
        if tag in ("script","style"): self._skip = True
        if tag in ("p","div","br","h1","h2","h3","h4","h5","h6"): self._out.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script","style"): self._skip = False
    def handle_data(self, data):
        if not self._skip: self._out.append(data)
    def get_text(self): return "".join(self._out)


def _epub_doc_text(zf, name):
    """Read one file from the zip and extract its body text. Returns '' on error."""
    try:
        raw = zf.read(name).decode("utf-8", errors="replace")
    except (KeyError, UnicodeDecodeError):
        return ""
    p = _HTMLText()
    p.feed(raw)
    return p.get_text()


def _epub_spine_docs(zf):
    """Walk the EPUB spine in proper reading order. Returns list of (name, body_text).

    Falls back to sorted filename order if the OPF can't be parsed.
    """
    opf_text, opf_path = None, None
    try:
        container = zf.read("META-INF/container.xml").decode("utf-8", errors="replace")
        m = re.search(r'full-path="([^"]+)"', container)
        if m:
            opf_path = m.group(1)
            opf_text = zf.read(opf_path).decode("utf-8", errors="replace")
    except KeyError:
        pass
    if not opf_text:
        for cand in ("content.opf", "OEBPS/content.opf", "OPS/content.opf"):
            try:
                opf_text = zf.read(cand).decode("utf-8", errors="replace")
                opf_path = cand
                break
            except KeyError:
                continue
    if not opf_text:
        # No OPF — fall back to sorted filename order
        return [(n, _epub_doc_text(zf, n))
                for n in sorted(zf.namelist())
                if n.lower().endswith((".xhtml", ".html", ".htm"))]

    # manifest: id -> href (attrs can appear in either order; values may contain '/')
    manifest = {}
    for item_m in re.finditer(r'<item\b([^>]*?)/?>', opf_text):
        attrs = item_m.group(1)
        id_m = re.search(r'\bid="([^"]+)"', attrs)
        href_m = re.search(r'\bhref="([^"]+)"', attrs)
        if id_m and href_m:
            manifest[id_m.group(1)] = href_m.group(1)

    spine_ids = re.findall(r'<itemref\b[^>]*?\bidref="([^"]+)"', opf_text)
    opf_dir = os.path.dirname(opf_path or "")

    docs = []
    for idref in spine_ids:
        if idref not in manifest:
            continue
        href = manifest[idref]
        full = os.path.normpath(os.path.join(opf_dir, href)).replace("\\", "/") if opf_dir else href
        docs.append((full, _epub_doc_text(zf, full)))
    return docs


def extract_epub_openings(epub_path):
    """Extract chapter opening text from an EPUB, handling multi-book structures.

    Returns:
      - {(book, chapter): opening_text}  for multi-book epubs (e.g., FOTR)
      - {chapter: opening_text}          for single-book epubs (back-compat)

    Strategy:
      1. Walk the OPF spine in reading order (falls back to sorted filenames).
      2. For each document, look for a "Chapter N" heading in its body text.
      3. Detect book/part boundaries when chapter numbers reset *or* when a
         "Book N" / "Part N" / "Volume N" marker appears in the body text.
    """
    info("Extracting chapter openings from epub...")

    # Number-word recognizers (digits, English words, simple Roman numerals)
    rn_map = {"i":1,"ii":2,"iii":3,"iv":4,"v":5,"vi":6,"vii":7,"viii":8,"ix":9,"x":10,
              "xi":11,"xii":12,"xiii":13,"xiv":14,"xv":15,"xvi":16,"xvii":17,"xviii":18,
              "xix":19,"xx":20,"xxi":21,"xxii":22}
    def parse_num(s):
        s = s.strip().lower()
        if s in _NW:        return _NW[s]
        if s in rn_map:     return rn_map[s]
        try:                return int(s)
        except ValueError:  return None

    num_pat = (r"(\d+|[ivxIVX]+|one|two|three|four|five|six|seven|eight|nine|ten|"
               r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|"
               r"nineteen|twenty(?:[- ]?(?:one|two|three|four|five))?)")

    out = {}
    book, prev_ch = 1, 0
    seen_explicit_book = False

    with zipfile.ZipFile(epub_path) as zf:
        for name, text in _epub_spine_docs(zf):
            if not text or len(text.strip()) < 200:
                continue  # skip cover/copyright/etc. — too short to be a chapter

            head = re.sub(r"\s+", " ", text).strip()[:2000]

            # Detect explicit Book/Part/Volume marker near the top of the document
            bm = re.search(r"\b(?:Book|Part|Volume)\s+" + num_pat + r"\b", head, re.IGNORECASE)
            if bm:
                bn = parse_num(bm.group(1))
                if bn and (bn != book or not seen_explicit_book):
                    book = bn
                    prev_ch = 0
                    seen_explicit_book = True

            # Detect chapter heading
            cm = re.search(r"\bChapter\s+" + num_pat + r"\b", head, re.IGNORECASE)
            if not cm:
                continue
            ch = parse_num(cm.group(1))
            if ch is None:
                continue

            # Implicit book boundary: chapter number reset (e.g., 12 → 1)
            if ch <= prev_ch and prev_ch > 0:
                book += 1
            prev_ch = ch

            # Pull first ~30 words of body, skipping headings and the chapter title
            words = []
            for line in text.split("\n"):
                line = line.strip()
                if not line or len(line.split()) < 4:
                    continue
                if re.match(r"^\s*(chapter|book|part|volume)\s+", line, re.IGNORECASE):
                    continue
                words.extend(line.split())
                if len(words) >= 30:
                    break
            if words:
                out[(book, ch)] = " ".join(words[:30])

    if not out:
        # Last-resort fallback: original filename-based regex (single-book)
        with zipfile.ZipFile(epub_path) as zf:
            for name in sorted(zf.namelist()):
                m = re.search(r"_c(\d+)[_.]", name)
                if not m:
                    continue
                ch = int(m.group(1))
                text = _epub_doc_text(zf, name)
                words = []
                for line in text.split("\n"):
                    line = line.strip()
                    if not line or len(line.split()) < 4:
                        continue
                    words.extend(line.split())
                    if len(words) >= 30:
                        break
                if words:
                    out[(1, ch)] = " ".join(words[:30])

    n_books = max((k[0] for k in out), default=1)
    if n_books > 1:
        ok(f"Found openings for {len(out)} chapters across {n_books} books in epub")
        return out
    flat = {k[1]: v for k, v in out.items()}
    ok(f"Found openings for {len(flat)} chapters in epub")
    return flat


def match_epub_to_transcript(ch_num, opening, transcript, time_lo, time_hi):
    """Fuzzy-match one chapter's opening text against transcript in a time window."""
    target = normalize(opening)
    segs = [s for s in transcript if time_lo <= s["start"] <= time_hi]
    if not segs:
        return None

    best_score, best_time, best_text = 0, 0, ""
    for i in range(len(segs)):
        words = []
        for j in range(i, min(i+8, len(segs))):
            words.extend(segs[j]["text"].split())
            if len(words) >= 30:
                break
        window = normalize(" ".join(words[:30]))
        score = SequenceMatcher(None, target[:len(window)], window).ratio()
        if score > best_score:
            best_score, best_time, best_text = score, segs[i]["start"], " ".join(words[:25])

    if best_score < 0.35:
        return None
    return {"chapter_num": ch_num, "time": best_time, "text": best_text,
            "source": "epub", "score": best_score}


# ═════════════════════════════════════════════════════════════════════════════
# CHAPTERS.TXT OUTPUT
# ═════════════════════════════════════════════════════════════════════════════

def write_chapters_txt(hits, silences, total_duration, path="chapters.txt"):
    n_books = max((h.get("book", 1) for h in hits), default=1)

    with open(path, "w") as f:
        f.write("# M4B Chapter Markers (auto-detected)\n")
        f.write("# Format: START | END | TITLE\n")
        f.write(f"# Total duration: {fmt(total_duration)}\n#\n\n")

        for i, h in enumerate(hits):
            start = snap_to_silence(h["time"], silences)
            end = snap_to_silence(hits[i+1]["time"], silences) if i+1 < len(hits) else total_duration
            note = f"  # epub match ({h['score']:.2f})" if h.get("source") == "epub" else ""
            if n_books > 1 and "book" in h and "book_chapter" in h:
                title = f"Book {h['book']} Chapter {h['book_chapter']}"
            else:
                title = f"Chapter {h['chapter_num']}"
            f.write(f"{fmt(start)} | {fmt(end)} | {title}{note}\n")

    ok(f"Written: {path} ({len(hits)} chapters)")


# ═════════════════════════════════════════════════════════════════════════════
# MAIN
# ═════════════════════════════════════════════════════════════════════════════

def main():
    if len(sys.argv) < 2:
        print(f"{B}Usage:{N} detect_chapters.py <file.m4b> [file.epub] [--model=base]")
        sys.exit(1)

    audio, epub, model_size, model_dir = sys.argv[1], None, "base", "/data/models"
    for arg in sys.argv[2:]:
        if arg.startswith("--model="):     model_size = arg.split("=",1)[1]
        elif arg.startswith("--model-dir="): model_dir = arg.split("=",1)[1]
        elif arg.endswith(".epub"):          epub = arg

    # ── Validate inputs ──
    if not os.path.exists(audio):
        err(f"Audio not found: {audio}"); sys.exit(1)
    if epub and not os.path.exists(epub):
        err(f"Epub not found: {epub}"); sys.exit(1)

    total_duration = get_duration(audio)
    info(f"Audio duration: {fmt(total_duration)}")

    # ── Transcribe ──
    transcript, _ = transcribe(audio, model_dir, model_size)

    # ── Silences ──
    silences = find_silences(audio)

    # ── Find chapters from narrator ──
    hits = find_narrator_chapters(transcript)
    n_books = max((h.get("book", 1) for h in hits), default=1)

    # ── Determine what's missing (per-book if multi-book) ──
    # missing_keys is a list of identifiers for what's missing. For single-book
    # books these are just chapter numbers; for multi-book they're (book, ch) tuples.
    if hits and n_books == 1:
        found = {h["chapter_num"] for h in hits}
        missing_keys = sorted(set(range(min(found), max(found)+1)) - found)
    elif hits and n_books > 1:
        # Per-book gap detection
        per_book = {}
        for h in hits:
            per_book.setdefault(h["book"], set()).add(h["book_chapter"])
        missing_keys = []
        for bk, chs in sorted(per_book.items()):
            for c in sorted(set(range(min(chs), max(chs)+1)) - chs):
                missing_keys.append((bk, c))
    else:
        missing_keys = []

    # ── Fill gaps from epub ──
    filled = []  # list of keys we successfully filled

    if missing_keys and epub:
        warn(f"Missing from narrator: {missing_keys}")
        openings = extract_epub_openings(epub)
        epub_is_multi = bool(openings) and isinstance(next(iter(openings)), tuple)
        hits_by_time = sorted(hits, key=lambda h: h["time"])

        for key in missing_keys:
            # Resolve label + lookup key + search window depending on single/multi-book
            if n_books > 1:
                bk, ch = key
                lookup = (bk, ch) if epub_is_multi else ch
                label = f"Book {bk} Ch {ch}"
                lo, hi = 0.0, total_duration
                for h in hits_by_time:
                    if (h["book"], h["book_chapter"]) < (bk, ch):
                        lo = max(lo, h["time"])
                    elif (h["book"], h["book_chapter"]) > (bk, ch):
                        hi = min(hi, h["time"]); break
            else:
                ch = key
                lookup = ch
                label = f"Chapter {ch}"
                lo, hi = 0.0, total_duration
                for h in hits_by_time:
                    if h["chapter_num"] < ch:
                        lo = max(lo, h["time"])
                    elif h["chapter_num"] > ch:
                        hi = min(hi, h["time"]); break

            if lookup not in openings:
                warn(f"  {label}: not in epub")
                continue

            match = match_epub_to_transcript(label, openings[lookup], transcript, lo, hi)
            if not match:
                warn(f"  {label}: no confident match found in window {fmt(lo)}–{fmt(hi)}")
                continue

            new_hit = {
                "time":   match["time"],
                "text":   match["text"],
                "source": "epub",
                "score":  match["score"],
            }
            if n_books > 1:
                new_hit["book"] = bk
                new_hit["book_chapter"] = ch
            else:
                new_hit["chapter_num"] = ch
            hits.append(new_hit)
            filled.append(key)
            ok(f"  {label} at {fmt(match['time'])}  (epub, score={match['score']:.2f})")
            ok(f"           \"{match['text'][:60]}\"")

    elif missing_keys and not epub:
        warn(f"Missing chapters: {missing_keys}")
        warn("Provide an epub to fill gaps: detect <file.m4b> <file.epub>")

    elif not hits and epub:
        # No narrator hits — try all chapters from epub
        warn("No narrator hits. Trying all chapters from epub...")
        openings = extract_epub_openings(epub)
        epub_is_multi = bool(openings) and isinstance(next(iter(openings)), tuple)
        for key in sorted(openings):
            label = (f"Book {key[0]} Ch {key[1]}" if epub_is_multi else f"Chapter {key}")
            match = match_epub_to_transcript(label, openings[key], transcript, 0, total_duration)
            if match:
                new_hit = {"time": match["time"], "text": match["text"],
                           "source": "epub", "score": match["score"]}
                if epub_is_multi:
                    new_hit["book"], new_hit["book_chapter"] = key
                else:
                    new_hit["chapter_num"] = key
                hits.append(new_hit)
                ok(f"  {label} at {fmt(match['time'])}  (epub, score={match['score']:.2f})")

    # ── Sort, re-number globally for multi-book, output ──
    hits.sort(key=lambda h: h["time"])

    if not hits:
        err("No chapters found. Try --model=small for better accuracy.")
        sys.exit(1)

    # Recompute globally-sequential chapter_num after potential epub inserts
    if n_books > 1:
        for i, h in enumerate(hits):
            h["chapter_num"] = i + 1

    still_missing = [k for k in missing_keys if k not in filled]
    print()
    if still_missing:
        if n_books > 1:
            warn(f"Still missing {len(still_missing)} chapter(s) — add manually to chapters.txt:")
            for bk, c in still_missing:
                warn(f"  Book {bk} Chapter {c}")
        else:
            warn(f"Still missing: {still_missing} — add manually to chapters.txt")
    else:
        if n_books > 1:
            ok(f"All chapters found across {n_books} books ({len(hits)} total)")
        else:
            ok(f"All chapters 1–{len(hits)} found!")

    write_chapters_txt(hits, silences, total_duration)


if __name__ == "__main__":
    main()
