#!/usr/bin/env python3
"""Add a visible node picker to the Android settings page.

Why: the build only patches the Rust core for multi-node failover. Upstream
Flutter has no node list at all, so on the phone the user sees no node anywhere
(and the ID/Relay dialog reads an empty local option, because the baked config
lands in HARD_SETTINGS). This adds one settings tile that shows the currently
pinned node and lets the user pick "auto" or one of the two known nodes.

Picking "auto" clears custom-rendezvous-server, which makes the Rust patch walk
both nodes again. Idempotent; no-op when the file is missing.
"""
import os
import sys

MARK = "[liny-node-tile]"
REL = os.path.join("flutter", "lib", "mobile", "pages", "settings_page.dart")

TILE_ANCHOR = """                onPressed: (context) {
                  showServerSettings(gFFI.dialogManager, (callback) async {
                    _isUsingPublicServer = await bind.mainIsUsingPublicServer();
                    setState(callback);
                  });
                }),
"""

TILE = """          if (!disabledSettings && !_hideNetwork && !_hideServer)
            SettingsTile(
                title: Text('节点：${_nodeSummary()}'),
                leading: Icon(Icons.dns),
                onPressed: (context) => _pickNode(context)),
"""

METHOD_ANCHOR = """  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
"""

METHODS = """  String _nodeSummary() {
    final v = bind.mainGetLocalOption(key: 'custom-rendezvous-server');
    return v.isEmpty ? '自动（Auto）' : v;
  }

  void _pickNode(BuildContext context) async {
    const nodes = <String>['linybot.top', 'rust.linybot.top'];
    final cur = bind.mainGetLocalOption(key: 'custom-rendezvous-server');
    final picked = await showDialog<String>(
      context: context,
      builder: (c) => SimpleDialog(
        title: const Text('选择节点'),
        children: <Widget>[
          SimpleDialogOption(
            onPressed: () => Navigator.pop(c, ''),
            child: Text('自动（Auto，按延迟切换）' + (cur.isEmpty ? '  *' : '')),
          ),
          for (final n in nodes)
            SimpleDialogOption(
              onPressed: () => Navigator.pop(c, n),
              child: Text(n + (cur == n ? '  *' : '')),
            ),
        ],
      ),
    );
    if (picked == null) return;
    bind.mainSetLocalOption(
        key: 'custom-rendezvous-server', value: picked);
    if (mounted) setState(() {});
  }

"""


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    path = os.path.join(root, REL)
    if not os.path.isfile(path):
        print(MARK + " settings_page.dart not found, skipped")
        return
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    if MARK in text:
        print(MARK + " already applied, skipped")
        return
    if TILE_ANCHOR not in text:
        print(MARK + " tile anchor not found, skipped")
        return
    if METHOD_ANCHOR not in text:
        print(MARK + " method anchor not found, skipped")
        return
    text = text.replace(
        TILE_ANCHOR, TILE_ANCHOR + "\n          // " + MARK + "\n" + TILE, 1
    )
    text = text.replace(METHOD_ANCHOR, "  // " + MARK + "\n" + METHODS + METHOD_ANCHOR, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(MARK + " node tile added to " + path)


if __name__ == "__main__":
    main()
