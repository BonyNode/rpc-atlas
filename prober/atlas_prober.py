#!/usr/bin/env python3
"""Gno RPC Atlas prober.

Reads the endpoint list from the Atlas realm (ProbeTargets), measures each
endpoint once, and reports the results on-chain with one ProbeBatch call per
50 endpoints. Python 3 standard library only; transactions are signed by the
gnokey binary, so this script never touches private keys.

  rpc      GET <url>/status: height from sync_info, ok only if node_info.network
           equals the listed chain id
  ws       websocket handshake + JSON-RPC "status" over the socket, same checks
  gnoweb   GET <url>: ok on HTTP 200, no height
  indexer  POST GraphQL { latestBlockHeight }: height if present, else ok on 200

Usage:
  atlas_prober.py --realm gno.land/r/<addr>/atlas --key <name> \
      --home <gnokey home> --password-file <file> [--dry-run]
"""

import argparse
import base64
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 10
MAX_LATENCY_MS = 120000  # realm limit
BATCH_MAX = 50  # realm limit
USER_AGENT = "gno-rpc-atlas-prober/0.1"


def now_ms():
    return time.monotonic() * 1000.0


def http(url, body=None):
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return r.status, r.read(1 << 20)


def status_height(doc, chain_id):
    """Height from a tm2 /status result, or None if the chain id differs."""
    res = doc.get("result") or {}
    network = (res.get("node_info") or {}).get("network")
    if network != chain_id:
        return None
    return int((res.get("sync_info") or {}).get("latest_block_height") or 0)


def probe_rpc(url, chain_id):
    _, body = http(url.rstrip("/") + "/status")
    h = status_height(json.loads(body), chain_id)
    return (h or 0), (h is not None and h > 0)


def probe_ws(url, chain_id):
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname, u.port or 443
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    raw = socket.create_connection((host, port), timeout=TIMEOUT_S)
    s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\nUser-Agent: {USER_AGENT}\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk:
                return 0, False
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            return 0, False
        buf = head.split(b"\r\n\r\n", 1)[1]
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "status", "params": {}}).encode()
        mask = os.urandom(4)
        frame = bytearray([0x81])
        n = len(payload)
        if n < 126:
            frame.append(0x80 | n)
        else:
            frame += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        frame += mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        s.sendall(frame)

        def need(k):
            nonlocal buf
            while len(buf) < k:
                chunk = s.recv(65536)
                if not chunk:
                    raise ConnectionError("websocket closed")
                buf += chunk

        need(2)
        ln = buf[1] & 0x7F
        off = 2
        if ln == 126:
            need(4)
            ln, off = int.from_bytes(buf[2:4], "big"), 4
        elif ln == 127:
            need(10)
            ln, off = int.from_bytes(buf[2:10], "big"), 10
        need(off + ln)
        h = status_height(json.loads(buf[off:off + ln]), chain_id)
        return (h or 0), (h is not None and h > 0)
    finally:
        s.close()


def probe_gnoweb(url, chain_id):
    code, _ = http(url)
    return 0, code == 200


def probe_indexer(url, chain_id):
    code, body = http(url, json.dumps({"query": "{ latestBlockHeight }"}).encode())
    try:
        h = int(json.loads(body)["data"]["latestBlockHeight"])
        return h, h > 0
    except (ValueError, KeyError, TypeError):
        return 0, code == 200


PROBES = {"rpc": probe_rpc, "ws": probe_ws, "gnoweb": probe_gnoweb, "indexer": probe_indexer}


def measure(kind, url, chain_id):
    start = now_ms()
    try:
        height, ok = PROBES[kind](url, chain_id)
    except (OSError, ValueError, KeyError, urllib.error.URLError, ssl.SSLError, ConnectionError):
        height, ok = 0, False
    latency = min(int(now_ms() - start), MAX_LATENCY_MS)
    return (height if ok else 0), latency, ok


def qeval(a, expr):
    out = subprocess.run(
        [a.gnokey, "query", "vm/qeval", "-remote", a.remote, "-data", f"{a.realm}.{expr}"],
        capture_output=True, text=True, timeout=60,
    ).stdout
    m = re.search(r'^data: \((".*") string\)\s*$', out, re.M | re.S)
    if not m:
        raise RuntimeError("qeval returned no string: " + (out.strip().splitlines() or ["no output"])[-1][:200])
    return json.loads(m.group(1))


def targets(a):
    rows = []
    for line in qeval(a, "ProbeTargets()").splitlines():
        parts = line.split(" ")
        if len(parts) == 4 and parts[0].isdigit() and parts[1] in PROBES:
            rows.append((int(parts[0]), parts[1], parts[2], parts[3]))
    return rows


def send_batch(a, entries):
    batch = ";".join(entries)
    gas = 5_000_000 + 3_500_000 * len(entries)  # onyx-1: ~3.9M base, ~2.9M per refreshed entry
    fee = gas // 1000 + 1  # onyx-1 minimum gas price: 1ugnot per 1000 gas
    deposit = 200_000 * len(entries)  # storage for first probes; refreshes need none
    cmd = [
        a.gnokey, "maketx", "call", "-pkgpath", a.realm, "-func", "ProbeBatch", "-args", batch,
        "-gas-wanted", str(gas), "-gas-fee", f"{fee}ugnot", "-max-deposit", f"{deposit}ugnot",
        "-chainid", a.chain_id, "-remote", a.remote, "-broadcast",
        "-insecure-password-stdin", "-home", a.home, a.key,
    ]
    with open(a.password_file, "rb") as pw:
        r = subprocess.run(cmd, stdin=pw, capture_output=True, text=True, timeout=120)
    out = r.stdout + r.stderr
    get = lambda k: (re.search(rf"^{k}:\s*(\S+)", out, re.M) or [None, None])[1]
    return {"ok": "OK!" in out, "height": get("HEIGHT"), "gas_used": get("GAS USED"),
            "error": None if "OK!" in out else (out.strip().splitlines() or ["?"])[-1][:200]}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--realm", required=True, help="e.g. gno.land/r/<addr>/atlas")
    p.add_argument("--remote", default="https://rpc.onyx.testnets.gno.land:443")
    p.add_argument("--chain-id", default="onyx-1", help="chain the transactions are sent to")
    p.add_argument("--gnokey", default="gnokey")
    p.add_argument("--home", help="gnokey home with the prober key")
    p.add_argument("--key", help="gnokey key name")
    p.add_argument("--password-file", help="file with the key password (sent to gnokey on stdin)")
    p.add_argument("--dry-run", action="store_true", help="measure and print, send nothing")
    a = p.parse_args()
    if not a.dry_run and not (a.home and a.key and a.password_file):
        p.error("--home, --key and --password-file are required unless --dry-run")

    rows = targets(a)
    entries, report = [], []
    for eid, kind, chain, url in rows:
        height, latency, ok = measure(kind, url, chain)
        entries.append(f"{eid}:{height}:{latency}:{1 if ok else 0}")
        report.append({"id": eid, "kind": kind, "chain": chain, "ok": ok, "height": height, "latency_ms": latency})
    sent = []
    if not a.dry_run:
        for i in range(0, len(entries), BATCH_MAX):
            sent.append(send_batch(a, entries[i:i + BATCH_MAX]))
    print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "realm": a.realm,
                      "probes": report, "dry_run": a.dry_run, "tx": sent}))
    return 0 if all(t["ok"] for t in sent) else 1


if __name__ == "__main__":
    sys.exit(main())
