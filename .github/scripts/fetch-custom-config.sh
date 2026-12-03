#!/bin/bash
set -euo pipefail

# Fetch custom client configuration from the console API.
# Usage: fetch-custom-config.sh <backend-url> <build-token> <output-dir>
# Outputs:
#   <output-dir>/custom.txt          - signed custom.txt content
#   <output-dir>/public-key.txt      - base64 public key for sed replacement
#   <output-dir>/logos/              - downloaded logo files

BACKEND_URL="${1:?backend-url required}"
CONFIG_URL="${BACKEND_URL}/config"
BUILD_TOKEN="${2:?build-token required}"
OUTPUT_DIR="${3:?output-dir required}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${GITHUB_WORKSPACE:-$(pwd)}"

# shellcheck source=console-curl.sh
. "${SCRIPT_DIR}/console-curl.sh"

mkdir -p "${OUTPUT_DIR}/logos"

# Fetch build config (custom.txt, public key, logo list)
CONFIG_RESPONSE=$(console_curl "${CONFIG_URL}")

# Extract custom.txt content
CUSTOM_TXT=$(echo "${CONFIG_RESPONSE}" | python3 -c "import json,sys; sys.stdout.write(json.load(sys.stdin).get('customTxt',''))")
if [ -n "${CUSTOM_TXT}" ]; then
  echo -n "${CUSTOM_TXT}" > "${OUTPUT_DIR}/custom.txt"
  echo "custom.txt written (${#CUSTOM_TXT} bytes)"
else
  echo "No custom.txt content received"
fi

# Extract public key
PUBLIC_KEY=$(echo "${CONFIG_RESPONSE}" | python3 -c "import json,sys; sys.stdout.write(json.load(sys.stdin).get('publicKey',''))")
if [ -n "${PUBLIC_KEY}" ]; then
  echo -n "${PUBLIC_KEY}" > "${OUTPUT_DIR}/public-key.txt"
  echo "Public key: ${PUBLIC_KEY}"
else
  echo "No public key received"
fi

# Extract logo list and download each logo
LOGOS=$(echo "${CONFIG_RESPONSE}" | python3 -c "import json,sys; logos=json.load(sys.stdin).get('logos',[]); sys.stdout.write('\n'.join(logos))")
if [ -n "${LOGOS}" ]; then
  for LOGO in ${LOGOS}; do
    LOGO_URL="${BACKEND_URL}/logo/${LOGO}"
    console_curl "${LOGO_URL}" -o "${OUTPUT_DIR}/logos/${LOGO}"
    echo "Downloaded logo: ${LOGO}"
  done
else
  echo "No logos to download"
fi

# [liny-embedded] Compile the signed config into the binary. Upstream only
# reads custom.txt from disk, which Android never provides, so the config was
# silently ignored there. Runs before the multi-node patch; no-op when empty.
python3 "${SCRIPT_DIR}/apply-embedded-config.py" "${REPO_ROOT}" "${OUTPUT_DIR}/custom.txt"

# [liny-dart-embedded] librustdesk.so can be restored from the template cache,
# so a Rust-only patch is not guaranteed to reach the phone. The Dart layer is
# always rebuilt: pass the same signed config through mainInit() so the Rust
# core applies it via read_custom_client().
python3 "${SCRIPT_DIR}/apply-embedded-config-dart.py" "${REPO_ROOT}" "${OUTPUT_DIR}/custom.txt"

# [liny-multinode] Turn the custom client into a multi-node client.
# The two rendezvous nodes share the hbbs key; the client probes them in
# parallel and fails over when one node is down or does not know the peer.
if [ "${MULTINODE_ENABLED:-1}" = "1" ]; then
  # Bake the hbbs public key (and the fallback relay) into the client so the
  # console build form can leave ID server / relay / key empty.
  # NOTE: never fall back to PUBLIC_KEY here - that is the console signing key,
  # not the hbbs key, and baking it leaves every client unable to connect.
  RUSTDESK_PUB_KEY="${RUSTDESK_PUB_KEY:-}" \
  RUSTDESK_RELAY_SERVER="${RUSTDESK_RELAY_SERVER:-rust.linybot.top:21117}" \
  python3 "${SCRIPT_DIR}/apply-multinode.py" "${REPO_ROOT}" "${MULTINODE_SERVERS:-linybot.top,rust.linybot.top}"

  # [liny-node-tile] Surface the node list in the Android settings page.
  # The Rust side fails over silently, but without a tile the user sees no
  # node anywhere and cannot tell which node is pinned.
  python3 "${SCRIPT_DIR}/apply-node-tile.py" "${REPO_ROOT}"
fi

# [liny-embedded] Re-apply the compiled-in config patch last: the multi-node
# patch rewrites src/common.rs and can drop the earlier edit. Idempotent.
python3 "${SCRIPT_DIR}/apply-embedded-config.py" "${REPO_ROOT}" "${OUTPUT_DIR}/custom.txt"
