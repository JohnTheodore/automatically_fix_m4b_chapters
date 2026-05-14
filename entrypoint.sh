#!/usr/bin/env bash
set -euo pipefail

# ── Logging ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYAN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
err()   { echo -e "${RED}[ERROR]${NC} $*" >&2; }

# ── Parse arguments flexibly (by type, not position) ──────────────────────────
# Recognized:
#   *.m4b         → audiobook file
#   *.epub        → epub for gap-filling
#   analyze|detect|edit|repair → action
#   anything else → forwarded to detect_chapters.py (e.g. --model=small)
M4B_FILE=""
EPUB_FILE=""
ACTION=""
EXTRA_ARGS=()

for arg in "$@"; do
    case "$arg" in
        *.m4b|*.M4B)                 M4B_FILE="$arg" ;;
        *.epub|*.EPUB)               EPUB_FILE="$arg" ;;
        analyze|detect|edit|repair)  ACTION="$arg" ;;
        -h|--help|help)
            echo -e "${BOLD}Usage:${NC} [file.m4b] [action] [file.epub] [--model=base]"
            echo ""
            echo "  All arguments are optional. With no args, this finds the .m4b"
            echo "  (and optionally .epub) in the current directory and runs detect."
            echo ""
            echo "  Actions:"
            echo "    detect   — Auto-detect chapters, then remux (default)"
            echo "    analyze  — Show current chapter metadata"
            echo "    edit     — Generate editable chapters.txt"
            echo "    repair   — Apply a hand-edited chapters.txt and remux"
            echo ""
            echo "  Examples:"
            echo "    (no args)                    # auto-find m4b + epub, detect"
            echo "    analyze                      # auto-find m4b, just analyze"
            echo "    book.m4b detect book.epub    # explicit"
            exit 0
            ;;
        *)                           EXTRA_ARGS+=("$arg") ;;
    esac
done

# ── Auto-detect m4b in /data if not provided ──────────────────────────────────
if [[ -z "$M4B_FILE" ]]; then
    shopt -s nullglob nocaseglob
    all_m4bs=( *.m4b )
    shopt -u nullglob nocaseglob
    # Exclude our own outputs so re-runs don't trip on the previous result
    matches=()
    shopt -s nocasematch
    for f in "${all_m4bs[@]}"; do
        [[ "$f" == *_fixed.m4b ]] && continue
        matches+=( "$f" )
    done
    shopt -u nocasematch
    case ${#matches[@]} in
        0)
            err "No .m4b file found in current directory."
            err "Mount a directory containing one, or pass the filename explicitly."
            exit 1
            ;;
        1)
            M4B_FILE="${matches[0]}"
            info "Found m4b: $M4B_FILE"
            ;;
        *)
            err "Multiple .m4b files found — please specify which one:"
            printf '         %s\n' "${matches[@]}" >&2
            exit 1
            ;;
    esac
fi

# ── Default action ────────────────────────────────────────────────────────────
ACTION="${ACTION:-detect}"

# ── Auto-detect epub (only relevant for `detect`) ─────────────────────────────
if [[ "$ACTION" == "detect" && -z "$EPUB_FILE" ]]; then
    shopt -s nullglob nocaseglob
    epubs=( *.epub )
    shopt -u nullglob nocaseglob
    case ${#epubs[@]} in
        0)
            info "No .epub found — narrator-only detection."
            ;;
        1)
            EPUB_FILE="${epubs[0]}"
            info "Found epub: $EPUB_FILE"
            ;;
        *)
            warn "Multiple .epub files found — using narrator-only detection."
            warn "Pass one explicitly to enable epub gap-filling:"
            printf '         %s\n' "${epubs[@]}" >&2
            ;;
    esac
fi

# ── Hand the epub through to detect_chapters.py as a positional arg ───────────
if [[ -n "$EPUB_FILE" ]]; then
    EXTRA_ARGS=( "$EPUB_FILE" "${EXTRA_ARGS[@]}" )
fi

if [[ ! -f "$M4B_FILE" ]]; then
    err "File not found: $M4B_FILE"
    exit 1
fi

BASENAME="$(basename "$M4B_FILE" .m4b)"

# ═════════════════════════════════════════════════════════════════════════════
# Shared: apply chapters.txt → remux → verify
# ═════════════════════════════════════════════════════════════════════════════

do_repair() {
    local m4b="$1"
    local base="$2"
    local ffmeta="${base}_ffmetadata.txt"
    local output="${base}_fixed.m4b"

    if [[ ! -f "chapters.txt" ]]; then
        err "chapters.txt not found."
        return 1
    fi

    # Convert chapters.txt → ffmetadata
    python3 << 'PYEOF'
import sys

def to_ms(t):
    p = t.strip().replace(",",".").split(":")
    if len(p)==3:   s = int(p[0])*3600 + int(p[1])*60 + float(p[2])
    elif len(p)==2: s = int(p[0])*60 + float(p[1])
    else:           s = float(p[0])
    return int(s * 1000)

chapters = []
with open("chapters.txt") as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "  #" in line:
            line = line[:line.index("  #")]
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3:
            print(f"WARN: skipping: {line}", file=sys.stderr)
            continue
        chapters.append({"start": to_ms(parts[0]), "end": to_ms(parts[1]), "title": parts[2]})

if not chapters:
    print("ERROR: no chapters parsed", file=sys.stderr)
    sys.exit(1)

with open("FFMETA", "w") as out:
    out.write(";FFMETADATA1\n\n")
    for ch in chapters:
        out.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={ch['start']}\nEND={ch['end']}\ntitle={ch['title']}\n\n")

print(f"{len(chapters)} chapter(s) ready")
PYEOF

    # Patch the filename into the generated metadata file
    # (heredoc can't interpolate bash vars, so we write to "FFMETA" then rename)
    mv FFMETA "$ffmeta"

    info "Remuxing → $output"
    ffmpeg \
        -i "$m4b" \
        -i "$ffmeta" \
        -map_metadata 1 \
        -map_chapters 1 \
        -map 0:a \
        -map "0:v?" \
        -c copy \
        -f mp4 \
        "$output" \
        -y \
        -v warning -stats

    echo ""
    ok "Created: $output"

    # Verify
    info "Verifying..."
    ffprobe -i "$output" -print_format json -show_chapters -v quiet \
        | python3 -c "
import json, sys
data = json.load(sys.stdin)
chs = data.get('chapters', [])
fmt = lambda t: f'{int(t//3600):02d}:{int((t%3600)//60):02d}:{t%60:06.3f}'
print(f'\033[1m{\"#\":>3}  {\"Start\":>12}  {\"End\":>12}  Title\033[0m')
print('─' * 65)
for i, ch in enumerate(chs):
    s, e = float(ch.get('start_time',0)), float(ch.get('end_time',0))
    print(f'{i+1:>3}  {fmt(s):>12}  {fmt(e):>12}  {ch.get(\"tags\",{}).get(\"title\",\"?\")}'  )
print('─' * 65)
print(f'\033[0;32m[OK]\033[0m    {len(chs)} chapter(s) verified')
"
    # Cleanup temp files
    rm -f "$ffmeta" "${base}_fixed_verify.json"
}


# ═════════════════════════════════════════════════════════════════════════════
# Actions
# ═════════════════════════════════════════════════════════════════════════════

case "$ACTION" in

# ── ANALYZE ───────────────────────────────────────────────────────────────
analyze)
    info "Analyzing: $M4B_FILE"
    ffprobe -i "$M4B_FILE" -print_format json -show_chapters -show_format -v quiet \
        | python3 -c "
import json, sys
data = json.load(sys.stdin)
dur = float(data.get('format',{}).get('duration',0))
fmt = lambda t: f'{int(t//3600):02d}:{int((t%3600)//60):02d}:{t%60:06.3f}'
print(f'\n\033[1mTotal duration: {fmt(dur)} ({dur:.1f}s)\033[0m\n')
chs = data.get('chapters',[])
if not chs:
    print('\033[1;33m[WARN]\033[0m  No chapters found. Use detect to find them.')
    sys.exit(0)
print(f'\033[1m{\"#\":>3}  {\"Start\":>12}  {\"End\":>12}  {\"Duration\":>10}  Title\033[0m')
print('─' * 78)
for i, ch in enumerate(chs):
    s, e = float(ch.get('start_time',0)), float(ch.get('end_time',0))
    d = e - s
    title = ch.get('tags',{}).get('title','(untitled)')
    print(f'{i+1:>3}  {fmt(s):>12}  {fmt(e):>12}  {int(d//60):02d}:{d%60:05.2f}  {title}')
print('─' * 78)
print(f'\033[0;36m[INFO]\033[0m  {len(chs)} chapter(s)')
for i, ch in enumerate(chs):
    d = float(ch.get('end_time',0)) - float(ch.get('start_time',0))
    if d < 5:   print(f'\033[1;33m[WARN]\033[0m  Ch {i+1} very short ({d:.1f}s)')
    if d > 7200: print(f'\033[1;33m[WARN]\033[0m  Ch {i+1} very long ({d/60:.0f} min)')
"
    ;;

# ── DETECT ────────────────────────────────────────────────────────────────
detect)
    python3 /usr/local/bin/detect_chapters.py "$M4B_FILE" "${EXTRA_ARGS[@]}"
    echo ""
    do_repair "$M4B_FILE" "$BASENAME"
    ;;

# ── EDIT ──────────────────────────────────────────────────────────────────
edit)
    info "Generating chapters.txt from existing metadata..."
    ffprobe -i "$M4B_FILE" -print_format json -show_chapters -show_format -v quiet \
        | python3 -c "
import json, sys
data = json.load(sys.stdin)
chs = data.get('chapters',[])
dur = float(data.get('format',{}).get('duration',0))
fmt = lambda t: f'{int(t//3600):02d}:{int((t%3600)//60):02d}:{t%60:06.3f}'
with open('chapters.txt','w') as out:
    out.write('# M4B Chapter Editor\n')
    out.write('# Format: START | END | TITLE\n')
    out.write(f'# Total duration: {fmt(dur)}\n#\n\n')
    if chs:
        for ch in chs:
            s, e = float(ch.get('start_time',0)), float(ch.get('end_time',0))
            t = ch.get('tags',{}).get('title','Untitled')
            out.write(f'{fmt(s)} | {fmt(e)} | {t}\n')
    else:
        out.write(f'# No chapters. Add your own:\n# 00:00:00.000 | {fmt(dur)} | Chapter 1\n')
print(f'Generated chapters.txt ({len(chs)} chapters)')
"
    ok "Created: chapters.txt"
    info "Edit it, then run: repair"
    ;;

# ── REPAIR ────────────────────────────────────────────────────────────────
repair)
    do_repair "$M4B_FILE" "$BASENAME"
    ;;

*)
    err "Unknown action: $ACTION (use: analyze, detect, edit, repair)"
    exit 1
    ;;
esac
