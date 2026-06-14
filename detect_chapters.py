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
                "ffmpeg","-y","-v","error",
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
    cache_path = os.path.splitext(audio_path)[0] + "_silences.json"

    if os.path.exists(cache_path):
        with open(cache_path) as f:
            silences = json.load(f)
        info(f"Loaded cached silences ({len(silences)} silences)")
        return silences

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

    with open(cache_path, "w") as f:
        json.dump(silences, f)

    ok(f"Found {len(silences)} silences (cached to {os.path.basename(cache_path)})")
    return silences


def find_front_matter(transcript, before_time):
    """Find front-matter sections (Foreword, Prologue, Introduction, etc.) that
    occur before the first real chapter. Returns a list of hits with `title`
    set to a human-readable section name.

    Filter rule: a keyword matches if it appears either at the start of a
    segment OR immediately after sentence-ending punctuation (``.`` ``!`` ``?``).
    This distinguishes real announcements ("Prologue. Concerning Hobbits..."
    or "...accessory volume. Prologue.") from prose mentions ("the prologue
    of the book", "in the introduction to his Herb Law").

    When a keyword appears mid-segment, the time of the announcement is
    interpolated from the keyword's character position within the segment
    text (using the segment's start and end timestamps from whisper).

    Notable: ``Forward`` is treated as a transcription variant of ``Foreword``
    — whisper frequently writes the homophone for this word.

    If the earliest detected section isn't near 0, prepends an "Opening
    Credits" hit (not "Introduction" — avoids name collision). Falls back
    to a single "Front Matter" hit at 0 if nothing matches.
    """
    info("Searching for front-matter sections before first chapter...")

    keywords = [
        (r"note\s+on\s+the\s+text",         "Note on the Text"),
        (r"author['\u2019]s\s+note",        "Author's Note"),
        (r"translator['\u2019]s\s+note",    "Translator's Note"),
        (r"preface",                         "Preface"),
        # Whisper often transcribes "Foreword" as the homophone "Forward".
        (r"(?:foreword|forward)",            "Foreword"),
        (r"prologue",                        "Prologue"),
        (r"introduction",                    "Introduction"),
    ]
    pats = [(re.compile(r"\b" + k + r"\b", re.IGNORECASE), name)
            for k, name in keywords]

    # Diagnostic dump — even when something matches, useful to see all
    # keyword-containing segments in the gap.
    diagnostic = []
    any_kw = re.compile(
        r"\b(?:foreword|forward|prologue|preface|introduction|"
        r"note\s+on\s+the\s+text|author['\u2019]s\s+note)\b",
        re.IGNORECASE,
    )

    def is_announcement(text, m):
        """True if the keyword match `m` in `text` looks like a real
        announcement (segment-initial or following sentence punctuation),
        not a prose mention."""
        if m.start() == 0:
            return True
        before = text[:m.start()].rstrip()
        if before and before[-1] in ".!?":
            return True
        return False

    def estimate_time(seg, kw_pos):
        """Interpolate time within segment from keyword's character position."""
        start = seg["start"]
        end = seg.get("end", start)
        text = seg.get("text", "")
        if end > start and text and kw_pos < len(text):
            return start + (kw_pos / len(text)) * (end - start)
        return start

    found = {}  # name -> (time, matched_text)
    for seg in transcript:
        if seg["start"] >= before_time:
            break
        text = seg["text"].strip()

        if len(diagnostic) < 10 and any_kw.search(text):
            diagnostic.append((seg["start"], text[:80]))

        for pat, name in pats:
            if name in found:
                continue
            for m in pat.finditer(text):
                if is_announcement(text, m):
                    t = estimate_time(seg, m.start())
                    # Highlight the matched region in the snippet
                    snippet_start = max(0, m.start() - 15)
                    snippet = text[snippet_start:m.start() + 45]
                    found[name] = (t, snippet)
                    break  # first announcement-shaped match wins

    items = sorted(found.items(), key=lambda x: x[1][0])

    if items and items[0][1][0] > 30:
        items.insert(0, ("Opening Credits", (0.0, "")))
    elif not items and before_time > 30:
        items = [("Front Matter", (0.0, ""))]

    if items:
        ok(f"Front matter: {len(items)} section(s)")
        for name, (t, snippet) in items:
            if snippet:
                info(f"  {name} at {fmt(t)}  \"{snippet}\"")
            else:
                info(f"  {name} at {fmt(t)}")
    else:
        info("  (no significant front matter)")

    if diagnostic:
        info("  --- diagnostic: segments in this window containing keywords ---")
        for t, snippet in diagnostic:
            info(f"    {fmt(t)}  \"{snippet}\"")

    return [{"time": t, "title": name, "source": "narrator"}
            for name, (t, _) in items]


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
    """Extracts body text from an HTML/XHTML document.

    Preserves a minimal record of structural headings (h1-h6) so callers can
    look for chapter/book markers only in real headings, not in body prose
    where references like "in Chapter 4..." would cause false positives.
    """
    _HEADINGS = {"h1","h2","h3","h4","h5","h6"}

    def __init__(self):
        super().__init__()
        self._out, self._skip = [], False
        self.headings = []        # ordered list of heading text strings
        self._h_depth = 0
        self._h_buf = []
    def handle_starttag(self, tag, attrs):
        if tag in ("script","style"): self._skip = True
        if tag in ("p","div","br") or tag in self._HEADINGS:
            self._out.append("\n")
        if tag in self._HEADINGS:
            self._h_depth += 1
            self._h_buf = []
    def handle_endtag(self, tag):
        if tag in ("script","style"): self._skip = False
        if tag in self._HEADINGS:
            text = " ".join("".join(self._h_buf).split())
            if text:
                self.headings.append(text)
            self._h_depth = max(0, self._h_depth - 1)
            self._h_buf = []
    def handle_data(self, data):
        if self._skip: return
        if self._h_depth > 0:
            self._h_buf.append(data)
        self._out.append(data)
    def get_text(self): return "".join(self._out)


def _epub_doc_parse(zf, name):
    """Read one file from the zip and parse it. Returns (headings, body_text)."""
    try:
        raw = zf.read(name).decode("utf-8", errors="replace")
    except (KeyError, UnicodeDecodeError):
        return [], ""
    p = _HTMLText()
    p.feed(raw)
    return p.headings, p.get_text()


def _epub_spine_docs(zf):
    """Walk the EPUB spine. Returns list of (name, headings, body_text).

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
        out = []
        for n in sorted(zf.namelist()):
            if n.lower().endswith((".xhtml", ".html", ".htm")):
                hs, body = _epub_doc_parse(zf, n)
                out.append((n, hs, body))
        return out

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
        hs, body = _epub_doc_parse(zf, full)
        docs.append((full, hs, body))
    return docs


# ── EPUB Table of Contents parsing ────────────────────────────────────────────
# Two TOC formats coexist in the EPUB world:
#   EPUB 2: toc.ncx (XML)            — nested <navPoint> tree
#   EPUB 3: nav.xhtml (XHTML)        — nested <ol><li><a> tree
# Both encode an ordered, possibly hierarchical list of (title, href) pointing
# into spine documents. We extract this list with depth info so book/chapter
# hierarchy can be reconstructed.

class _NCXParser(HTMLParser):
    """Walk a toc.ncx file and collect (depth, title, href) tuples in pre-order
    (parents emitted before their children — the natural reading order)."""
    def __init__(self):
        super().__init__()
        self.entries = []        # list of [depth, title, src] in pre-order
        self._stack = []         # indices into self.entries for ancestors
        self._captured = []      # has the title for each ancestor been captured?
        self.depth = 0
        self._in_text = False
    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "navpoint":
            self.depth += 1
            self.entries.append([self.depth, "", ""])
            self._stack.append(len(self.entries) - 1)
            self._captured.append(False)
        elif t == "text":
            self._in_text = True
        elif t == "content" and self._stack:
            d = dict(attrs)
            self.entries[self._stack[-1]][2] = d.get("src", "")
    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "text":
            self._in_text = False
            if self._captured and not self._captured[-1]:
                self._captured[-1] = True
        elif t == "navpoint" and self._stack:
            self._stack.pop()
            self._captured.pop()
            self.depth -= 1
    def handle_data(self, data):
        if not self._in_text or not self._stack:
            return
        if self._captured and not self._captured[-1]:
            self.entries[self._stack[-1]][1] += data

    def cleaned(self):
        return [(d, " ".join(t.split()), h) for d, t, h in self.entries]


class _NavXhtmlParser(HTMLParser):
    """Walk an EPUB 3 nav.xhtml's toc <nav> and collect (depth, title, href)."""
    def __init__(self):
        super().__init__()
        self.entries = []
        self._in_toc = False                # are we inside <nav epub:type="toc">?
        self._ol_depth = 0                  # nesting depth within toc
        self._cur_href = None
        self._cur_text = []
        self._in_anchor = False
    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        d = dict(attrs)
        if t == "nav":
            # EPUB 3 marks the toc with epub:type="toc"
            if d.get("epub:type", "").strip() == "toc" or "toc" in (d.get("id") or "").lower():
                self._in_toc = True
        elif self._in_toc and t == "ol":
            self._ol_depth += 1
        elif self._in_toc and t == "a":
            self._in_anchor = True
            self._cur_href = d.get("href", "")
            self._cur_text = []
    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "nav" and self._in_toc:
            self._in_toc = False
        elif self._in_toc and t == "ol":
            self._ol_depth = max(0, self._ol_depth - 1)
        elif self._in_toc and t == "a" and self._in_anchor:
            title = " ".join("".join(self._cur_text).split())
            self.entries.append((self._ol_depth, title, self._cur_href or ""))
            self._in_anchor = False
            self._cur_href = None
            self._cur_text = []
    def handle_data(self, data):
        if self._in_anchor:
            self._cur_text.append(data)


def _parse_epub_toc(zf):
    """Try to parse the EPUB's table of contents. Returns [(depth, title, href), ...].

    Searches for toc.ncx first (universally supported), then nav.xhtml (EPUB 3).
    href values are resolved to full archive paths.
    """
    # Locate via OPF
    opf_path, ncx_href, nav_href = None, None, None
    try:
        container = zf.read("META-INF/container.xml").decode("utf-8", errors="replace")
        m = re.search(r'full-path="([^"]+)"', container)
        if m:
            opf_path = m.group(1)
    except KeyError:
        pass
    if not opf_path:
        for cand in ("content.opf", "OEBPS/content.opf", "OPS/content.opf"):
            try:
                zf.read(cand); opf_path = cand; break
            except KeyError:
                continue
    if not opf_path:
        return []

    try:
        opf = zf.read(opf_path).decode("utf-8", errors="replace")
    except KeyError:
        return []
    opf_dir = os.path.dirname(opf_path)

    # ncx: <spine toc="ncx_id">  + <item id="ncx_id" href="...">
    spine_m = re.search(r'<spine\b[^>]*\btoc="([^"]+)"', opf)
    if spine_m:
        ncx_id = spine_m.group(1)
        href_m = re.search(
            r'<item\b[^>]*\bid="' + re.escape(ncx_id) + r'"[^>]*\bhref="([^"]+)"', opf
        ) or re.search(
            r'<item\b[^>]*\bhref="([^"]+)"[^>]*\bid="' + re.escape(ncx_id) + r'"', opf
        )
        if href_m:
            ncx_href = href_m.group(1)

    # EPUB 3 nav: <item properties="nav" href="...">
    nav_m = re.search(r'<item\b[^>]*\bproperties="[^"]*\bnav\b[^"]*"[^>]*\bhref="([^"]+)"', opf)
    if not nav_m:
        nav_m = re.search(r'<item\b[^>]*\bhref="([^"]+)"[^>]*\bproperties="[^"]*\bnav\b[^"]*"', opf)
    if nav_m:
        nav_href = nav_m.group(1)

    def _resolve(href):
        full = os.path.normpath(os.path.join(opf_dir, href)) if opf_dir else href
        return full.replace("\\", "/")

    # Try NCX
    if ncx_href:
        ncx_path = _resolve(ncx_href)
        try:
            ncx_text = zf.read(ncx_path).decode("utf-8", errors="replace")
            p = _NCXParser(); p.feed(ncx_text)
            entries = p.cleaned()
            if entries:
                ncx_dir = os.path.dirname(ncx_path)
                return [(d, t, _resolve_from(ncx_dir, h)) for (d, t, h) in entries]
        except KeyError:
            pass

    # Try EPUB 3 nav
    if nav_href:
        nav_path = _resolve(nav_href)
        try:
            nav_text = zf.read(nav_path).decode("utf-8", errors="replace")
            p = _NavXhtmlParser(); p.feed(nav_text)
            if p.entries:
                nav_dir = os.path.dirname(nav_path)
                return [(d, t, _resolve_from(nav_dir, h)) for (d, t, h) in p.entries]
        except KeyError:
            pass

    return []


def _resolve_from(base_dir, href):
    """Resolve an href relative to base_dir, stripping any #fragment."""
    href = href.split("#", 1)[0]
    if not href:
        return ""
    full = os.path.normpath(os.path.join(base_dir, href)) if base_dir else href
    return full.replace("\\", "/")


def extract_epub_openings(epub_path, titles_out=None):
    r"""Extract chapter opening text from an EPUB, handling multi-book structures.

    If titles_out is a dict, fills it with {(book, ch): title_from_toc}.

    Returns:
      - {(book, chapter): opening_text}  for multi-book epubs (e.g., FOTR)
      - {chapter: opening_text}          for single-book epubs (back-compat)

    Strategy (try in order, use the first one that returns chapters):
      1. TOC-based: parse toc.ncx or nav.xhtml — most robust, the canonical source
         of chapter structure in every EPUB.
      2. Heading-based: search <h1>–<h6> tags in spine documents.
      3. Filename-regex: legacy fallback, looks for ``_c\d+[_.]`` in filenames.
    """
    info("Extracting chapter openings from epub...")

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
    book_re = re.compile(r"\b(?:Book|Part|Volume)\s+" + num_pat + r"\b", re.IGNORECASE)
    chap_re = re.compile(r"\bChapter\s+" + num_pat + r"\b", re.IGNORECASE)

    def extract_opening_words(body, heading_lines=()):
        """Pull first ~30 words of real prose from body text."""
        words = []
        for line in body.split("\n"):
            line = line.strip()
            if not line or len(line.split()) < 4:
                continue
            if line in heading_lines:
                continue
            if re.match(r"^\s*(chapter|book|part|volume)\s+", line, re.IGNORECASE):
                continue
            words.extend(line.split())
            if len(words) >= 30:
                break
        return " ".join(words[:30]) if words else ""

    out = {}

    # ─── Strategy 1: TOC (toc.ncx or nav.xhtml) ───────────────────────────────
    with zipfile.ZipFile(epub_path) as zf:
        toc = _parse_epub_toc(zf)

        if toc:
            info(f"  TOC has {len(toc)} entries")
            book, prev_ch = 1, 0
            seen_explicit_book = False
            last_book_depth = None   # depth of most recent Book/Part entry, if any

            for depth, title, href in toc:
                if not href:
                    continue

                bm = book_re.search(title)
                cm = chap_re.search(title)
                book_only = bool(bm) and not cm

                if bm:
                    bn = parse_num(bm.group(1))
                    if bn is not None and (bn != book or not seen_explicit_book):
                        book = bn
                        prev_ch = 0
                        seen_explicit_book = True
                    last_book_depth = depth

                if book_only:
                    continue  # book-section header, not a chapter

                # Decide whether this entry is a chapter:
                #   - explicit "Chapter N" in title, OR
                #   - nested under a book marker (depth > last_book_depth)
                # Otherwise treat as front matter and skip.
                if cm:
                    cn = parse_num(cm.group(1)) or (prev_ch + 1)
                elif last_book_depth is not None and depth > last_book_depth:
                    cn = prev_ch + 1
                else:
                    continue  # front matter (foreword, copyright, etc.)

                if cn <= prev_ch and prev_ch > 0 and not bm:
                    book += 1
                    prev_ch = 0
                prev_ch = cn

                try:
                    _, body = _epub_doc_parse(zf, href)
                except Exception:
                    body = ""
                if not body:
                    continue
                opening = extract_opening_words(body)
                if opening:
                    out[(book, cn)] = opening
                    if titles_out is not None:
                        titles_out[(book, cn)] = title
                    info(f"  TOC: \"{title[:50]}\" → Book {book} Ch {cn}")

        # ─── Strategy 2: heading-based (only if TOC produced nothing) ─────────
        if not out:
            warn("TOC parsing found no chapters; trying heading-based detection")
            spine = _epub_spine_docs(zf)
            book, prev_ch = 1, 0
            seen_explicit_book = False
            skipped = 0
            for name, headings, body in spine:
                if not body or len(body.strip()) < 200:
                    skipped += 1; continue
                book_num, chap_num = None, None
                for h in headings:
                    if book_num is None:
                        bm = book_re.search(h)
                        if bm: book_num = parse_num(bm.group(1))
                    if chap_num is None:
                        cm = chap_re.search(h)
                        if cm: chap_num = parse_num(cm.group(1))
                    if book_num is not None and chap_num is not None:
                        break
                if book_num is not None and (book_num != book or not seen_explicit_book):
                    book = book_num; prev_ch = 0; seen_explicit_book = True
                if chap_num is None:
                    skipped += 1; continue
                if chap_num <= prev_ch and prev_ch > 0 and book_num is None:
                    book += 1
                prev_ch = chap_num
                hl = {h.strip() for h in headings}
                opening = extract_opening_words(body, hl)
                if opening:
                    out[(book, chap_num)] = opening
                    if titles_out is not None:
                        # Use the heading that contained the chapter number
                        ch_heading = next((h for h in headings if chap_re.search(h)), None)
                        if ch_heading:
                            titles_out[(book, chap_num)] = ch_heading.strip()
                    info(f"  Heading: {os.path.basename(name)} → Book {book} Ch {chap_num}")
            if skipped:
                info(f"  Skipped {skipped} non-chapter document(s)")

        # ─── Strategy 3: filename regex (last resort) ─────────────────────────
        if not out:
            warn("Heading detection also found nothing; trying filename regex")
            for name in sorted(zf.namelist()):
                m = re.search(r"_c(\d+)[_.]", name)
                if not m:
                    continue
                ch = int(m.group(1))
                _, body = _epub_doc_parse(zf, name)
                opening = extract_opening_words(body)
                if opening:
                    out[(1, ch)] = opening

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
# AUDIT — refine each boundary with high-accuracy word-level transcription
# ═════════════════════════════════════════════════════════════════════════════

def _audit_anchor(h):
    """Return the lowercase anchor word to search for around a boundary, or
    None if the hit shouldn't be audited (placeholders, etc.)."""
    if "title" in h:
        t = h["title"].lower()
        if t in ("opening credits", "front matter"):
            return None  # placeholders at t=0 — nothing to anchor on
        return t.split()[0]  # "Note on the Text" → "note"
    return "chapter"  # every actual chapter has "Chapter N" spoken at its start


def _audit_label(h):
    """Human-readable label for logging."""
    if "title" in h:
        return h["title"]
    if "book" in h and "book_chapter" in h:
        return f"Book {h['book']} Ch {h['book_chapter']}"
    return f"Chapter {h.get('chapter_num', '?')}"


def _find_anchor_time(segments, anchor, window_offset, current_t):
    """Among all whole-word occurrences of the anchor (and known variants)
    in the audited segments' word_timestamps, return the absolute time of
    the one closest to `current_t`. Returns None if nothing matches."""
    variants = {anchor}
    if anchor == "foreword":
        variants.add("forward")  # whisper homophone — same as the main detector

    candidates = []
    for seg in segments:
        for word in (seg.words or []):
            w = word.word.strip().lower().strip(".,;:!?\"'`-")
            if w in variants:
                candidates.append(window_offset + word.start)

    if not candidates:
        return None
    return min(candidates, key=lambda t: abs(t - current_t))


def audit_boundaries(hits, audio_path, model_dir,
                     audit_model="large-v3-turbo",
                     window_before=30, window_after=60):
    """For each chapter hit, re-transcribe a small window around its current
    boundary with a high-accuracy model + word-level timestamps, then shift
    `hit["time"]` to the precise onset of the anchor word ("chapter",
    "foreword", "prologue", ...).

    Placeholders at t < 1.0 (Opening Credits / Front Matter at 0:00) are
    skipped — there's no anchor word to align them to.

    Audit failures (anchor not found, ffmpeg or transcribe error) leave the
    original boundary untouched and log a warning. Worst case: audit is a
    no-op for that boundary.
    """
    from faster_whisper import WhisperModel

    targets = [h for h in hits
               if h["time"] >= 1.0 and _audit_anchor(h) is not None]
    if not targets:
        info("Audit: nothing to refine")
        return

    info(f"Auditing {len(targets)} boundaries with model '{audit_model}' "
         f"(window -{window_before}s / +{window_after}s)...")

    local = os.path.join(model_dir, audit_model)
    model_ref = local if os.path.isdir(local) else audit_model
    if model_ref == audit_model:
        approx_sizes = {
            "tiny": "75 MB", "base": "145 MB", "small": "488 MB",
            "medium": "1.5 GB", "large-v3-turbo": "1.6 GB",
            "large-v3": "3.0 GB", "large-v2": "3.0 GB",
        }
        size = approx_sizes.get(audit_model, "varies")
        info(f"  Downloading audit model '{audit_model}' (one-time, ~{size})...")
    model = WhisperModel(model_ref, device="cpu", compute_type="int8",
                         download_root=model_dir)

    tmp = tempfile.mkdtemp(prefix="m4b_audit_")
    shifts = []
    try:
        for h in targets:
            old_time = h["time"]
            anchor = _audit_anchor(h)
            label = _audit_label(h)

            start_s = max(0.0, old_time - window_before)
            dur_s = window_before + window_after
            wav = os.path.join(tmp, "win.wav")

            try:
                subprocess.run([
                    "ffmpeg", "-y", "-v", "quiet",
                    "-ss", str(start_s), "-t", str(dur_s),
                    "-i", audio_path,
                    "-ar", "16000", "-ac", "1", "-f", "wav", wav,
                ], check=True, stderr=subprocess.DEVNULL)
            except subprocess.CalledProcessError:
                warn(f"  {label}: ffmpeg extract failed, keeping {fmt(old_time)}")
                continue

            try:
                segs_gen, _ = model.transcribe(
                    wav, language="en", beam_size=1, word_timestamps=True,
                )
                segments = list(segs_gen)  # materialize generator
            except Exception as e:
                warn(f"  {label}: transcribe failed ({e}), keeping {fmt(old_time)}")
                if os.path.exists(wav):
                    os.remove(wav)
                continue

            if os.path.exists(wav):
                os.remove(wav)

            new_time = _find_anchor_time(segments, anchor, start_s, old_time)

            if new_time is None:
                warn(f"  {label}: anchor '{anchor}' not found in window, "
                     f"keeping {fmt(old_time)}")
                continue

            delta = new_time - old_time
            shifts.append(delta)
            h["time"] = new_time
            sign = "+" if delta >= 0 else ""
            info(f"  {label}: {fmt(old_time)} → {fmt(new_time)}  "
                 f"({sign}{delta:.2f}s)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if shifts:
        import statistics
        mean_abs = statistics.mean(abs(s) for s in shifts)
        max_abs = max(abs(s) for s in shifts)
        ok(f"Audit complete: {len(shifts)} boundaries refined  "
           f"(mean |shift| {mean_abs:.2f}s, max {max_abs:.2f}s)")
    else:
        info("Audit complete: no boundaries shifted")


# ═════════════════════════════════════════════════════════════════════════════
# CHAPTERS.TXT OUTPUT
# ═════════════════════════════════════════════════════════════════════════════

def write_chapters_txt(hits, silences, total_duration, path="chapters.txt",
                       epub_titles=None):
    n_books = max((h.get("book", 1) for h in hits), default=1)

    with open(path, "w") as f:
        f.write("# M4B Chapter Markers (auto-detected)\n")
        f.write("# Format: START | END | TITLE\n")
        f.write(f"# Total duration: {fmt(total_duration)}\n#\n\n")

        for i, h in enumerate(hits):
            start = snap_to_silence(h["time"], silences)
            end = snap_to_silence(hits[i+1]["time"], silences) if i+1 < len(hits) else total_duration
            note = f"  # epub match ({h['score']:.2f})" if h.get("source") == "epub" else ""

            if "title" in h:
                # Front matter (Foreword, Prologue, etc.)
                title = h["title"]
            elif epub_titles:
                # Look up title from epub TOC
                bk = h.get("book", 1)
                bc = h.get("book_chapter", h.get("chapter_num"))
                toc_title = epub_titles.get((bk, bc))
                if toc_title:
                    if n_books > 1:
                        title = f"Book {bk} - {toc_title}"
                    else:
                        title = toc_title
                elif n_books > 1:
                    title = f"Book {bk} Chapter {bc}"
                else:
                    title = f"Chapter {h['chapter_num']}"
            elif n_books > 1 and "book" in h and "book_chapter" in h:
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
        print(f"{B}Usage:{N} detect_chapters.py <file.m4b> [file.epub] "
              f"[--model=base] [--audit-model=small] [--no-audit]")
        sys.exit(1)

    audio, epub = sys.argv[1], None
    model_size, model_dir = "base", "/data/models"
    audit_model, do_audit = "small", True
    for arg in sys.argv[2:]:
        if   arg.startswith("--model="):       model_size  = arg.split("=",1)[1]
        elif arg.startswith("--model-dir="):   model_dir   = arg.split("=",1)[1]
        elif arg.startswith("--audit-model="): audit_model = arg.split("=",1)[1]
        elif arg == "--no-audit":              do_audit    = False
        elif arg.endswith(".epub"):            epub        = arg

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

    # ── Parse epub (if provided) as authoritative source of chapter structure ──
    openings = None
    epub_is_multi = False
    epub_titles = {}
    if epub:
        openings = extract_epub_openings(epub, titles_out=epub_titles)
        epub_is_multi = bool(openings) and isinstance(next(iter(openings)), tuple)

    # ── Determine what's missing ──
    n_books = max((h.get("book", 1) for h in hits), default=1)

    if openings:
        # Epub is the source of truth for expected chapters.
        epub_keys = sorted(openings.keys())

        if epub_is_multi:
            epub_books = sorted(set(k[0] for k in epub_keys))
            narrator_books = sorted(set(h.get("book", 1) for h in hits)) if hits else []

            # Align narrator book numbers (relative: 1,2,...) with epub book
            # numbers (could be absolute: 3,4,... for e.g. Two Towers)
            book_map = dict(zip(narrator_books, epub_books))
            for h in hits:
                h["book"] = book_map.get(h.get("book", 1), h.get("book", 1))

            n_books = max(k[0] for k in epub_keys)
            found_keys = {(h["book"], h.get("book_chapter", h.get("chapter_num")))
                          for h in hits if "book" in h}
            missing_keys = sorted(set(epub_keys) - found_keys)
        else:
            found = {h.get("chapter_num") for h in hits} if hits else set()
            missing_keys = sorted(set(epub_keys) - found)
    else:
        # No epub: detect gaps within narrator-found range
        if hits and n_books == 1:
            found = {h["chapter_num"] for h in hits}
            missing_keys = sorted(set(range(min(found), max(found)+1)) - found)
        elif hits and n_books > 1:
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
    filled = []

    if missing_keys and openings:
        warn(f"Missing from narrator: {len(missing_keys)} chapter(s)")
        hits_by_time = sorted(hits, key=lambda h: h["time"])

        for key in missing_keys:
            if epub_is_multi:
                bk, ch = key
                label = f"Book {bk} Ch {ch}"
                lo, hi = 0.0, total_duration
                for h in hits_by_time:
                    hk = (h.get("book", 0), h.get("book_chapter", 0))
                    if hk < (bk, ch):
                        lo = max(lo, h["time"])
                    elif hk > (bk, ch):
                        hi = min(hi, h["time"]); break
                lookup = key
            else:
                ch = key
                label = f"Chapter {ch}"
                lo, hi = 0.0, total_duration
                for h in hits_by_time:
                    cn = h.get("chapter_num", 0)
                    if cn < ch:
                        lo = max(lo, h["time"])
                    elif cn > ch:
                        hi = min(hi, h["time"]); break
                lookup = key

            if lookup not in openings:
                warn(f"  {label}: not in epub")
                continue

            match = match_epub_to_transcript(label, openings[lookup], transcript, lo, hi)
            if not match:
                warn(f"  {label}: no confident match in window {fmt(lo)}–{fmt(hi)}")
                continue

            new_hit = {
                "time":   match["time"],
                "text":   match["text"],
                "source": "epub",
                "score":  match["score"],
            }
            if epub_is_multi:
                new_hit["book"] = bk
                new_hit["book_chapter"] = ch
            else:
                new_hit["chapter_num"] = ch
            hits.append(new_hit)
            filled.append(key)
            ok(f"  {label} at {fmt(match['time'])}  (epub, score={match['score']:.2f})")
            ok(f"           \"{match['text'][:60]}\"")

    elif missing_keys and not openings:
        warn(f"Missing chapters: {missing_keys}")
        warn("Provide an epub to fill gaps: detect <file.m4b> <file.epub>")

    # ── Detect front matter (Foreword, Prologue, etc.) before first chapter ──
    if hits:
        first_time = min(h["time"] for h in hits)
        if first_time > 30:
            front_hits = find_front_matter(transcript, first_time)
            hits.extend(front_hits)

    # ── Sort, re-number globally for multi-book, output ──
    hits.sort(key=lambda h: h["time"])

    if not hits:
        err("No chapters found. Try --model=small for better accuracy.")
        sys.exit(1)

    # ── Audit: refine each boundary with high-accuracy word-level timestamps ──
    if do_audit:
        print()
        audit_boundaries(hits, audio, model_dir, audit_model=audit_model)
        hits.sort(key=lambda h: h["time"])  # in case audit shifted hits across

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

    write_chapters_txt(hits, silences, total_duration, epub_titles=epub_titles)


if __name__ == "__main__":
    main()
