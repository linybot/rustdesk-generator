#!/usr/bin/env python3
"""Compile the signed custom client config into the binary.

Usage: apply-embedded-config.py <source-root> <custom.txt>

Why: upstream only reads custom.txt from disk (next to the executable). On
Android the Rust core starts with an empty custom_client_config and there is no
usable location next to app_process, so the signed config was never applied:
app name, default/override settings, ID server, relay and key were all ignored.

The patch makes load_custom_client() try a config compiled into the binary
(custom-builtin.txt at the repo root, pulled in with include_str!) before any
filesystem lookup. It runs on every platform and keeps working when the app is
started from a read-only or system location.

The patch is applied only when a signed config was fetched, so plain upstream
builds are untouched. It is idempotent.
"""
import os
import sys

MARK = "[liny-embedded]"
EMBEDDED_FILE = "custom-builtin.txt"

ANCHOR = "pub fn load_custom_client() {\n    #[cfg(debug_assertions)]\n"

BLOCK = """pub fn load_custom_client() {
    // __MARK__ Signed custom client config is compiled into the binary. Android
    // never ships the config file next to the executable, so without this the
    // whole custom client config (app name, defaults, overrides, server fields)
    // is silently ignored there.
    {
        const EMBEDDED_CUSTOM_CLIENT: &str = include_str!("../__FILE__");
        if !EMBEDDED_CUSTOM_CLIENT.trim().is_empty() {
            read_custom_client(EMBEDDED_CUSTOM_CLIENT.trim());
            return;
        }
    }
    #[cfg(debug_assertions)]
"""


def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: apply-embedded-config.py <source-root> <custom.txt>")
    root, config_path = sys.argv[1], sys.argv[2]
    embedded_path = os.path.join(root, EMBEDDED_FILE)
    common_path = os.path.join(root, "src", "common.rs")

    content = ""
    if os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read().strip()

    if not content:
        # Nothing to embed: make sure a stale file from a previous run cannot
        # leak into this build.
        if os.path.isfile(embedded_path):
            os.remove(embedded_path)
            print(MARK + " no custom config, removed stale " + EMBEDDED_FILE)
        return

    with open(embedded_path, "w", encoding="utf-8") as f:
        f.write(content + "\n")
    print(MARK + " wrote %s (%d bytes)" % (EMBEDDED_FILE, len(content)))

    with open(common_path, "r", encoding="utf-8") as f:
        text = f.read()

    if MARK in text:
        print(MARK + " src/common.rs already patched")
        return

    block = BLOCK.replace("__MARK__", MARK).replace("__FILE__", EMBEDDED_FILE)
    if ANCHOR not in text:
        raise SystemExit(MARK + " load_custom_client anchor not found in src/common.rs")
    text = text.replace(ANCHOR, block, 1)

    with open(common_path, "w", encoding="utf-8") as f:
        f.write(text)
    print(MARK + " patched src/common.rs load_custom_client")


if __name__ == "__main__":
    main()
