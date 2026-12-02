#!/usr/bin/env python3
"""Apply the Liny multi-node rendezvous patch to a RustDesk source tree.

Usage: apply-multinode.py <source-root> [node1,node2,...]

The patch is intentionally a source transform instead of a git patch: the
generator builds upstream releases whose exact line numbers move between
versions. Every replacement is idempotent and fails loudly when an anchor is
missing, so a broken build is visible in CI instead of silently shipping a
single-node client.

What it adds:
  * every configured node is listed as a dial candidate, with the node picked
    in the custom client config kept first;
  * nodes are probed in parallel (TCP + hbbs key exchange, 3s timeout) and
    ordered healthy-first, degraded/down last;
  * a controller that gets "ID does not exist" moves to the next node in the
    same dial, and remembers which node hosts the peer;
  * a host keeps registering on the healthy node when a standby node is down,
    instead of the failed sibling tearing the whole registration down;
  * an unauthenticated host rolls its registration across the deployment nodes
    every 20 seconds until a controller reaches it, then pins that node.
"""
import os
import re
import sys

MARK = "[liny-multinode]"

# Deployment defaults baked into the client. They let the console build form
# stay empty: the nodes come from RENDEZVOUS_SERVERS, the key from RS_PUB_KEY
# and the relay from DEFAULT_RELAY_SERVER. Everything can still be overridden
# either by the build-time env vars below or by the client's own settings.
DEFAULT_PUB_KEY = "SWFEQJB82kMjR8xauUbYo72nnoLIlmVt661YfpDO2Nw="
DEFAULT_RELAY_SERVER = "rust.linybot.top:21117"
PUB_KEY = os.environ.get("RUSTDESK_PUB_KEY", "").strip() or DEFAULT_PUB_KEY
RELAY_SERVER = os.environ.get("RUSTDESK_RELAY_SERVER", "").strip() or DEFAULT_RELAY_SERVER


def read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def sub_once(text, old, new, label):
    if new in text:
        print(f"{MARK} {label}: already applied")
        return text
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"{MARK} {label}: anchor matched {count} times, expected 1")
    print(f"{MARK} {label}: patched")
    return text.replace(old, new, 1)


COMMON_BLOCK = r'''
// ---------------------------------------------------------------------------
// Liny multi-node rendezvous failover
//
// Every hbbs keeps its own ID registry but the deployment shares one key.
// A client therefore has to (a) dial a node that is alive and (b) move to the
// next node when the current one does not know the peer. Health probing covers
// (a); remembering the node that accepted a peer covers (b).
// ---------------------------------------------------------------------------

const FAILOVER_PROBE_TIMEOUT_MS: u64 = 3_000;
const FAILOVER_CACHE_TTL_MS: u128 = 10_000;

/// Relay used when neither the client config nor hbbs provides one. This is
/// what makes the relay field optional in the console build form.
pub const DEFAULT_RELAY_SERVER: &str = "{{RELAY_SERVER}}";

lazy_static::lazy_static! {
    /// (probe timestamp, servers ordered by health then latency)
    static ref FAILOVER_ORDER: Mutex<(Instant, Vec<String>)> =
        Mutex::new((Instant::now() - Duration::from_secs(3_600), Vec::new()));
}

/// Round-robin cursor for an unauthenticated controller: it only decides which
/// node is tried first, never which node is stored for a peer.
static CONTROLLER_ROLL: AtomicUsize = AtomicUsize::new(0);

pub fn rendezvous_failover_enabled() -> bool {
    Config::get_rendezvous_servers().len() > 1
}

async fn probe_rendezvous_server(host: String, key: String) -> Option<(String, i64)> {
    if host.contains("://") {
        return Some((host, 0));
    }
    let tm = Instant::now();
    let addr = crate::check_port(&host, RENDEZVOUS_PORT);
    let connected = timeout(
        FAILOVER_PROBE_TIMEOUT_MS,
        socket_client::connect_tcp(addr.clone(), FAILOVER_PROBE_TIMEOUT_MS),
    )
    .await;
    let Ok(Ok(mut conn)) = connected else {
        log::info!("rendezvous failover: {} is unreachable", host);
        return None;
    };
    let latency = tm.elapsed().as_micros() as i64;
    let handshake = timeout(
        FAILOVER_PROBE_TIMEOUT_MS,
        secure_tcp_required(&mut conn, &key),
    )
    .await;
    if !matches!(handshake, Ok(Ok(()))) {
        log::info!(
            "rendezvous failover: {} answers TCP but not the key exchange",
            host
        );
        return Some((host, -1));
    }
    Some((host, latency))
}

async fn probe_all_servers(servers: &[String]) -> (Vec<(String, i64)>, Vec<String>, Vec<String>) {
    let key = crate::get_key(true).await;
    let mut futs = Vec::with_capacity(servers.len());
    for host in servers.iter().cloned() {
        let key = key.clone();
        futs.push(tokio::spawn(probe_rendezvous_server(host, key)));
    }
    let mut healthy: Vec<(String, i64)> = Vec::new();
    let mut degraded: Vec<String> = Vec::new();
    let mut down: Vec<String> = Vec::new();
    for (host, fut) in servers.iter().cloned().zip(futs) {
        match fut.await {
            Ok(Some((h, latency))) if latency >= 0 => healthy.push((h, latency)),
            Ok(Some((h, _))) => degraded.push(h),
            Ok(None) => down.push(host),
            Err(err) => {
                log::warn!("rendezvous failover: probe of {} failed: {}", host, err);
                down.push(host);
            }
        }
    }
    (healthy, degraded, down)
}

fn cached_failover_order(servers: &[String]) -> Option<Vec<String>> {
    let cache = FAILOVER_ORDER.lock().ok()?;
    let (tm, order) = &*cache;
    if tm.elapsed().as_millis() > FAILOVER_CACHE_TTL_MS {
        return None;
    }
    if order.len() != servers.len() || !servers.iter().all(|s| order.contains(s)) {
        return None;
    }
    Some(order.clone())
}

pub async fn rendezvous_servers_by_health() -> Vec<String> {
    let servers = Config::get_rendezvous_servers();
    if servers.len() < 2 || use_ws() || !rendezvous_failover_enabled() {
        return servers;
    }
    let cached = cached_failover_order(&servers);
    let (mut healthy, mut degraded, mut down) = (Vec::new(), Vec::new(), Vec::new());
    let mut order: Vec<String> = match cached {
        Some(order) => order,
        None => {
            let probed = probe_all_servers(&servers).await;
            healthy = probed.0;
            degraded = probed.1;
            down = probed.2;
            healthy.sort_by_key(|(_, latency)| *latency);
            let mut order: Vec<String> = healthy.iter().map(|(h, _)| h.clone()).collect();
            order.extend(degraded.iter().cloned());
            order.extend(down.iter().cloned());
            order
        }
    };
    // A node explicitly picked in the custom client config wins over latency,
    // as long as it is alive. A dead pin falls back to the healthiest node.
    let preferred = normalize_node(&Config::get_option("custom-rendezvous-server"));
    if !preferred.is_empty() && healthy.iter().any(|(h, _)| normalize_node(h) == preferred) {
        if let Some(idx) = order.iter().position(|h| normalize_node(h) == preferred) {
            let node = order.remove(idx);
            order.insert(0, node);
        }
    }
    for (host, latency) in healthy.iter() {
        Config::update_latency(host, *latency);
    }
    for host in degraded.iter().chain(down.iter()) {
        Config::update_latency(host, -1);
    }
    if healthy.is_empty() || !degraded.is_empty() || !down.is_empty() {
        log::info!("rendezvous failover order: {:?}", order);
    }
    if let Ok(mut cache) = FAILOVER_ORDER.lock() {
        *cache = (Instant::now(), order.clone());
    }
    order
}

pub async fn rendezvous_live_servers() -> Vec<String> {
    let servers = Config::get_rendezvous_servers();
    if servers.len() < 2 || use_ws() || !rendezvous_failover_enabled() {
        return Vec::new();
    }
    let (mut healthy, _degraded, _down) = probe_all_servers(&servers).await;
    healthy.sort_by_key(|(_, latency)| *latency);
    healthy.drain(..).map(|(host, _)| host).collect()
}

lazy_static::lazy_static! {
    static ref PEER_NODE_MAP: Mutex<Option<std::collections::HashMap<String, String>>> =
        Mutex::new(None);
}

fn peer_node_map_path() -> std::path::PathBuf {
    Config::path("peer_node_map.json")
}

pub fn normalize_node(host: &str) -> String {
    host.split(':').next().unwrap_or(host).trim().to_lowercase()
}

fn with_peer_node_map<R>(
    f: impl FnOnce(&mut std::collections::HashMap<String, String>) -> R,
) -> R {
    let mut guard = match PEER_NODE_MAP.lock() {
        Ok(g) => g,
        Err(poisoned) => poisoned.into_inner(),
    };
    if guard.is_none() {
        let loaded = std::fs::read_to_string(peer_node_map_path())
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();
        *guard = Some(loaded);
    }
    let map = guard.as_mut().unwrap();
    let res = f(map);
    if let Ok(s) = serde_json::to_string(&*map) {
        let _ = std::fs::write(peer_node_map_path(), s);
    }
    res
}

pub fn remember_peer_server(peer: &str, server: &str) {
    if peer.is_empty() || server.is_empty() {
        return;
    }
    let node = normalize_node(server);
    let changed = with_peer_node_map(|map| {
        if map.get(peer) == Some(&node) {
            return false;
        }
        map.insert(peer.to_owned(), node.clone());
        true
    });
    if changed {
        log::info!("peer node affinity: {} -> {}", peer, node);
    }
}

pub fn forget_peer_server(peer: &str, server: &str) {
    let node = normalize_node(server);
    let changed = with_peer_node_map(|map| {
        if map.get(peer) == Some(&node) {
            map.remove(peer);
            true
        } else {
            false
        }
    });
    if changed {
        log::info!("peer node affinity: dropped {} -> {}", peer, node);
    }
}

pub fn preferred_server_for_peer(peer: &str) -> Option<String> {
    with_peer_node_map(|map| map.get(peer).cloned())
}

pub async fn peer_server_candidates(peer: &str) -> Vec<String> {
    let servers = Config::get_rendezvous_servers();
    if servers.len() < 2 {
        return servers;
    }
    let mut out: Vec<String> = Vec::new();
    let mut health = rendezvous_servers_by_health().await;
    if preferred_server_for_peer(peer).is_none() && health.len() > 1 {
        let offset = CONTROLLER_ROLL.fetch_add(1, Ordering::Relaxed) % health.len();
        health.rotate_left(offset);
    }
    if let Some(pref) = preferred_server_for_peer(peer) {
        if let Some(hit) = servers.iter().find(|s| normalize_node(s) == pref) {
            out.push(hit.clone());
        }
    }
    for host in health {
        if !out.iter().any(|o| normalize_node(o) == normalize_node(&host)) {
            out.push(host);
        }
    }
    for host in servers {
        if !out.iter().any(|o| normalize_node(o) == normalize_node(&host)) {
            out.push(host);
        }
    }
    out
}

pub fn mark_rendezvous_server_down(host: &str) {
    let host = normalize_node(host);
    Config::update_latency(&host, -1);
    if let Ok(mut cache) = FAILOVER_ORDER.lock() {
        *cache = (Instant::now() - Duration::from_secs(3_600), Vec::new());
    }
    log::info!("rendezvous failover: marked {} as down", host);
}
'''

HOST_BLOCK = r'''
// ---------------------------------------------------------------------------
// Liny host-side rendezvous node rolling
//
// A client that is not signed in never acts as a controller: it is a host that
// has to be found by somebody else. Each hbbs keeps its own ID registry, so a
// host that registers on every node at once looks "present" on nodes that no
// controller can reach it through. In automatic node mode such a host
// registers on one node at a time and keeps rolling (node 1 -> node 2 -> ...)
// until a controller actually reaches the ID. The successful node is pinned,
// so the next start begins there instead of guessing again.
// ---------------------------------------------------------------------------

const HOST_ROTATE_INTERVAL_SECS: u64 = 20;
const HOST_NODE_PIN_OPTION: &str = "host-node-pin";

struct HostRotationState {
    servers: Vec<String>,
    index: usize,
    since: Instant,
    pinned: Option<String>,
    ready: bool,
}

lazy_static::lazy_static! {
    static ref HOST_ROTATION: Mutex<HostRotationState> = Mutex::new(HostRotationState {
        servers: Vec::new(),
        index: 0,
        since: Instant::now(),
        pinned: None,
        ready: false,
    });
}

static HOST_ROTATE_WATCHDOG: AtomicBool = AtomicBool::new(false);

fn with_host_rotation<R>(f: impl FnOnce(&mut HostRotationState) -> R) -> R {
    match HOST_ROTATION.lock() {
        Ok(mut guard) => f(&mut guard),
        Err(poisoned) => f(&mut poisoned.into_inner()),
    }
}

/// Rolling only applies to an unauthenticated host in automatic node mode:
/// a single node deployment, a node explicitly picked by the user, an explicit
/// opt-out (`auto-rotate-host-node=N`) or a signed-in client all keep the
/// normal multi-node registration.
pub fn host_node_rolling_enabled() -> bool {
    if use_ws() {
        return false;
    }
    if !config::option2bool(
        "auto-rotate-host-node",
        &Config::get_option("auto-rotate-host-node"),
    ) {
        return false;
    }
    if !Config::get_option("custom-rendezvous-server").is_empty() {
        return false;
    }
    if !LocalConfig::get_option("access_token").is_empty() {
        return false;
    }
    Config::get_rendezvous_servers().len() > 1 && rendezvous_failover_enabled()
}

/// Initialise the rolling position, honouring the node that answered a
/// controller last time.
pub fn host_rotation_init() {
    let servers = Config::get_rendezvous_servers();
    let stored_pin = normalize_node(&Config::get_option(HOST_NODE_PIN_OPTION));
    let pin_index = if stored_pin.is_empty() {
        None
    } else {
        servers
            .iter()
            .position(|s| normalize_node(s) == stored_pin)
    };
    with_host_rotation(|st| {
        if st.ready {
            // The mediator restarts itself on every node switch and this
            // function may run again. Keep the position `host_rotation_advance`
            // just moved, otherwise the host would be pushed back to the first
            // node and never actually rotate.
            if let Some(i) = pin_index {
                st.index = i;
                st.pinned = Some(stored_pin.clone());
            } else {
                // No pin, or the pinned node is no longer part of the
                // deployment: resume rolling from the current position.
                st.pinned = None;
                if st.index >= servers.len() {
                    st.index = 0;
                }
            }
            st.servers = servers;
            return;
        }
        st.servers = servers;
        st.index = pin_index.unwrap_or(0);
        st.since = Instant::now();
        st.pinned = if pin_index.is_some() {
            Some(stored_pin)
        } else {
            None
        };
        st.ready = true;
    });
}

/// Forget the node a controller last reached us on and allow rolling again.
pub fn clear_host_node_pin() {
    Config::set_option(HOST_NODE_PIN_OPTION.to_owned(), String::new());
    with_host_rotation(|st| {
        st.pinned = None;
        st.since = Instant::now();
    });
}

/// Only one watchdog may run: every mediator restart may spawn a new one, and
/// several watchdogs would advance the node twice per interval.
pub fn host_rotation_watchdog_claim() -> bool {
    !HOST_ROTATE_WATCHDOG.swap(true, Ordering::SeqCst)
}

/// The one node to register on right now. `None` means "use every configured
/// node" (rolling disabled, or already pinned by a successful connection).
pub fn host_rotation_target() -> Option<String> {
    if !host_node_rolling_enabled() {
        return None;
    }
    with_host_rotation(|st| {
        if !st.ready || st.pinned.is_some() || st.servers.len() < 2 {
            return None;
        }
        st.servers.get(st.index).cloned()
    })
}

pub fn host_rotation_pinned() -> Option<String> {
    with_host_rotation(|st| st.pinned.clone())
}

fn host_rotation_due() -> bool {
    with_host_rotation(|st| {
        st.ready
            && st.pinned.is_none()
            && st.since.elapsed().as_secs() >= HOST_ROTATE_INTERVAL_SECS
    })
}

/// Leave the current node for the next one, round robin.
pub fn host_rotation_advance() -> Option<String> {
    with_host_rotation(|st| {
        if !st.ready || st.servers.len() < 2 {
            return None;
        }
        st.index = (st.index + 1) % st.servers.len();
        st.since = Instant::now();
        st.servers.get(st.index).cloned()
    })
}

/// A controller reached this host over `server`: stop rolling and remember the
/// node, so the next start begins there instead of guessing again.
pub fn note_host_peer_connected(server: &str) {
    let node = normalize_node(server);
    if node.is_empty() {
        return;
    }
    let stopped = with_host_rotation(|st| {
        if st.pinned.is_some() {
            return false;
        }
        st.pinned = Some(node.clone());
        st.since = Instant::now();
        true
    });
    if stopped {
        Config::set_option(HOST_NODE_PIN_OPTION.to_owned(), node.clone());
        log::info!(
            "host node rolling: a controller reached us on {}, staying on it",
            node
        );
    }
}

/// Keep the host moving between nodes until a controller finds it.
pub async fn host_rotation_watchdog() {
    if !host_node_rolling_enabled() {
        HOST_ROTATE_WATCHDOG.store(false, Ordering::SeqCst);
        return;
    }
    loop {
        tokio::time::sleep(Duration::from_secs(1)).await;
        if host_rotation_pinned().is_some() {
            log::info!("host node rolling: pinned, watchdog stops");
            HOST_ROTATE_WATCHDOG.store(false, Ordering::SeqCst);
            return;
        }
        if !host_node_rolling_enabled() {
            // A signed-in account or a manual pick ends the rolling for good.
            log::info!("host node rolling: disabled, watchdog stops");
            HOST_ROTATE_WATCHDOG.store(false, Ordering::SeqCst);
            return;
        }
        if !host_rotation_due() {
            continue;
        }
        if let Some(next) = host_rotation_advance() {
            log::info!(
                "host node rolling: no controller yet, switching to {}",
                next
            );
            // `rendezvous_mediator` is not compiled for iOS, where a host does
            // not run at all.
            #[cfg(not(any(target_os = "ios")))]
            crate::rendezvous_mediator::RendezvousMediator::restart();
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }
}
'''


def patch_config(root, nodes):
    path = os.path.join(root, "libs/hbb_common/src/config.rs")
    text = read(path)
    arr = ", ".join(f'"{n}"' for n in nodes)
    text = sub_once(
        text,
        'pub const RENDEZVOUS_SERVERS: &[&str] = &["rs-ny.rustdesk.com"];',
        f"pub const RENDEZVOUS_SERVERS: &[&str] = &[{arr}];",
        "config: default node list",
    )
    old = """        let s = Self::get_option("custom-rendezvous-server");
        if !s.is_empty() {
            return vec![s];
        }"""
    new = """        let s = Self::get_option("custom-rendezvous-server");
        if !s.is_empty() {
            // [liny-multinode] A node pinned by the client config stays first,
            // while every other deployment node remains a standby candidate.
            let host = s.split(':').next().unwrap_or("").to_owned();
            if RENDEZVOUS_SERVERS.iter().any(|n| *n == host.as_str()) {
                let mut servers = vec![s.clone()];
                for node in RENDEZVOUS_SERVERS.iter() {
                    if *node != host.as_str() {
                        servers.push(node.to_string());
                    }
                }
                return servers;
            }
            return vec![s];
        }"""
    if "RENDEZVOUS_SERVERS.iter().any(|n| *n == host.as_str())" in text:
        print(f"{MARK} config: keep standby nodes: already applied")
    else:
        text = sub_once(text, old, new, "config: keep standby nodes")

    # Bake the server public key into the client, so a blank "Key" field in the
    # console build form still talks to the self-hosted hbbs instead of falling
    # back to the official RustDesk key.
    if '"' in PUB_KEY:
        raise SystemExit(f"{MARK} config: invalid public key {PUB_KEY!r}")
    key_pattern = re.compile(r'pub const RS_PUB_KEY: &str = "[^"]*";')
    if len(key_pattern.findall(text)) != 1:
        raise SystemExit(f"{MARK} config: RS_PUB_KEY anchor not found exactly once")
    if f'pub const RS_PUB_KEY: &str = "{PUB_KEY}";' not in text:
        text = key_pattern.sub(f'pub const RS_PUB_KEY: &str = "{PUB_KEY}";', text, count=1)
        print(f"{MARK} config: baked public key")
    else:
        print(f"{MARK} config: public key already baked")
    write(path, text)


def patch_common(root):
    path = os.path.join(root, "src/common.rs")
    text = read(path)
    if "atomic::{AtomicBool, AtomicUsize, Ordering}," in text:
        print(f"{MARK} common: atomic import already applied")
    elif "        atomic::{AtomicUsize, Ordering}," in text:
        # Upgrade a tree patched by an older revision of this script.
        text = text.replace(
            "        atomic::{AtomicUsize, Ordering},",
            "        atomic::{AtomicBool, AtomicUsize, Ordering},",
            1,
        )
        print(f"{MARK} common: atomic import upgraded")
    else:
        text = sub_once(
            text,
            "    sync::{Arc, Mutex, RwLock},",
            "    sync::{\n        atomic::{AtomicBool, AtomicUsize, Ordering},\n        Arc, Mutex, RwLock,\n    },",
            "common: atomic import",
        )
    anchor = "pub async fn get_rendezvous_server(ms_timeout: u64) -> (String, Vec<String>, bool) {"
    block = COMMON_BLOCK.replace("{{RELAY_SERVER}}", RELAY_SERVER)
    if "Liny multi-node rendezvous failover" not in text:
        text = sub_once(text, anchor, block + "\n" + anchor, "common: failover block")
    else:
        print(f"{MARK} common: failover block already applied")
        relay_pattern = re.compile(r'pub const DEFAULT_RELAY_SERVER: &str = "[^"]*";')
        if relay_pattern.search(text):
            text = relay_pattern.sub(
                f'pub const DEFAULT_RELAY_SERVER: &str = "{RELAY_SERVER}";', text, count=1
            )
        else:
            probe_anchor = """lazy_static::lazy_static! {
    /// (probe timestamp, servers ordered by health then latency)"""
            text = sub_once(
                text,
                probe_anchor,
                f'pub const DEFAULT_RELAY_SERVER: &str = "{RELAY_SERVER}";\n\n' + probe_anchor,
                "common: relay default",
            )
    if "Liny host-side rendezvous node rolling" not in text:
        text = sub_once(
            text,
            anchor,
            HOST_BLOCK + "\n" + anchor,
            "common: host rotation block",
        )
    else:
        print(f"{MARK} common: host rotation block already applied")
    old = """    let c = if b.contains(&a) {
        b = b.drain(..).filter(|x| x != &a).collect();
        true
    } else {
        a = b.pop().unwrap_or(a);
        false
    };
    (a, b, c)
}"""
    new = """    let c = if b.contains(&a) {
        b = b.drain(..).filter(|x| x != &a).collect();
        true
    } else {
        a = b.pop().unwrap_or(a);
        false
    };
    // [liny-multinode] Never dial a node that is down while a standby is alive.
    if rendezvous_failover_enabled() {
        let mut ordered = rendezvous_servers_by_health().await;
        let order: Vec<String> = ordered
            .drain(..)
            .map(|x| socket_client::check_port(x, config::RENDEZVOUS_PORT))
            .collect();
        if let Some(active) = order.first().cloned() {
            let mut candidates: Vec<String> = vec![active.clone()];
            for host in order.into_iter().skip(1) {
                if host != active && !candidates.contains(&host) {
                    candidates.push(host);
                }
            }
            for host in b.iter().chain(std::iter::once(&a)) {
                if host != &active && !candidates.contains(host) {
                    candidates.push(host.clone());
                }
            }
            let active = candidates.remove(0);
            if active != a {
                log::info!("rendezvous failover: dialing {} instead of {}", active, a);
            }
            return (active, candidates, true);
        }
    }
    (a, b, c)
}"""
    text = sub_once(text, old, new, "common: health ordered get_rendezvous_server")
    write(path, text)


WRAPPER = r'''    /// Start a new connection, searching the configured nodes when the first
    /// node does not know the peer. Each hbbs keeps its own ID registry, so a
    /// healthy node can still answer "ID does not exist" for a host that
    /// registered on the other node; that answer is used as a routing hint.
    async fn _start(
        peer: &str,
        key: &str,
        token: &str,
        conn_type: ConnType,
        interface: impl Interface,
    ) -> ResultType<(
        (
            Stream,
            bool,
            Option<Vec<u8>>,
            Option<KcpStream>,
            &'static str,
        ),
        (i32, String),
        bool,
    )> {
        let candidates = if crate::rendezvous_failover_enabled() {
            crate::peer_server_candidates(peer).await
        } else {
            Vec::new()
        };
        if candidates.len() < 2 {
            return Self::_start_attempt(
                peer,
                key,
                token,
                conn_type,
                interface,
                candidates.into_iter().next(),
            )
            .await;
        }
        let mut last_err = None;
        for (idx, server) in candidates.iter().enumerate() {
            match Self::_start_attempt(
                peer,
                key,
                token,
                conn_type,
                interface.clone(),
                Some(server.clone()),
            )
            .await
            {
                Ok(ok) => {
                    crate::remember_peer_server(peer, server);
                    return Ok(ok);
                }
                Err(err) => {
                    let text = err.to_string().to_lowercase();
                    let unknown_peer = text.contains("id does not exist")
                        || text.contains("id not exist")
                        || text.contains("id not found");
                    if unknown_peer && idx + 1 < candidates.len() {
                        log::info!(
                            "rendezvous failover: {} does not know peer {}, trying {}",
                            server,
                            peer,
                            candidates[idx + 1]
                        );
                        crate::forget_peer_server(peer, server);
                        last_err = Some(err);
                        continue;
                    }
                    return Err(err);
                }
            }
        }
        Err(last_err.unwrap_or_else(|| anyhow!("no rendezvous node knows the peer")))
    }

'''


def patch_client(root):
    path = os.path.join(root, "src/client.rs")
    text = read(path)
    old = "    /// Start a new connection.\n    async fn _start(\n"
    new = WRAPPER + "    /// One dial attempt against one concrete node.\n    async fn _start_attempt(\n"
    if "async fn _start_attempt(" not in text:
        text = sub_once(text, old, new, "client: failover wrapper")
    else:
        print(f"{MARK} client: failover wrapper already applied")
    old = """        conn_type: ConnType,
        interface: impl Interface,
    ) -> ResultType<(
        (
            Stream,
            bool,
            Option<Vec<u8>>,
            Option<KcpStream>,
            &'static str,
        ),
        (i32, String),
        bool,
    )> {
        if config::is_incoming_only()"""
    new = """        conn_type: ConnType,
        interface: impl Interface,
        forced_server: Option<String>,
    ) -> ResultType<(
        (
            Stream,
            bool,
            Option<Vec<u8>>,
            Option<KcpStream>,
            &'static str,
        ),
        (i32, String),
        bool,
    )> {
        if config::is_incoming_only()"""
    # _start_attempt signature is the first occurrence after the wrapper, but the
    # wrapper itself has the same tail without forced_server.
    if "forced_server: Option<String>," not in text:
        text = sub_once(text, old, new, "client: forced server parameter")
    else:
        print(f"{MARK} client: forced server parameter already applied")
    old = "        let (rendezvous_server, servers, contained) = if other_server.is_empty() {"
    new = """        let (rendezvous_server, servers, contained) = if let Some(forced) = forced_server {
            (check_port(forced, RENDEZVOUS_PORT), Vec::new(), true)
        } else if other_server.is_empty() {"""
    text = sub_once(text, old, new, "client: apply forced server")
    write(path, text)


def patch_mediator(root):
    path = os.path.join(root, "src/rendezvous_mediator.rs")
    text = read(path)
    relay_old = """    fn get_relay_server(&self, provided_by_rendezvous_server: String) -> String {
        let mut relay_server = Config::get_option("relay-server");
        if relay_server.is_empty() {
            relay_server = provided_by_rendezvous_server;
        }
        if relay_server.is_empty() {
            relay_server = crate::increase_port(&self.host, 1);
        }
        relay_server
    }"""
    relay_new = """    fn get_relay_server(&self, provided_by_rendezvous_server: String) -> String {
        let mut relay_server = Config::get_option("relay-server");
        if relay_server.is_empty() {
            relay_server = provided_by_rendezvous_server;
        }
        // [liny-baked] Neither the client config nor hbbs named a relay, use
        // the deployment relay baked in at build time instead of host:21117.
        if relay_server.is_empty() {
            relay_server = crate::common::DEFAULT_RELAY_SERVER.to_owned();
        }
        if relay_server.is_empty() {
            relay_server = crate::increase_port(&self.host, 1);
        }
        relay_server
    }"""
    text = sub_once(text, relay_old, relay_new, "mediator: baked relay default")
    if "crate::host_rotation_init();" not in text:
        text = sub_once(
            text,
            """        check_zombie();
        let server = new_server();
        if config::option2bool("stop-service", &Config::get_option("stop-service")) {""",
            """        check_zombie();
        let server = new_server();
        // [liny-multinode] Host-side node rolling: a client that is not signed
        // in is a pure host, so it registers on one node at a time and keeps
        // moving until a controller finds it there.
        crate::host_rotation_init();
        if crate::host_rotation_watchdog_claim() {
            tokio::spawn(async move {
                crate::host_rotation_watchdog().await;
            });
        }
        if config::option2bool("stop-service", &Config::get_option("stop-service")) {""",
            "mediator: host rotation init",
        )
    else:
        print(f"{MARK} mediator: host rotation init already applied")
    old = """                let mut futs = Vec::new();
                let servers = Config::get_rendezvous_servers();
                SHOULD_EXIT.store(false, Ordering::SeqCst);
                MANUAL_RESTARTED.store(false, Ordering::SeqCst);
                for host in servers.clone() {
                    let server = server.clone();
                    let timeout = timeout.clone();
                    futs.push(tokio::spawn(async move {
                        if let Err(err) = Self::start(server, host).await {
                            let err = format!("rendezvous mediator error: {err}");
                            // When user reboot, there might be below error, waiting too long
                            // (CONNECT_TIMEOUT 18s) will make user think there is bug
                            if err.contains("10054") || err.contains("11001") {
                                // No such host is known. (os error 11001)
                                // An existing connection was forcibly closed by the remote host. (os error 10054): also happens for UDP
                                *timeout.write().unwrap() = 3000;
                            }
                            log::error!("{err}");
                        }
                        // SHOULD_EXIT here is to ensure once one exits, the others also exit.
                        SHOULD_EXIT.store(true, Ordering::SeqCst);
                    }));
                }
                join_all(futs).await;"""
    new = """                let mut futs = Vec::new();
                let mut servers = Config::get_rendezvous_servers();
                // [liny-multinode] Rolling host: register on a single node, so
                // a controller that cannot find the ID here is answered by the
                // next node instead of by a node this host never joined.
                if crate::host_node_rolling_enabled() {
                    if let Some(target) = crate::host_rotation_target() {
                        servers = vec![target];
                    }
                }
                // [liny-multinode] A standby node that is down must not tear
                // the healthy node's registration down: join_all waits for all
                // siblings while one failure sets SHOULD_EXIT for the others.
                // Standby nodes therefore retry in their own loop and never end
                // the cycle while a live registration exists.
                let live = if servers.len() > 1 {
                    crate::rendezvous_live_servers().await
                } else {
                    Vec::new()
                };
                SHOULD_EXIT.store(false, Ordering::SeqCst);
                MANUAL_RESTARTED.store(false, Ordering::SeqCst);
                for host in servers.clone() {
                    let server = server.clone();
                    let timeout = timeout.clone();
                    let standby = !live.is_empty() && !live.contains(&host);
                    futs.push(tokio::spawn(async move {
                        loop {
                            if standby && SHOULD_EXIT.load(Ordering::SeqCst) {
                                return;
                            }
                            match Self::start(server.clone(), host.clone()).await {
                                Ok(_) => {
                                    // A standby registration dropped: retry it
                                    // without disturbing the healthy primary.
                                    if standby {
                                        sleep(20.0).await;
                                        continue;
                                    }
                                }
                                Err(err) => {
                                    let err = format!("rendezvous mediator error: {err}");
                                    // When user reboot, there might be below error, waiting too long
                                    // (CONNECT_TIMEOUT 18s) will make user think there is bug
                                    if err.contains("10054") || err.contains("11001") {
                                        // No such host is known. (os error 11001)
                                        // An existing connection was forcibly closed by the remote host. (os error 10054): also happens for UDP
                                        *timeout.write().unwrap() = 3000;
                                    }
                                    log::error!("{err}");
                                    if standby {
                                        sleep(20.0).await;
                                        continue;
                                    }
                                }
                            }
                            // SHOULD_EXIT here is to ensure once one exits, the others also exit.
                            SHOULD_EXIT.store(true, Ordering::SeqCst);
                            return;
                        }
                    }));
                }
                join_all(futs).await;"""
    if new in text:
        print(f"{MARK} mediator: standby retry already applied")
    elif "A standby node that is down must not tear" in text:
        # A tree patched by an older revision that used a slightly different
        # standby block: keep it instead of failing the whole build.
        print(f"{MARK} mediator: standby retry already applied (legacy variant)")
    else:
        text = sub_once(text, old, new, "mediator: standby retry")
    if "crate::host_rotation_target()" not in text:
        # Upgrade a tree patched before host rolling existed.
        text = sub_once(
            text,
            "                let servers = Config::get_rendezvous_servers();\n",
            """                let mut servers = Config::get_rendezvous_servers();
                if crate::host_node_rolling_enabled() {
                    if let Some(target) = crate::host_rotation_target() {
                        servers = vec![target];
                    }
                }
""",
            "mediator: rolling host single node",
        )
    else:
        print(f"{MARK} mediator: rolling host single node already applied")
    if "crate::note_host_peer_connected" not in text:
        text = sub_once(
            text,
            """        // skip duplicate punch hole messages
        if last.0 == peer_addr && last.1.elapsed().as_millis() < 100 {
            return Ok(());
        }""",
            """        // skip duplicate punch hole messages
        if last.0 == peer_addr && last.1.elapsed().as_millis() < 100 {
            return Ok(());
        }
        // [liny-multinode] A controller reached this host over this node, stop
        // rolling and start here next time.
        crate::note_host_peer_connected(&self.host);""",
            "mediator: pin node on punch hole",
        )
    else:
        print(f"{MARK} mediator: pin node on punch hole already applied")
    write(path, text)


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: apply-multinode.py <source-root> [node1,node2]")
    root = os.path.abspath(sys.argv[1])
    nodes = ["linybot.top", "rust.linybot.top"]
    if len(sys.argv) > 2 and sys.argv[2].strip():
        nodes = [n.strip() for n in sys.argv[2].split(",") if n.strip()]
    if len(nodes) < 2:
        print(f"{MARK} fewer than two nodes, skipping")
        return
    print(f"{MARK} source={root} nodes={nodes}")
    patch_config(root, nodes)
    patch_common(root)
    patch_client(root)
    patch_mediator(root)
    print(f"{MARK} done")


if __name__ == "__main__":
    main()
