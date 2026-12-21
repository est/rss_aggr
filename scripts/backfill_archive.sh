#!/usr/bin/env bash
#
# Backfill a legacy raw articles.json into the permanent Markdown archive.
#
# This is a thin wrapper around `python -m src.backfill`; it writes the
# metadata-only article_state.json (default: ./article_state.json) and then
# validates the generated archive. The migration is idempotent: links/guids
# already in feeds/*.jsonl are skipped.
#
# Usage:
#   scripts/backfill_archive.sh OLD_ARTICLES_JSON [src.backfill options]
#
# Examples:
#   scripts/backfill_archive.sh /path/to/legacy-articles.json
#   scripts/backfill_archive.sh /path/to/legacy-articles.json --out article_state.json
#   scripts/backfill_archive.sh /path/to/legacy-articles.json --root . --feeds feeds
#
# Environment:
#   OUT    output metadata file (default: article_state.json)
#
# The archive validated is ROOT/archive (ROOT defaults to ".", and is taken
# from --root/--root= when supplied).

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/backfill_archive.sh OLD_ARTICLES_JSON [options]

Runs:
  python -m src.backfill --articles OLD_ARTICLES_JSON --out article_state.json [options]
  python -m src.md_archive --validate archive

Options are passed through to src.backfill:
  --root DIR     project root (archive files go to DIR/archive)
  --feeds DIR    per-feed JSONL directory (default: feeds)
  --out FILE     metadata-only output (default: $OUT or article_state.json)

Environment:
  OUT            default output file (default: article_state.json)
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ] || [ $# -eq 0 ]; then
  usage
  [ $# -eq 0 ] && exit 2
  exit 0
fi

ARTICLES="$1"
shift

if [ ! -f "$ARTICLES" ]; then
  echo "error: legacy articles file not found: $ARTICLES" >&2
  exit 1
fi

OUT="${OUT:-article_state.json}"

ROOT="."
PREV=""
for ARG in "$@"; do
  case "$ARG" in
    --root=*) ROOT="${ARG#--root=}" ;;
    *)
      if [ "$PREV" = "--root" ]; then
        ROOT="$ARG"
      fi
      ;;
  esac
  PREV="$ARG"
done

python -m src.backfill --articles "$ARTICLES" --out "$OUT" "$@"

# Validate the archive that backfill actually wrote to.
python -m src.md_archive --validate "$ROOT/archive"
