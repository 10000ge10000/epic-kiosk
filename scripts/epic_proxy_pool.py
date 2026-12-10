#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build/refresh the dedicated Epic Kiosk airport proxy pool.

This script turns a Clash/Mihomo subscription into a fixed set of local mixed
listeners (one listener per verified exit IP), so the worker can spread
accounts across many independent egress IPs instead of sharing a handful of
WARP exits.

The subscription URL is read from a file (never from a command-line argument)
and is never printed. Generated config contains proxy credentials and must
stay outside the repository with mode 0600.

Typical use:
    python3 scripts/epic_proxy_pool.py --apply
    python3 scripts/epic_proxy_pool.py --subscription-file /tmp/sub.yaml --no-probe --apply

The generated state.json is an audit trail: port -> node name / exit IP.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

DEFAULT_URL_FILE = "/opt/epic-kiosk-private/secrets/proxy_subscription_url"
DEFAULT_OUTPUT = "/opt/epic-kiosk-private/proxy/config.yaml"
DEFAULT_STATE = "/opt/epic-kiosk-private/proxy/state.json"
PROBE_CONTAINER = "epic-proxy-screener"
PROBE_API_PORT = 29092
PROBE_BASE_PORT = 28200


def _read_url(url_file: str) -> str:
    path = Path(url_file)
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"subscription URL file is empty: {path}")
    return text


def _fetch_subscription(url_file: str = "", subscription_file: str = "") -> dict:
    if subscription_file:
        return yaml.safe_load(Path(subscription_file).read_text(encoding="utf-8")) or {}
    url = _read_url(url_file)
    req = urllib.request.Request(
        url, headers={"User-Agent": "clash-verge/v1.7.7 (Mihomo)"}
    )
    with urllib.request.urlopen(req, timeout=40) as response:
        return yaml.safe_load(response.read().decode("utf-8", errors="ignore")) or {}


def _country_of(name: str) -> str:
    return (name.split("-", 1)[0] if "-" in name else "").upper()


def _select_candidates(proxies: list[dict], countries: set[str]) -> list[dict]:
    selected: list[dict] = []
    seen_endpoint: set[tuple] = set()
    for proxy in proxies:
        if not isinstance(proxy, dict):
            continue
        name = str(proxy.get("name") or "").strip()
        server = str(proxy.get("server") or "").strip()
        port = proxy.get("port")
        ptype = str(proxy.get("type") or "").strip().lower()
        if not name or not server or not port or not ptype:
            continue
        if countries and _country_of(name) not in countries:
            continue
        key = (server, int(port), ptype)
        if key in seen_endpoint:
            continue
        seen_endpoint.add(key)
        selected.append(proxy)
    return selected


def _write_probe_config(candidates: list[dict], path: str) -> None:
    listeners = []
    for index, proxy in enumerate(candidates):
        listeners.append(
            {
                "name": f"probe-{index}",
                "type": "mixed",
                "port": PROBE_BASE_PORT + index,
                "listen": "127.0.0.1",
                "proxy": proxy["name"],
            }
        )
    config = {
        "mixed-port": 27892,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "warning",
        "external-controller": f"127.0.0.1:{PROBE_API_PORT}",
        "proxies": candidates,
        "listeners": listeners,
        "rules": ["MATCH,DIRECT"],
    }
    Path(path).write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def _start_probe_container(config_path: str) -> None:
    subprocess.run(["docker", "rm", "-f", PROBE_CONTAINER], capture_output=True)
    result = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            PROBE_CONTAINER,
            "--net=host",
            "-v",
            f"{config_path}:/root/.config/mihomo/config.yaml:ro",
            "metacubex/mihomo:latest",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"failed to start probe container: {result.stderr.strip()[:300]}")
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{PROBE_API_PORT}/version", timeout=2
            ) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    logs = subprocess.run(
        ["docker", "logs", "--tail", "40", PROBE_CONTAINER],
        capture_output=True,
        text=True,
    )
    subprocess.run(["docker", "rm", "-f", PROBE_CONTAINER], capture_output=True)
    raise SystemExit(f"probe container did not become ready:\n{logs.stdout}\n{logs.stderr}")


def _probe_one(item: tuple[int, dict]) -> dict:
    index, proxy = item
    proxy_url = f"http://127.0.0.1:{PROBE_BASE_PORT + index}"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )
    started = time.time()
    result = {
        "index": index,
        "name": proxy.get("name"),
        "type": proxy.get("type"),
        "server": proxy.get("server"),
        "port": proxy.get("port"),
    }
    try:
        with opener.open("https://api.ipify.org", timeout=8) as response:
            result["exit_ip"] = response.read().decode("utf-8", errors="ignore").strip()
        result["ok"] = bool(result.get("exit_ip"))
    except Exception as exc:
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    result["latency_ms"] = int((time.time() - started) * 1000)
    return result


def _probe_candidates(candidates: list[dict], config_path: str) -> list[dict]:
    _write_probe_config(candidates, config_path)
    _start_probe_container(config_path)
    results: list[dict] = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as executor:
            futures = [executor.submit(_probe_one, item) for item in enumerate(candidates)]
            for future in concurrent.futures.as_completed(futures):
                results.append(future.result())
    finally:
        subprocess.run(["docker", "rm", "-f", PROBE_CONTAINER], capture_output=True)
    results.sort(key=lambda item: item["index"])
    return results


def _pick_unique(probe_results: list[dict], max_nodes: int) -> list[dict]:
    """Keep one proxy per real exit IP, preferring the fastest sample."""
    best_by_ip: dict[str, dict] = {}
    for result in probe_results:
        if not result.get("ok") or not result.get("exit_ip"):
            continue
        ip = result["exit_ip"]
        current = best_by_ip.get(ip)
        if current is None or result["latency_ms"] < current["latency_ms"]:
            best_by_ip[ip] = result
    chosen = sorted(best_by_ip.values(), key=lambda item: str(item["name"]))
    return chosen[:max_nodes]


def _build_config(chosen: list[dict], base_port: int) -> dict:
    # Look the original proxy definition up by name; probe results are only metadata.
    return {
        "mixed-port": 7890,
        "allow-lan": True,
        "mode": "rule",
        "log-level": "warning",
        "external-controller": "0.0.0.0:9090",
        "proxies": [item["_proxy"] for item in chosen],
        "listeners": [
            {
                "name": f"epic-{index:03d}",
                "type": "mixed",
                "port": base_port + index,
                "listen": "0.0.0.0",
                "proxy": item["_proxy"]["name"],
            }
            for index, item in enumerate(chosen)
        ],
        "rules": ["MATCH,DIRECT"],
    }


def _apply_config(config_path: str, restart_container: str, only_if_idle: bool) -> bool:
    if only_if_idle:
        proc = subprocess.run(
            ["docker", "top", "epic-worker"], capture_output=True, text=True
        )
        if "app/deploy.py" in proc.stdout:
            print("skip apply: a claim task is running")
            return False
    if restart_container:
        result = subprocess.run(
            ["docker", "restart", restart_container], capture_output=True, text=True
        )
        if result.returncode != 0:
            raise SystemExit(f"docker restart {restart_container} failed: {result.stderr.strip()[:300]}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--subscription-file", default="", help="local Clash YAML (for testing)")
    parser.add_argument("--url-file", default=DEFAULT_URL_FILE)
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--base-port", type=int, default=19200)
    parser.add_argument("--max-nodes", type=int, default=31)
    parser.add_argument("--countries", default="US,CA", help="comma separated prefixes; empty = all")
    parser.add_argument("--no-probe", action="store_true", help="skip liveness probe and keep input order")
    parser.add_argument("--apply", action="store_true", help="restart the mihomo container after writing")
    parser.add_argument("--restart-container", default="epic-airport-proxy")
    parser.add_argument("--only-if-idle", action="store_true")
    args = parser.parse_args()

    data = _fetch_subscription(args.url_file, args.subscription_file)
    raw_proxies = data.get("proxies") or []
    countries = {item.strip().upper() for item in args.countries.split(",") if item.strip()}
    candidates = _select_candidates(raw_proxies, countries)
    if not candidates:
        raise SystemExit("no proxy candidates matched the country filter")

    probe_results = []
    if args.no_probe:
        for index, proxy in enumerate(candidates):
            probe_results.append({"index": index, "ok": True, "exit_ip": f"unknown-{index}",
                                  "latency_ms": 0, "name": proxy.get("name"), "_proxy": proxy})
        chosen = probe_results[: args.max_nodes]
    else:
        with tempfile.TemporaryDirectory(prefix="epic-proxy-") as tmp:
            probe_results = _probe_candidates(candidates, os.path.join(tmp, "probe.yaml"))
        by_name = {proxy["name"]: proxy for proxy in candidates}
        for result in probe_results:
            result["_proxy"] = by_name[result["name"]]
        chosen = _pick_unique(probe_results, args.max_nodes)

    if not chosen:
        raise SystemExit("no healthy proxy found")

    config = _build_config(chosen, args.base_port)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output.with_suffix(output.suffix + ".tmp")
    tmp_output.write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    os.chmod(tmp_output, 0o600)
    os.replace(tmp_output, output)

    state = {
        "generated_at": int(time.time()),
        "base_port": args.base_port,
        "count": len(chosen),
        "nodes": [
            {
                "port": args.base_port + index,
                "name": item["name"],
                "type": item.get("type"),
                "exit_ip": item.get("exit_ip"),
                "latency_ms": item.get("latency_ms"),
            }
            for index, item in enumerate(chosen)
        ],
    }
    state_path = Path(args.state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(state_path, 0o600)

    print(f"generated {output} nodes={len(chosen)} ports={args.base_port}-{args.base_port + len(chosen) - 1}")
    if args.apply:
        applied = _apply_config(str(output), args.restart_container, args.only_if_idle)
        if applied:
            print(f"restarted {args.restart_container}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
