#!/bin/bash
# Shared curl wrapper for console API calls.
#
# The self-hosted console may serve HTTPS on a custom port with a self-signed
# certificate (as rust.linybot.top:21113 does). GitHub runners do not trust it,
# so plain `curl` dies with exit 60 before the build even starts.
#
# Trust order:
#   1. the certificate pinned next to this script (console-ca.pem);
#   2. the runner's system trust store (works after switching to a public CA);
#   3. optionally -k, only when CONSOLE_TLS_INSECURE=1 is set explicitly.
#
# Requires BUILD_TOKEN in the environment. Usage:
#   . console-curl.sh
#   console_curl "$URL" -o output.json
#   console_curl "$URL" -X POST -F "files=@a.apk"

CONSOLE_CA_CERT="${CONSOLE_CA_CERT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/console-ca.pem}"

console_curl() {
  local url="${1:?url required}"
  shift || true
  local max_time="${CONSOLE_CURL_MAX_TIME:-300}"
  local -a base=(
    -fsS
    --connect-timeout 20
    --max-time "${max_time}"
    -H "X-Build-Token: ${BUILD_TOKEN:?build-token required}"
  )
  local rc=0

  if [ -f "${CONSOLE_CA_CERT}" ]; then
    curl "${base[@]}" --cacert "${CONSOLE_CA_CERT}" "$@" "${url}"
    rc=$?
    if [ "${rc}" -eq 0 ]; then
      return 0
    fi
    case "${rc}" in
      35|58|60|77)
        echo "::warning::pinned console certificate rejected (curl ${rc}); retrying with system trust store" >&2
        ;;
      *)
        return "${rc}"
        ;;
    esac
  fi

  curl "${base[@]}" "$@" "${url}"
  rc=$?
  if [ "${rc}" -eq 0 ]; then
    return 0
  fi

  if [ "${CONSOLE_TLS_INSECURE:-0}" = "1" ]; then
    echo "::warning::retrying console request with TLS verification disabled (CONSOLE_TLS_INSECURE=1)" >&2
    curl "${base[@]}" -k "$@" "${url}"
    return $?
  fi

  echo "::error::cannot verify the console TLS certificate at ${url} (curl ${rc}); add the certificate to .github/scripts/console-ca.pem or set CONSOLE_TLS_INSECURE=1" >&2
  return "${rc}"
}
