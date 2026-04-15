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
    """Search transcript for the narrator saying 'Chapter X'."""
    info("Searching for narrator chapter announcements...")
    hits = {}  # {chapter_num: {time, text}}

    for i, seg in enumerate(transcript):
        lo = seg["text"].lower().strip()

        for word, num in _NW.items():
            if re.search(r'\bchapter\s+' + re.escape(word) + r'\b', lo):
                t = seg["start"]
                if num not in hits or t < hits[num]["time"]:
                    hits[num] = {"chapter_num": num, "time": t, "text": seg["text"].strip(), "source": "narrator"}
                break

            # Cross-segment: previous ends with "chapter", current starts with number
            if i > 0:
                prev = transcript[i-1]["text"].lower().strip()
                if prev.endswith("chapter") and lo.startswith(word):
                    t = transcript[i-1]["start"]
                    if num not in hits or t < hits[num]["time"]:
                        hits[num] = {"chapter_num": num, "time": t,
                                     "text": transcript[i-1]["text"].strip()+" "+seg["text"].strip(),
                                     "source": "narrator"}
                    break

    results = sorted(hits.values(), key=lambda h: h["time"])
    if results:
        ok(f"Found {len(results)} narrator chapter announcements")
        for r in results:
            info(f"  Chapter {r['chapter_num']:>2} at {fmt(r['time'])}  \"{r['text'][:60]}\"")
    else:
        warn("No narrator chapter announcements found")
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


def extract_epub_openings(epub_path):
    """Return {chapter_num: first_30_words_of_body} for each chapter in the epub."""
    info("Extracting chapter openings from epub...")
    chapters = {}

    with zipfile.ZipFile(epub_path) as zf:
        for name in sorted(zf.namelist()):
            m = re.search(r'_c(\d+)[_.]', name)
            if not m:
                continue
            ch = int(m.group(1))

            p = _HTMLText()
            p.feed(zf.read(name).decode("utf-8", errors="replace"))

            # Grab first 30 words of real body text (skip short heading lines)
            words = []
            for line in p.get_text().split("\n"):
                line = line.strip()
                if not line or len(line.split()) < 4:
                    continue
                words.extend(line.split())
                if len(words) >= 30:
                    break

            if words:
                chapters[ch] = " ".join(words[:30])

    ok(f"Found openings for {len(chapters)} chapters in epub")
    return chapters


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
    with open(path, "w") as f:
        f.write("# M4B Chapter Markers (auto-detected)\n")
        f.write("# Format: START | END | TITLE\n")
        f.write(f"# Total duration: {fmt(total_duration)}\n#\n\n")

        for i, h in enumerate(hits):
            start = snap_to_silence(h["time"], silences)
            end = snap_to_silence(hits[i+1]["time"], silences) if i+1 < len(hits) else total_duration
            note = f"  # epub match ({h['score']:.2f})" if h["source"] == "epub" else ""
            f.write(f"{fmt(start)} | {fmt(end)} | Chapter {h['chapter_num']}{note}\n")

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
    found = {h["chapter_num"] for h in hits}

    # ── Determine what's missing ──
    if found:
        missing = sorted(set(range(min(found), max(found)+1)) - found)
    else:
        missing = []

    # ── Fill gaps from epub ──
    if missing and epub:
        warn(f"Missing from narrator: {missing}")
        openings = extract_epub_openings(epub)
        hits_by_time = sorted(hits, key=lambda h: h["time"])

        for ch in missing:
            if ch not in openings:
                warn(f"  Chapter {ch}: not in epub either")
                continue

            # Search window: between surrounding found chapters
            lo, hi = 0.0, total_duration
            for h in hits_by_time:
                if h["chapter_num"] < ch:
                    lo = max(lo, h["time"])
                elif h["chapter_num"] > ch:
                    hi = min(hi, h["time"])
                    break

            match = match_epub_to_transcript(ch, openings[ch], transcript, lo, hi)
            if match:
                hits.append(match)
                ok(f"  Chapter {ch:>2} at {fmt(match['time'])}  (epub, score={match['score']:.2f})")
                ok(f"           \"{match['text'][:60]}\"")
            else:
                warn(f"  Chapter {ch}: no confident match found")

    elif missing and not epub:
        warn(f"Missing chapters: {missing}")
        warn("Provide an epub to fill gaps: detect <file.m4b> <file.epub>")

    elif not found and epub:
        # No narrator hits — try all chapters from epub
        warn("No narrator hits. Trying all chapters from epub...")
        openings = extract_epub_openings(epub)
        for ch in sorted(openings):
            match = match_epub_to_transcript(ch, openings[ch], transcript, 0, total_duration)
            if match:
                hits.append(match)
                ok(f"  Chapter {ch:>2} at {fmt(match['time'])}  (epub, score={match['score']:.2f})")

    # ── Sort and output ──
    hits.sort(key=lambda h: h["time"])

    if not hits:
        err("No chapters found. Try --model=small for better accuracy.")
        sys.exit(1)

    all_nums = {h["chapter_num"] for h in hits}
    still_missing = sorted(set(range(min(all_nums), max(all_nums)+1)) - all_nums)
    print()
    if still_missing:
        warn(f"Still missing: {still_missing} — add manually to chapters.txt")
    else:
        ok(f"All chapters {min(all_nums)}–{max(all_nums)} found!")

    write_chapters_txt(hits, silences, total_duration)


if __name__ == "__main__":
    main()
