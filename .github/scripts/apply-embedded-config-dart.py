#!/usr/bin/env python3
"""Pass the signed custom client config to the Rust core from Dart.

Usage: apply-embedded-config-dart.py <source-root> <custom.txt>

Why: on Android the Flutter layer calls mainInit(customClientConfig: ''), so the
Rust side falls back to looking for custom.txt next to the executable, which
never exists on Android. The signed config (app name, ID server, relay, API
server, key) was therefore silently ignored on the phone while desktop builds
worked.

This patch compiles the config into the Dart layer (libapp.so is rebuilt on
every build, unlike librustdesk.so which may be restored from a template
cache), so the value reaches the Rust core through the existing
read_custom_client() path. Idempotent; no-op when no config was fetched.
"""
import json
import os
import re
import sys

MARK = "[liny-dart-embedded]"
TARGET = os.path.join("flutter", "lib", "models", "native_model.dart")
PATTERN = re.compile(r"customClientConfig:\s*''")


def dart_literal(text):
    # JSON string escaping is valid Dart; only "$" needs to be escaped for Dart
    # string interpolation.
    return json.dumps(text).replace("$", "\\$")


def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: apply-embedded-config-dart.py <source-root> <custom.txt>")

    root, config_path = sys.argv[1], sys.argv[2]
    content = ""
    if os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read().strip()

    target = os.path.join(root, TARGET)
    if not os.path.isfile(target):
        raise SystemExit(MARK + " missing " + TARGET)

    with open(target, "r", encoding="utf-8") as f:
        text = f.read()

    literal = dart_literal(content) if content else "''"

    if MARK in text:
        # Refresh the embedded value on every build so a rotated key or a new
        # node list is picked up without a manual revert.
        pattern = re.compile(
            r"customClientConfig:\s*(?:/\* " + re.escape(MARK) + r" \*/\s*)?(?:''|\"(?:[^\"\\\\]|\\\\.)*\")",
            re.S,
        )
        text = pattern.sub(lambda m: "customClientConfig: /* " + MARK + " */ " + literal, text, count=1)
        with open(target, "w", encoding="utf-8") as f:
            f.write(text)
        print(MARK + " refreshed customClientConfig (%d bytes)" % len(content))
        return

    if not PATTERN.search(text):
        raise SystemExit(MARK + " customClientConfig anchor not found in " + TARGET)

    text = PATTERN.sub(lambda m: "customClientConfig: /* " + MARK + " */ " + literal, text, count=1)
    with open(target, "w", encoding="utf-8") as f:
        f.write(text)
    print(MARK + " patched " + TARGET + " (%d bytes)" % len(content))


if __name__ == "__main__":
    main()
