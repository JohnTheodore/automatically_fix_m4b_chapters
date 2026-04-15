#!/usr/bin/env bash
# =============================================================================
# fix-m4b-chapters.sh
#
# Diagnose and repair broken chapter metadata in m4b audiobook files.
# Uses Podman + the linuxserver/ffmpeg container (no local ffmpeg needed).
#
# Usage:
#   chmod +x fix-m4b-chapters.sh
#   ./fix-m4b-chapters.sh mybook.m4b
#
# Workflow:
#   1. ANALYZE  — dumps current chapter metadata to chapters.json
#   2. EDIT     — generates an editable chapters.txt you can fix by hand
#   3. REPAIR   — remuxes the m4b with your corrected chapters (no re-encode)
#
# Requirements: podman (or docker — set CONTAINER_CMD below)
# =============================================================================

set -euo pipefail

# ── Configuration ─────────────────────────────────────────────────────────────
CONTAINER_CMD="${CONTAINER_CMD:-podman}"   # change to "docker" if you prefer
FFMPEG_IMAGE="linuxserver/ffmpeg:latest"
# ─────────────────────────────────────────────────────────────────────────────

# ── Colors ────────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "${CYAN}[INFO]${NC}  $*"; }
ok()    { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
err()   { echo -e "${RED}[ERROR]${NC} $*" >&2; }

# ── Helpers ───────────────────────────────────────────────────────────────────
run_ffprobe() {
    "$CONTAINER_CMD" run --rm \
        -v "$(pwd):/data:z" \
        "$FFMPEG_IMAGE" \
        ffprobe "$@"
}

run_ffmpeg() {
    "$CONTAINER_CMD" run --rm \
        -v "$(pwd):/data:z" \
        "$FFMPEG_IMAGE" \
        ffmpeg "$@"
}

ts_to_hms() {
    # Convert seconds (float) to HH:MM:SS.mmm
    local total_seconds="$1"
    local h m s
    h=$(echo "$total_seconds" | awk '{printf "%d", $1/3600}')
    m=$(echo "$total_seconds" | awk '{printf "%d", ($1%3600)/60}')
    s=$(echo "$total_seconds" | awk '{printf "%06.3f", $1%60}')
    printf "%02d:%02d:%s" "$h" "$m" "$s"
}

hms_to_seconds() {
    # Convert HH:MM:SS.mmm to seconds
    echo "$1" | awk -F'[:.]' '{
        if (NF==4) printf "%.3f", $1*3600 + $2*60 + $3 + "0."$4
        else if (NF==3) printf "%.3f", $1*3600 + $2*60 + $3
        else printf "%.3f", $1
    }'
}

# ── Preflight checks ─────────────────────────────────────────────────────────
if [[ $# -lt 1 ]]; then
    echo -e "${BOLD}Usage:${NC} $0 <file.m4b> [analyze|edit|repair]"
    echo ""
    echo "  analyze  — Show current chapter metadata (default action)"
    echo "  edit     — Generate editable chapters.txt for manual fixes"
    echo "  repair   — Apply chapters.txt and remux the file"
    echo ""
    echo "Typical workflow:"
    echo "  $0 mybook.m4b analyze     # see what's broken"
    echo "  $0 mybook.m4b edit        # creates chapters.txt to edit"
    echo "  nano chapters.txt         # fix titles, timestamps, add/remove"
    echo "  $0 mybook.m4b repair      # apply fixes → mybook_fixed.m4b"
    exit 1
fi

M4B_FILE="$1"
ACTION="${2:-analyze}"

if [[ ! -f "$M4B_FILE" ]]; then
    err "File not found: $M4B_FILE"
    exit 1
fi

if ! command -v "$CONTAINER_CMD" &>/dev/null; then
    err "$CONTAINER_CMD is not installed or not in PATH."
    exit 1
fi

BASENAME="$(basename "$M4B_FILE" .m4b)"
WORKDIR="$(pwd)"

# Pull image if not present
if ! "$CONTAINER_CMD" image exists "$FFMPEG_IMAGE" 2>/dev/null; then
    info "Pulling $FFMPEG_IMAGE..."
    "$CONTAINER_CMD" pull "$FFMPEG_IMAGE"
fi

# ── ANALYZE ───────────────────────────────────────────────────────────────────
if [[ "$ACTION" == "analyze" ]]; then
    info "Analyzing chapter metadata in: $M4B_FILE"
    echo ""

    # Get full metadata as JSON
    run_ffprobe \
        -i "/data/$M4B_FILE" \
        -print_format json \
        -show_chapters \
        -show_format \
        -v quiet \
        > "${BASENAME}_metadata.json" 2>/dev/null

    ok "Full metadata saved to: ${BASENAME}_metadata.json"
    echo ""

    # Get total duration
    DURATION=$(python3 -c "
import json
with open('${BASENAME}_metadata.json') as f:
    d = json.load(f)
dur = float(d.get('format', {}).get('duration', 0))
h = int(dur // 3600)
m = int((dur % 3600) // 60)
s = dur % 60
print(f'Total duration: {h:02d}:{m:02d}:{s:06.3f} ({dur:.1f} seconds)')
")
    echo -e "${BOLD}$DURATION${NC}"
    echo ""

    # Display chapters in a readable table
    python3 << 'PYEOF'
import json, sys

with open("BASENAME_metadata.json".replace("BASENAME", """${BASENAME}""")) as f:
    data = json.load(f)

chapters = data.get("chapters", [])
if not chapters:
    print("\033[1;33m[WARN]\033[0m  No chapters found in this file!")
    print("        Use 'edit' to create chapter markers from scratch.")
    sys.exit(0)

print(f"\033[1m{'#':>3}  {'Start':>12}  {'End':>12}  {'Duration':>10}  Title\033[0m")
print("─" * 75)

for i, ch in enumerate(chapters):
    start = float(ch.get("start_time", 0))
    end   = float(ch.get("end_time", 0))
    dur   = end - start
    title = ch.get("tags", {}).get("title", "(untitled)")

    sh, sm, ss = int(start//3600), int((start%3600)//60), start%60
    eh, em, es = int(end//3600),   int((end%3600)//60),   end%60
    dh, dm, ds = int(dur//3600),   int((dur%3600)//60),   dur%60

    start_str = f"{sh:02d}:{sm:02d}:{ss:06.3f}"
    end_str   = f"{eh:02d}:{em:02d}:{es:06.3f}"
    dur_str   = f"{dm:02d}:{ds:05.2f}"

    print(f"{i+1:>3}  {start_str:>12}  {end_str:>12}  {dur_str:>10}  {title}")

print("─" * 75)
print(f"\033[0;36m[INFO]\033[0m  {len(chapters)} chapter(s) found")

# Flag suspicious chapters
for i, ch in enumerate(chapters):
    dur = float(ch.get("end_time", 0)) - float(ch.get("start_time", 0))
    title = ch.get("tags", {}).get("title", "")
    if dur < 5:
        print(f"\033[1;33m[WARN]\033[0m  Chapter {i+1} is very short ({dur:.1f}s) — possibly broken")
    if dur > 7200:
        print(f"\033[1;33m[WARN]\033[0m  Chapter {i+1} is very long ({dur/60:.0f} min) — might contain merged chapters")
    if not title or title == "(untitled)":
        print(f"\033[1;33m[WARN]\033[0m  Chapter {i+1} has no title")
PYEOF

    echo ""
    info "Next step: run '$0 $M4B_FILE edit' to generate an editable chapter list."

# ── EDIT ──────────────────────────────────────────────────────────────────────
elif [[ "$ACTION" == "edit" ]]; then
    CHAPTERS_FILE="chapters.txt"

    # If metadata doesn't exist yet, run analyze first
    if [[ ! -f "${BASENAME}_metadata.json" ]]; then
        info "Running analysis first..."
        run_ffprobe \
            -i "/data/$M4B_FILE" \
            -print_format json \
            -show_chapters \
            -show_format \
            -v quiet \
            > "${BASENAME}_metadata.json" 2>/dev/null
    fi

    python3 << 'PYEOF'
import json

with open("BASENAME_metadata.json".replace("BASENAME", """${BASENAME}""")) as f:
    data = json.load(f)

chapters = data.get("chapters", [])
total_dur = float(data.get("format", {}).get("duration", 0))

with open("chapters.txt", "w") as out:
    out.write("# M4B Chapter Editor\n")
    out.write("# ==================\n")
    out.write("#\n")
    out.write("# Edit this file to fix your chapter markers.\n")
    out.write("# Format:  START_TIME | END_TIME | TITLE\n")
    out.write("# Times:   HH:MM:SS.mmm\n")
    out.write("#\n")
    out.write("# Tips:\n")
    out.write("#   - Delete a line to remove that chapter\n")
    out.write("#   - Add a line to insert a new chapter\n")
    out.write("#   - Adjust timestamps to move chapter boundaries\n")
    out.write("#   - Lines starting with # are comments (ignored)\n")
    out.write("#   - The last chapter's END_TIME should match total duration\n")

    th = int(total_dur // 3600)
    tm = int((total_dur % 3600) // 60)
    ts = total_dur % 60
    out.write(f"#\n# Total duration: {th:02d}:{tm:02d}:{ts:06.3f}\n#\n\n")

    if chapters:
        for ch in chapters:
            start = float(ch.get("start_time", 0))
            end   = float(ch.get("end_time", 0))
            title = ch.get("tags", {}).get("title", "Untitled")

            sh, sm, ss = int(start//3600), int((start%3600)//60), start%60
            eh, em, es = int(end//3600),   int((end%3600)//60),   end%60

            out.write(f"{sh:02d}:{sm:02d}:{ss:06.3f} | {eh:02d}:{em:02d}:{es:06.3f} | {title}\n")
    else:
        out.write("# No existing chapters found. Add your own below.\n")
        out.write("# Example for The Lion, the Witch and the Wardrobe:\n")
        out.write("#\n")
        out.write(f"# 00:00:00.000 | {th:02d}:{tm:02d}:{ts:06.3f} | Chapter 1 - Lucy Looks Into a Wardrobe\n")

print(f"Generated: chapters.txt")
PYEOF

    ok "Created: $CHAPTERS_FILE"
    echo ""
    info "Edit this file to fix chapter markers:"
    echo -e "    ${BOLD}nano $CHAPTERS_FILE${NC}"
    echo ""
    info "Then run: $0 $M4B_FILE repair"

# ── REPAIR ────────────────────────────────────────────────────────────────────
elif [[ "$ACTION" == "repair" ]]; then
    CHAPTERS_FILE="chapters.txt"
    FFMETA_FILE="${BASENAME}_ffmetadata.txt"
    OUTPUT_FILE="${BASENAME}_fixed.m4b"

    if [[ ! -f "$CHAPTERS_FILE" ]]; then
        err "chapters.txt not found. Run '$0 $M4B_FILE edit' first."
        exit 1
    fi

    info "Reading chapters from: $CHAPTERS_FILE"

    # Convert chapters.txt → ffmetadata format
    python3 << 'PYEOF'
import sys

def hms_to_ms(t):
    """Convert HH:MM:SS.mmm to milliseconds."""
    parts = t.strip().replace(",", ".").split(":")
    if len(parts) == 3:
        h, m, s = parts
        total = int(h) * 3600 + int(m) * 60 + float(s)
    elif len(parts) == 2:
        m, s = parts
        total = int(m) * 60 + float(s)
    else:
        total = float(parts[0])
    return int(total * 1000)

chapters = []
with open("chapters.txt") as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3:
            print(f"WARNING: Skipping malformed line: {line}", file=sys.stderr)
            continue
        start_str, end_str, title = parts
        chapters.append({
            "start": hms_to_ms(start_str),
            "end":   hms_to_ms(end_str),
            "title": title,
        })

if not chapters:
    print("ERROR: No chapters parsed from chapters.txt", file=sys.stderr)
    sys.exit(1)

output = "BASENAME_ffmetadata.txt".replace("BASENAME", """${BASENAME}""")
with open(output, "w") as out:
    out.write(";FFMETADATA1\n\n")
    for ch in chapters:
        out.write("[CHAPTER]\n")
        out.write("TIMEBASE=1/1000\n")
        out.write(f"START={ch['start']}\n")
        out.write(f"END={ch['end']}\n")
        out.write(f"title={ch['title']}\n\n")

print(f"Wrote {len(chapters)} chapter(s) to ffmetadata.")
PYEOF

    ok "Generated ffmetadata: $FFMETA_FILE"
    info "Remuxing (no re-encode) → $OUTPUT_FILE"
    echo ""

    run_ffmpeg \
        -i "/data/$M4B_FILE" \
        -i "/data/$FFMETA_FILE" \
        -map_metadata 1 \
        -map_chapters 1 \
        -map 0:a \
        -map 0:v? \
        -c copy \
        -f mp4 \
        "/data/$OUTPUT_FILE" \
        -y \
        -v warning -stats

    echo ""
    ok "Done! Fixed file: $OUTPUT_FILE"
    echo ""

    # Verify
    info "Verifying new chapters..."
    run_ffprobe \
        -i "/data/$OUTPUT_FILE" \
        -print_format json \
        -show_chapters \
        -v quiet \
        > "${BASENAME}_fixed_metadata.json" 2>/dev/null

    python3 << 'PYEOF'
import json

with open("BASENAME_fixed_metadata.json".replace("BASENAME", """${BASENAME}""")) as f:
    data = json.load(f)

chapters = data.get("chapters", [])
print(f"\033[1m{'#':>3}  {'Start':>12}  {'End':>12}  Title\033[0m")
print("─" * 60)
for i, ch in enumerate(chapters):
    start = float(ch.get("start_time", 0))
    end   = float(ch.get("end_time", 0))
    title = ch.get("tags", {}).get("title", "(untitled)")
    sh, sm, ss = int(start//3600), int((start%3600)//60), start%60
    eh, em, es = int(end//3600),   int((end%3600)//60),   end%60
    print(f"{i+1:>3}  {sh:02d}:{sm:02d}:{ss:06.3f}  {eh:02d}:{em:02d}:{es:06.3f}  {title}")
print("─" * 60)
print(f"\033[0;32m[OK]\033[0m    {len(chapters)} chapter(s) verified in output file")
PYEOF

else
    err "Unknown action: $ACTION"
    err "Use: analyze, edit, or repair"
    exit 1
fi
