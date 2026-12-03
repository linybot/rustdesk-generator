#!/usr/bin/env python3
"""Rewrite the custom-client verification key inside librustdesk.so.

Why: the client verifies custom.txt with an Ed25519 public key compiled into
src/common.rs (`const KEY`). Our generator signs custom.txt with its own key,
so the stock key makes read_custom_client() fail signature verification and
silently discard the whole config (ID server, relay, API server, key) - the
app then falls back to admin.rustdesk.com and password login is rejected.

Why patch the binary as well: android-aarch64 restores librustdesk.so from the
release template cache and skips the Rust build, so editing src/common.rs does
not reach the cached .so. Replacing the key string in the .so works either way
(the base64 key is the same length, so the binary layout is untouched).

Usage: patch-so-custom-key.py <librustdesk.so> <public-key-base64>
"""

import os
import sys

OFFICIAL_KEY = b"5Qbwsde3unUcJBtrx9ZkvUmwFNoExHzpryHuPUdqlWM="
KEY_LEN = 44


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: patch-so-custom-key.py <librustdesk.so> <public-key-base64>")
        return 2

    so_path, pubkey = sys.argv[1], sys.argv[2].strip()
    if not os.path.isfile(so_path):
        print("[liny-custom-key] %s not found, skipped" % so_path)
        return 0

    pub = pubkey.encode()
    if len(pub) != KEY_LEN:
        print("[liny-custom-key] invalid public key length %d (want %d)" % (len(pub), KEY_LEN))
        return 1

    with open(so_path, "rb") as f:
        data = f.read()

    hits = data.count(OFFICIAL_KEY)
    if hits == 0:
        if pub in data:
            print("[liny-custom-key] %s already uses the custom key" % os.path.basename(so_path))
            return 0
        print("[liny-custom-key] official key not found in %s" % os.path.basename(so_path))
        return 1

    with open(so_path, "wb") as f:
        f.write(data.replace(OFFICIAL_KEY, pub))
    print("[liny-custom-key] patched %d occurrence(s) in %s" % (hits, os.path.basename(so_path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
