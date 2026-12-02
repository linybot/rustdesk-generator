#!/bin/bash
set -euo pipefail

# Upload build artifacts to the console backend.
# Usage: upload-artifacts.sh <backend-url> <build-token> <artifact-dir>
# Arguments:
#   backend-url:  Backend URL (base path for upload endpoint)
#   build-token: Token authenticating the upload request
#   artifact-dir: Directory containing build artifacts to upload

BACKEND_URL="${1:?backend-url required}"
BUILD_TOKEN="${2:?build-token required}"
ARTIFACT_DIR="${3:?artifact-dir required}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Build outputs are bigger than the JSON config and the runner -> console link
# can be slow (a 28 MB APK took more than the default 5 minutes), so give the
# upload its own, much larger budget.
export CONSOLE_CURL_MAX_TIME="${CONSOLE_CURL_MAX_TIME:-3600}"

# shellcheck source=console-curl.sh
. "${SCRIPT_DIR}/console-curl.sh"

FILES_ARGS=()
FILE_COUNT=0
TOTAL_BYTES=0
for f in "$ARTIFACT_DIR"/*; do
  [ -f "$f" ] || continue
  FILES_ARGS+=(-F "files=@$f")
  FILE_COUNT=$((FILE_COUNT + 1))
  TOTAL_BYTES=$((TOTAL_BYTES + $(wc -c <"$f")))
done

if [ "${FILE_COUNT}" -eq 0 ]; then
  echo "No artifact files found in $ARTIFACT_DIR"
  exit 0
fi

echo "Uploading ${FILE_COUNT} artifact(s), ${TOTAL_BYTES} bytes, timeout ${CONSOLE_CURL_MAX_TIME}s"
# HTTP/1.1 avoids HTTP/2 upload flow-control stalls seen on long-haul links.
console_curl "${BACKEND_URL}/upload" --http1.1 -X POST "${FILES_ARGS[@]}" \
  --write-out '\nconsole upload: %{size_upload} bytes in %{time_total}s (%{speed_upload} B/s)\n'
