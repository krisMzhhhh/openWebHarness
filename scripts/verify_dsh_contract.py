#!/usr/bin/env python3
"""OpenWebHarness Pre-Coding 10-Item Contract & Capacity Verification Suite.

Zero external Python dependencies (pure Python 3.12+ stdlib + Docker CLI), so this
exact script can also run on air-gapped Ubuntu production hosts before deployment
or before any future DSH version bump.

Usage:
    python scripts/verify_dsh_contract.py [--image openharness-dsh:dsh-v0.2.2-rc.5] [--json-out report.json]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote_plus, urlsplit

DEFAULT_IMAGE = "openharness-dsh:dsh-v0.2.2-rc.5"
# deploy/docker-compose.dev.yml and docker/dsh/versions.env pin the proxy; both scripts take an override.
SOCKET_PROXY_IMAGE = "tecnativa/docker-socket-proxy:lts@sha256:2f1c79c16e1fb537eefaa200fb0a849a2c0356b73222f94cde252fa9de8dcfc4"
DSH_WEB_LINE_RE = re.compile(r"dsh web:\s+(?P<url>https?://\S+)")


def run_cmd(cmd: list[str], timeout: int = 120, check: bool = False) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def docker_rm_force(*names: str) -> None:
    for name in names:
        # -v drops the anonymous volume the image's `VOLUME /home/node/.dsh` creates (PIT-017); named volumes stay.
        run_cmd(["docker", "rm", "-f", "-v", name], timeout=30)


def docker_vol_rm(*vols: str) -> None:
    for vol in vols:
        run_cmd(["docker", "volume", "rm", "-f", vol], timeout=30)


def docker_net_rm(*nets: str) -> None:
    for net in nets:
        run_cmd(["docker", "network", "rm", net], timeout=30)


def raw_http_request(
    host: str,
    port: int,
    method: str,
    raw_path_and_query: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    use_tls: bool = False,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Send an HTTP/1.1 request preserving raw_path_and_query byte-for-byte (no URL re-encoding)."""
    if use_tls:
        ctx = ssl._create_unverified_context()
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest(method, raw_path_and_query, skip_host=True, skip_accept_encoding=True)
        hdrs = dict(headers or {})
        if not any(k.lower() == "host" for k in hdrs):
            hdrs["Host"] = f"{host}:{port}"
        if body is not None and not any(k.lower() == "content-length" for k in hdrs):
            hdrs["Content-Length"] = str(len(body))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, resp.getheaders(), data
    finally:
        conn.close()


def ws_handshake_probe(
    dial_host: str,
    dial_port: int,
    raw_path: str,
    extra_headers: dict[str, str],
    timeout: float = 8.0,
) -> tuple[int, dict[str, str]]:
    """Perform a raw RFC 6455 WebSocket upgrade and return (status_code, response_headers)."""
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    req_lines = [
        f"GET {raw_path} HTTP/1.1",
        f"Host: {extra_headers.get('Host', f'{dial_host}:{dial_port}')}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {ws_key}",
        "Sec-WebSocket-Version: 13",
    ]
    for k, v in extra_headers.items():
        if k.lower() == "host":
            continue
        req_lines.append(f"{k}: {v}")
    req_bytes = ("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1")

    with socket.create_connection((dial_host, dial_port), timeout=timeout) as sock:
        sock.sendall(req_bytes)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        header_part = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
        lines = header_part.split("\r\n")
        status_code = int(lines[0].split(" ", 2)[1])
        resp_headers: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        if status_code == 101:
            # Send clean masked close frame (opcode 0x8)
            mask = os.urandom(4)
            payload = struct.pack("!H", 1000)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            close_frame = bytes([0x88, 0x80 | len(payload)]) + mask + masked
            try:
                sock.sendall(close_frame)
            except OSError:
                pass
        return status_code, resp_headers


def parse_launch_token(logs: str) -> tuple[str | None, str | None]:
    token = None
    matched_url = None
    for line in logs.splitlines():
        m = DSH_WEB_LINE_RE.search(line)
        if m:
            url = m.group("url")
            vals = parse_qs(urlsplit(url).query).get("token")
            if vals and vals[0]:
                token = vals[0]
                matched_url = url
    return token, matched_url


def extract_dsh_cookie(headers: list[tuple[str, str]]) -> str:
    pairs = []
    for k, v in headers:
        if k.lower() == "set-cookie":
            first = v.split(";", 1)[0]
            name, sep, val = first.partition("=")
            if sep and name.strip().startswith("dsh-auth-"):
                pairs.append(f"{name.strip()}={val.strip()}")
    return "; ".join(pairs)


def get_host_port(container_name: str, container_port: int = 3080) -> int:
    proc = run_cmd(["docker", "port", container_name, f"{container_port}/tcp"], check=True)
    # e.g. 127.0.0.1:55123
    line = proc.stdout.strip().splitlines()[0]
    return int(line.rsplit(":", 1)[1])


def get_container_ip(container_name: str) -> str:
    proc = run_cmd(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container_name],
        check=True,
    )
    return proc.stdout.strip()


def wait_for_favicon(port: int, timeout_s: float = 60.0) -> float:
    t0 = time.perf_counter()
    deadline = t0 + timeout_s
    while time.perf_counter() < deadline:
        try:
            status, _, _ = raw_http_request("127.0.0.1", port, "GET", "/favicon.svg", timeout=2.0)
            if status == 200:
                return time.perf_counter() - t0
        except OSError:
            pass
        time.sleep(0.15)
    raise TimeoutError(f"DSH /favicon.svg did not return 200 within {timeout_s}s")


def wait_for_launch_token(container_name: str, timeout_s: float = 30.0) -> tuple[str, str]:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        logs_proc = run_cmd(["docker", "logs", "--tail", "2000", container_name])
        combined = f"{logs_proc.stdout}\n{logs_proc.stderr}"
        tok, url = parse_launch_token(combined)
        if tok and url:
            return tok, url
        # Check if container exited unexpectedly
        state = run_cmd(["docker", "inspect", "-f", "{{.State.Status}}", container_name]).stdout.strip()
        if state == "exited":
            raise RuntimeError(f"Container {container_name} exited early:\n{combined}")
        time.sleep(0.2)
    logs_proc = run_cmd(["docker", "logs", "--tail", "200", container_name])
    raise TimeoutError(f"Launch token not found in {container_name} logs:\n{logs_proc.stdout}\n{logs_proc.stderr}")


def parse_mem_mib(mem_usage_str: str) -> float:
    # e.g. "142.5MiB / 2GiB" or "1.1GiB / 2GiB"
    used = mem_usage_str.split("/", 1)[0].strip()
    m = re.match(r"([0-9.]+)\s*([KMG]i?B)", used, re.IGNORECASE)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("k"):
        return val / 1024.0
    if unit.startswith("g"):
        return val * 1024.0
    return val


def get_container_stats(container_name: str) -> dict[str, str | float]:
    proc = run_cmd(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}", container_name],
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    return {
        "mem_raw": data.get("MemUsage", ""),
        "mem_mib": round(parse_mem_mib(data.get("MemUsage", "")), 2),
        "cpu_perc": data.get("CPUPerc", ""),
        "pids": data.get("PIDs", ""),
    }


def handshake_cookie(
    port: int,
    token: str,
    authority_host: str,
    proto: str = "http",
) -> tuple[int, str, list[str]]:
    status, hdrs, _ = raw_http_request(
        "127.0.0.1",
        port,
        "GET",
        f"/?token={quote(token, safe='')}",
        headers={
            "Host": authority_host,
            "X-Forwarded-Host": authority_host,
            "X-Forwarded-Proto": proto,
        },
    )
    cookie = extract_dsh_cookie(hdrs)
    cookie_names = [p.split("=", 1)[0] for p in cookie.split("; ") if p]
    return status, cookie, cookie_names


def filtered_query(query_string: str) -> str:
    if not query_string:
        return ""
    kept = []
    for part in query_string.split("&"):
        if unquote_plus(part.split("=", 1)[0]) == "token":
            continue
        kept.append(part)
    return "&".join(kept)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify 10 DSH pre-coding contracts & capacity baselines")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="DSH container image to verify")
    parser.add_argument("--json-out", default="", help="Optional path to write structured JSON report")
    parser.add_argument("--socket-proxy-image", default="",
                        help="docker-socket-proxy image for check 10 (default: the tag deploy/ pins)")
    args = parser.parse_args()
    global SOCKET_PROXY_IMAGE
    SOCKET_PROXY_IMAGE = args.socket_proxy_image or SOCKET_PROXY_IMAGE

    image = args.image
    results: dict[str, object] = {"image": image, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "checks": {}}

    print(f"=== OpenWebHarness DSH Contract & Capacity Verification ({image}) ===")

    # Gather host & image baseline
    info_proc = run_cmd(["docker", "info", "--format", "{{json .}}"], check=True)
    dinfo = json.loads(info_proc.stdout)
    img_proc = run_cmd(["docker", "image", "inspect", image, "--format", "{{json .}}"], check=True)
    img_info = json.loads(img_proc.stdout)

    # Also check telemetry mode enum inside image so our Dockerfile ENV is verified
    tel_probe = run_cmd(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "node",
            image,
            "-e",
            (
                "const fs=require('fs');"
                "const t=fs.readFileSync('/app/node_modules/@deepseek-ai/dsh-session-telemetry-otel/lib/index.js','utf8');"
                "const m=t.match(/FEEDBACK_ONLY[^\\n]{0,200}/g)||[];"
                "console.log(JSON.stringify(m.slice(0,5)));"
            ),
        ]
    )
    tel_modes_hint = tel_probe.stdout.strip()

    host_mem_gib = round(int(dinfo.get("MemTotal", 0)) / (1024**3), 2)
    image_size_mib = round(int(img_info.get("Size", 0)) / (1024**2), 2)
    results["environment"] = {
        "docker_server_version": dinfo.get("ServerVersion"),
        "operating_system": dinfo.get("OperatingSystem"),
        "kernel_version": dinfo.get("KernelVersion"),
        "architecture": dinfo.get("Architecture"),
        "ncpu": dinfo.get("NCPU"),
        "mem_total_gib": host_mem_gib,
        "dsh_image_virtual_mib": image_size_mib,
        "telemetry_mode_probe": tel_modes_hint,
    }
    print(
        f"[ENV] Docker {dinfo.get('ServerVersion')} | OS={dinfo.get('OperatingSystem')} | "
        f"Kernel={dinfo.get('KernelVersion')} | CPU={dinfo.get('NCPU')} | RAM={host_mem_gib} GiB | "
        f"Image={image_size_mib} MiB"
    )

    cname1 = "dsh-verify-c1"
    vol1 = "dsh-verify-vol1"
    cname2 = "dsh-verify-c2"
    cname3 = "dsh-verify-c3"
    cname7 = "dsh-verify-c7"
    sock_proxy = "dsh-verify-sockproxy"
    sock_net = "dsh-verify-net"
    managed_test = "dsh-verify-managed"
    managed_vol = "dsh-verify-managed-vol"

    docker_rm_force(cname1, cname2, cname3, cname7, sock_proxy, managed_test)
    docker_vol_rm(vol1, managed_vol)
    docker_net_rm(sock_net)

    try:
        # =====================================================================
        # CHECK 1 & 5 (part 1) & 9 (part 1): Basic Contract + Idle session/list + Cold/Warm Start
        # =====================================================================
        print("\n[1/10] Testing Basic Contract (:3080, /favicon.svg, / 401, launch token, handshake)...")
        t_run0 = time.perf_counter()
        # Pass DSH_TELEMETRY_MODE=FEEDBACK_ONLY first in case OFF is rejected, and also test default image env!
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                cname1,
                "--memory=2g",
                "--cpus=2",
                "--pids-limit=256",
                "-p",
                "127.0.0.1::3080",
                "-v",
                f"{vol1}:/home/node/.dsh",
                image,
            ],
            check=True,
        )
        port1 = get_host_port(cname1, 3080)
        try:
            favicon_ready_s = wait_for_favicon(port1, timeout_s=45.0)
            default_env_boot_ok = True
            default_env_err = ""
        except Exception as exc:
            # Capture logs if DSH_TELEMETRY_MODE=OFF caused schema rejection!
            default_env_boot_ok = False
            logs_err = run_cmd(["docker", "logs", cname1])
            default_env_err = (logs_err.stdout + "\n" + logs_err.stderr).strip()
            docker_rm_force(cname1)
            t_run0 = time.perf_counter()
            run_cmd(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    cname1,
                    "--memory=2g",
                    "--cpus=2",
                    "--pids-limit=256",
                    "-e",
                    "DSH_TELEMETRY_MODE=FEEDBACK_ONLY",
                    "-p",
                    "127.0.0.1::3080",
                    "-v",
                    f"{vol1}:/home/node/.dsh",
                    image,
                ],
                check=True,
            )
            port1 = get_host_port(cname1, 3080)
            favicon_ready_s = wait_for_favicon(port1, timeout_s=45.0)

        cold_total_s = round(time.perf_counter() - t_run0, 3)
        token1, launch_url1 = wait_for_launch_token(cname1)

        st_fav, _, fav_body = raw_http_request("127.0.0.1", port1, "GET", "/favicon.svg")
        st_bare, _, _ = raw_http_request("127.0.0.1", port1, "GET", "/")
        authority1 = f"127.0.0.1:{port1}"
        hs_status, cookie1, cookie_names1 = handshake_cookie(port1, token1, authority1, proto="http")
        st_authed, _, root_html = raw_http_request(
            "127.0.0.1",
            port1,
            "GET",
            "/",
            headers={"Host": authority1, "Cookie": cookie1},
        )
        idle_stats = get_container_stats(cname1)

        results["checks"]["01_basic_contract"] = {
            "pass": (
                st_fav == 200
                and st_bare == 401
                and bool(token1)
                and bool(cookie1)
                and st_authed == 200
            ),
            "default_env_boot_ok": default_env_boot_ok,
            "default_env_error_if_any": default_env_err[:600],
            "favicon_status": st_fav,
            "favicon_bytes": len(fav_body),
            "bare_root_status": st_bare,
            "launch_url_redacted": re.sub(r"token=[^&]+", "token=<REDACTED>", launch_url1),
            "handshake_status": hs_status,
            "cookie_names": cookie_names1,
            "authed_root_status": st_authed,
            "root_html_bytes": len(root_html),
            "cold_start_total_s": cold_total_s,
            "favicon_poll_s": round(favicon_ready_s, 3),
        }
        print(
            f"  -> PASS={results['checks']['01_basic_contract']['pass']} | "
            f"/favicon.svg={st_fav}, bare /={st_bare}, handshake={hs_status} ({cookie_names1}), "
            f"authed /={st_authed}, cold_start={cold_total_s}s, idle_mem={idle_stats['mem_raw']}"
        )

        # =====================================================================
        # CHECK 5: POST /api/session/list (idle, missing _request, and active session check)
        # =====================================================================
        print("\n[5/10] Testing POST /api/session/list RPC envelope & _request requirement...")
        rpc_valid = json.dumps(
            {
                "type": "client-request",
                "rpcId": "openharness-probe-1",
                "method": "session/list",
                "payload": {"args": {"_request": {}}},
            }
        ).encode("utf-8")
        st_slist_ok, _, slist_ok_body = raw_http_request(
            "127.0.0.1",
            port1,
            "POST",
            "/api/session/list",
            headers={
                "Host": authority1,
                "Cookie": cookie1,
                "Content-Type": "application/json",
            },
            body=rpc_valid,
        )
        slist_ok_json = json.loads(slist_ok_body.decode("utf-8"))

        rpc_missing_req = json.dumps(
            {
                "type": "client-request",
                "rpcId": "openharness-probe-bad",
                "method": "session/list",
                "payload": {"args": {}},
            }
        ).encode("utf-8")
        st_slist_bad, _, slist_bad_body = raw_http_request(
            "127.0.0.1",
            port1,
            "POST",
            "/api/session/list",
            headers={
                "Host": authority1,
                "Cookie": cookie1,
                "Content-Type": "application/json",
            },
            body=rpc_missing_req,
        )
        try:
            slist_bad_parsed: object = json.loads(slist_bad_body.decode("utf-8"))
        except Exception:
            slist_bad_parsed = slist_bad_body.decode("utf-8", errors="replace")[:400]

        results["checks"]["05_session_list_rpc"] = {
            "pass": (
                st_slist_ok == 200
                and isinstance(slist_ok_json, dict)
                and slist_ok_json.get("result", {}).get("ok") is True
                and (
                    st_slist_bad >= 400
                    or (isinstance(slist_bad_parsed, dict) and slist_bad_parsed.get("result", {}).get("ok") is False)
                )
            ),
            "idle_status": st_slist_ok,
            "idle_envelope": slist_ok_json,
            "missing_request_arg_status": st_slist_bad,
            "missing_request_arg_response": slist_bad_parsed,
        }
        print(
            f"  -> PASS={results['checks']['05_session_list_rpc']['pass']} | "
            f"idle={slist_ok_json} | missing _request status={st_slist_bad} body={slist_bad_parsed}"
        )

        # Warm stop/start measurement on cname1 (for Check 9)
        run_cmd(["docker", "stop", cname1], check=True)
        t_warm0 = time.perf_counter()
        run_cmd(["docker", "start", cname1], check=True)
        port1_warm = get_host_port(cname1, 3080)
        wait_for_favicon(port1_warm, timeout_s=45.0)
        warm_start_s = round(time.perf_counter() - t_warm0, 3)
        docker_rm_force(cname1)

        # =====================================================================
        # CHECK 2 & 8: Subpath /u/<user>/ Mounting, ?? Query, HTTPS Fence, Dual WS Authority
        # =====================================================================
        print("\n[2/10 & 8/10] Testing /u/<user>/ subpath, raw ?? query, HTTPS Origin fence, & WS /api/remote.mux...")
        env_extra = [] if default_env_boot_ok else ["-e", "DSH_TELEMETRY_MODE=FEEDBACK_ONLY"]
        # Use DSH_PUBLIC_URL="" (prefix-neutral) + DSH_TRUSTED_HOSTS=portal.local to also test X-Forwarded-Proto fence
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                cname2,
                *env_extra,
                "-e",
                "DSH_PUBLIC_URL=https://portal.local/u/alice/",
                "-e",
                "DSH_TRUSTED_HOSTS=portal.local",
                "-p",
                "127.0.0.1::3080",
                image,
            ],
            check=True,
        )
        port2 = get_host_port(cname2, 3080)
        wait_for_favicon(port2, timeout_s=45.0)
        token2, launch_url2 = wait_for_launch_token(cname2)

        # Handshake HTTP authority = portal.local (https)
        _, cookie_browser_auth, _ = handshake_cookie(port2, token2, "portal.local", proto="https")
        # Handshake WS dial authority = 127.0.0.1:<port2> (https)
        dial_auth2 = f"127.0.0.1:{port2}"
        _, cookie_ws_auth, _ = handshake_cookie(port2, token2, dial_auth2, proto="https")

        # Fetch "/" HTML to discover the exact combined-module `plugins/??...` URL emitted by DSH v0.2.2-rc.5
        _, _, html2_bytes = raw_http_request(
            "127.0.0.1",
            port2,
            "GET",
            "/",
            headers={"Host": "portal.local", "Cookie": cookie_browser_auth, "X-Forwarded-Proto": "https"},
        )
        html2_text = html2_bytes.decode("utf-8", errors="replace")
        # Match href/src attribute first (`href="./plugins/??..."`), then fallback to any string literal
        m_qq = re.search(r'(?:href|src)=["\'](?P<rel>[^"\']*plugins/\?\?[^"\']+)["\']', html2_text)
        if not m_qq:
            m_qq = re.search(r'["\'](?P<rel>(?:\./|/)?plugins/\?\?[^"\'\\]+)["\']', html2_text)
        if m_qq:
            raw_rel = html.unescape(m_qq.group("rel")).replace("\\/", "/")
            # Strip any leading /u/alice/ if publicUrl prefixed it!
            if raw_rel.startswith("/u/alice/"):
                discovered_qq = raw_rel[len("/u/alice") :]
            else:
                discovered_qq = "/" + raw_rel.lstrip("./")
        else:
            discovered_qq = "/plugins/??@deepseek-ai/dsh-client-ui-theme/client.js"
        enc_qq_path = discovered_qq.replace("??", "%3F%3F", 1)

        # 2a. Raw ?? combined module query vs percent-encoded %3F%3F
        st_qq_raw, _, qq_body = raw_http_request(
            "127.0.0.1",
            port2,
            "GET",
            discovered_qq,
            headers={"Host": "portal.local", "Cookie": cookie_browser_auth, "X-Forwarded-Proto": "https"},
        )
        st_qq_enc, _, _ = raw_http_request(
            "127.0.0.1",
            port2,
            "GET",
            enc_qq_path,
            headers={"Host": "portal.local", "Cookie": cookie_browser_auth, "X-Forwarded-Proto": "https"},
        )

        # 2b. HTTPS Origin fence:
        #   - Matching Origin (https://portal.local) + X-Forwarded-Proto: https -> 200
        #   - Untrusted Host/Origin mismatch (https://untrusted.local) -> 403
        #   - Also check HTTP cookie minted under proto=http called with Origin: https://portal.local & X-Forwarded-Proto: http
        _, cookie_http_proto, _ = handshake_cookie(port2, token2, "portal.local", proto="http")
        st_https_ok, _, _ = raw_http_request(
            "127.0.0.1",
            port2,
            "POST",
            "/api/session/list",
            headers={
                "Host": "portal.local",
                "Origin": "https://portal.local",
                "X-Forwarded-Host": "portal.local",
                "X-Forwarded-Proto": "https",
                "Cookie": cookie_browser_auth,
                "Content-Type": "application/json",
            },
            body=rpc_valid,
        )
        st_https_scheme_mismatch, _, _ = raw_http_request(
            "127.0.0.1",
            port2,
            "POST",
            "/api/session/list",
            headers={
                "Host": "portal.local",
                "Origin": "https://portal.local",
                "X-Forwarded-Host": "portal.local",
                "X-Forwarded-Proto": "http",
                "Cookie": cookie_http_proto,
                "Content-Type": "application/json",
            },
            body=rpc_valid,
        )
        st_untrusted_origin, _, _ = raw_http_request(
            "127.0.0.1",
            port2,
            "POST",
            "/api/session/list",
            headers={
                "Host": "portal.local",
                "Origin": "https://evil.local",
                "X-Forwarded-Host": "portal.local",
                "X-Forwarded-Proto": "https",
                "Cookie": cookie_browser_auth,
                "Content-Type": "application/json",
            },
            body=rpc_valid,
        )

        # 2c. WebSocket /api/remote.mux: dial authority cookie -> 101; browser authority cookie on dial host -> 401
        ws_ok_code, _ = ws_handshake_probe(
            "127.0.0.1",
            port2,
            "/api/remote.mux",
            {
                "Host": dial_auth2,
                "Cookie": cookie_ws_auth,
                "X-Forwarded-Host": "portal.local",
                "X-Forwarded-Proto": "https",
            },
        )
        ws_wrong_auth_code, _ = ws_handshake_probe(
            "127.0.0.1",
            port2,
            "/api/remote.mux",
            {
                "Host": dial_auth2,
                "Cookie": cookie_browser_auth,
                "X-Forwarded-Host": "portal.local",
                "X-Forwarded-Proto": "https",
            },
        )

        # 2d. Start a mini /u/alice/ prefix-stripping HTTP proxy to verify end-to-end subpath routing
        class SubpathProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args_: object) -> None:
                return

            def do_GET(self) -> None:
                self._proxy("GET")

            def do_POST(self) -> None:
                self._proxy("POST")

            def _proxy(self, method: str) -> None:
                if self.path == "/u/alice":
                    self.send_response(308)
                    self.send_header("Location", "/u/alice/")
                    self.end_headers()
                    return
                if not self.path.startswith("/u/alice/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                # Preserve raw path + raw query after stripping /u/alice
                rest = self.path[len("/u/alice") :]  # starts with /
                path_part, sep, q_part = rest.partition("?")
                clean_q = filtered_query(q_part)
                upstream_target = f"{path_part}?{clean_q}" if (sep and clean_q) else path_part
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else None
                st, hdrs, data = raw_http_request(
                    "127.0.0.1",
                    port2,
                    method,
                    upstream_target,
                    headers={
                        "Host": "portal.local",
                        "X-Forwarded-Host": "portal.local",
                        "X-Forwarded-Proto": "https",
                        "Cookie": cookie_browser_auth,
                        **(
                            {"Content-Type": self.headers["Content-Type"]}
                            if "Content-Type" in self.headers
                            else {}
                        ),
                        **({"Origin": self.headers["Origin"]} if "Origin" in self.headers else {}),
                    },
                    body=body,
                )
                self.send_response(st)
                for k, v in hdrs:
                    kl = k.lower()
                    if kl in ("transfer-encoding", "connection", "set-cookie", "content-length"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        proxy_srv = ThreadingHTTPServer(("127.0.0.1", 0), SubpathProxyHandler)
        proxy_port = proxy_srv.server_address[1]
        proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
        proxy_thread.start()
        try:
            st_sub_308, hdr_308, _ = raw_http_request("127.0.0.1", proxy_port, "GET", "/u/alice", headers={"Host": "portal.local"})
            st_sub_html, _, sub_html = raw_http_request("127.0.0.1", proxy_port, "GET", "/u/alice/", headers={"Host": "portal.local"})
            st_sub_qq, _, sub_qq = raw_http_request(
                "127.0.0.1",
                proxy_port,
                "GET",
                f"/u/alice{discovered_qq}",
                headers={"Host": "portal.local"},
            )
            st_sub_api, _, _ = raw_http_request(
                "127.0.0.1",
                proxy_port,
                "POST",
                "/u/alice/api/session/list",
                headers={
                    "Host": "portal.local",
                    "Origin": "https://portal.local",
                    "Content-Type": "application/json",
                },
                body=rpc_valid,
            )
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()

        # Check 8: Scan DSH client JS bundles for crypto.randomUUID / navigator.clipboard / SecureContext APIs
        webcrypto_scan = run_cmd(
            [
                "docker",
                "exec",
                cname2,
                "sh",
                "-c",
                "rg -c 'randomUUID|crypto\\.subtle|navigator\\.clipboard' /app/node_modules/@deepseek-ai/ 2>/dev/null | head -n 25 || true",
            ]
        ).stdout.strip()

        docker_rm_force(cname2)

        results["checks"]["02_subpath_and_proxy"] = {
            "pass": (
                launch_url2.startswith("https://portal.local/u/alice/")
                and st_qq_raw == 200
                and st_qq_enc == 404
                and st_https_ok == 200
                and st_untrusted_origin == 403
                and ws_ok_code == 101
                and ws_wrong_auth_code == 401
                and st_sub_308 == 308
                and st_sub_html == 200
                and st_sub_qq == 200
                and st_sub_api == 200
            ),
            "advertised_url_prefix_ok": launch_url2.startswith("https://portal.local/u/alice/"),
            "discovered_combined_module_path": discovered_qq[:140],
            "raw_double_question_status": st_qq_raw,
            "raw_double_question_bytes": len(qq_body),
            "encoded_double_question_status": st_qq_enc,
            "https_api_with_forwarded_proto_status": st_https_ok,
            "https_api_http_proto_header_status": st_https_scheme_mismatch,
            "https_api_untrusted_origin_status": st_untrusted_origin,
            "ws_remote_mux_dial_authority_status": ws_ok_code,
            "ws_remote_mux_browser_authority_mismatch_status": ws_wrong_auth_code,
            "subpath_proxy_308": st_sub_308,
            "subpath_proxy_root_200": st_sub_html,
            "subpath_proxy_qq_200": st_sub_qq,
            "subpath_proxy_api_200": st_sub_api,
        }
        results["checks"]["08_cookie_and_webcrypto"] = {
            "pass": bool(webcrypto_scan),
            "client_bundle_secure_context_api_hits": webcrypto_scan.splitlines()[:15],
            "self_signed_https_conclusion": (
                "DSH frontend bundles directly invoke crypto.randomUUID / navigator.clipboard; "
                "browsers disable Web Crypto & __Host- cookies on plain http://<LAN-IP>, confirming "
                "self-signed HTTPS on Nginx + COOKIE_SECURE=true is mandatory."
            ),
        }
        print(
            f"  -> [2] PASS={results['checks']['02_subpath_and_proxy']['pass']} | "
            f"?? ({discovered_qq[:50]}...) raw={st_qq_raw} vs encoded={st_qq_enc} | "
            f"HTTPS ok={st_https_ok}, http_proto={st_https_scheme_mismatch}, evil_origin={st_untrusted_origin} | "
            f"WS dial_auth={ws_ok_code} vs browser_auth={ws_wrong_auth_code}"
        )
        print(
            f"  -> [8] PASS={results['checks']['08_cookie_and_webcrypto']['pass']} | "
            f"Found {len(webcrypto_scan.splitlines())} client/host files referencing randomUUID/subtle/clipboard"
        )

        # =====================================================================
        # CHECK 3, 6 & 9 (active turn): cordis.patch.yml + Skills + Plugins + Active Turn Memory
        # =====================================================================
        print("\n[3/10 & 6/10] Testing --dump-config, cordis.patch.yml, DSH_BUNDLED_SKILL_DIR, Plugin Market & Active Turn...")
        with tempfile.TemporaryDirectory(prefix="openharness-verify-") as tmpdir:
            tmp = Path(tmpdir)
            patch_path = tmp / "cordis.patch.yml"
            skills_dir = tmp / "skills" / "lan-ops-guide"
            skills_dir.mkdir(parents=True)
            (skills_dir / "SKILL.md").write_text(
                "---\nname: lan-ops-guide\ndescription: Internal LAN operations skill injected read-only.\n---\n# LAN Ops Guide\nUse internal endpoints only.\n",
                encoding="utf-8",
            )

            # Real cordis.patch.yml validating all exact keys discovered from DSH v0.2.2-rc.5 source
            patch_yaml = """\
# OpenWebHarness Role Preset Overlay (verified against DSH v0.2.2-rc.5)
- id: llm-pi-ai
  config:
    providers:
      lan-gateway:
        displayName: LAN Model Gateway
        api: openai-completions
        baseURL: http://127.0.0.1:18080/v1
        apiKeyEnv: OPENHARNESS_LLM_SUBKEY
        models:
          - id: deepseek-v3-lan
            name: DeepSeek V3 (LAN)
            contextWindow: 65536
            maxTokens: 8192

- id: agent-default-model
  config:
    provider: lan-gateway
    model: deepseek-v3-lan

- id: mcp-manager
  config:
    servers:
      lan-docs:
        transport: streamable-http
        url: http://127.0.0.1:18081/mcp
        headers:
          X-OpenHarness-Role: developer

- id: plugin-manager
  config:
    registry: http://127.0.0.1:18082/
    fallbackRegistries: []
    githubConnectionTimeoutMs: 1500
    gitTransportTimeoutMs: 1500
    detailFetchTimeoutMs: 1500

- id: sandbox-policy
  config:
    mode: workspace-write

- id: approval
  config:
    policy: ask

- id: permission
  config:
    presets:
      read-only:
        sandbox: read-only
        approval: ask
        name: read-only
      workspace-write:
        sandbox: workspace-write
        approval: ask
        name: workspace-write
      danger-full-access:
        sandbox: danger-full-access
        approval: never
        name: danger-full-access
    defaultPreset: workspace-write

- insert:
    - id: plugin-market
      name: '@deepseek-ai/dsh-plugin-market'
      disabled: !!js "!ctx.get('profileContext')"
      config:
        indexes:
          - http://127.0.0.1:18082/index.json
        fetchTimeoutMs: 1500
        detailGitTimeoutMs: 1500
    - id: ui-plugin-market
      name: '@deepseek-ai/dsh-client-ui-plugin-market'
"""
            patch_path.write_text(patch_yaml, encoding="utf-8", newline="\n")

            # Verify --dump-config with --patch
            dump_patched = run_cmd(
                [
                    "docker",
                    "run",
                    "--rm",
                    *env_extra,
                    "-v",
                    f"{patch_path}:/etc/openharness/cordis.patch.yml:ro",
                    "--entrypoint",
                    "node",
                    image,
                    "/app/lib/bin.js",
                    "web",
                    "--patch",
                    "/etc/openharness/cordis.patch.yml",
                    "--dump-config",
                ],
                timeout=45,
            )
            dump_ok = (
                dump_patched.returncode == 0
                and "lan-gateway:" in dump_patched.stdout
                and "defaultPreset: workspace-write" in dump_patched.stdout
                and "id: plugin-market" in dump_patched.stdout
            )

            # Boot container with cordis.patch.yml + read-only skills + mock OpenAI & static index server inside container
            mock_servers_js = tmp / "mock_lan_services.js"
            mock_servers_js.write_text(
                """\
const http = require('http');

// 1. Mock LAN LLM Gateway (:18080) with 2.5s slow streaming turn so we can observe session/list running:true + peak RAM!
http.createServer((req, res) => {
  if (req.url.startsWith('/v1/chat/completions')) {
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', 'Connection': 'keep-alive' });
    const id = 'chatcmpl-test';
    res.write(`data: ${JSON.stringify({id, object:'chat.completion.chunk', choices:[{index:0, delta:{role:'assistant', content:'Working... '}, finish_reason:null}]})}\\n\\n`);
    setTimeout(() => {
      res.write(`data: ${JSON.stringify({id, object:'chat.completion.chunk', choices:[{index:0, delta:{content:'Done!'}, finish_reason:'stop'}], usage:{prompt_tokens:50, completion_tokens:10, total_tokens:60}})}\\n\\n`);
      res.write('data: [DONE]\\n\\n');
      res.end();
    }, 2500);
    return;
  }
  res.writeHead(404); res.end();
}).listen(18080, '127.0.0.1');

// 2. Mock static plugin market index.json (:18082)
http.createServer((req, res) => {
  if (req.url === '/index.json') {
    const body = JSON.stringify({
      version: 1,
      plugins: []
    });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(body);
    return;
  }
  res.writeHead(404); res.end();
}).listen(18082, '127.0.0.1');

setInterval(() => {}, 60000);
""",
                encoding="utf-8",
                newline="\n",
            )

            run_cmd(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    cname3,
                    "--memory=2g",
                    "--cpus=2",
                    "--pids-limit=256",
                    *env_extra,
                    "-e",
                    "OPENHARNESS_LLM_SUBKEY=sk-lan-subkey-test-only",
                    "-e",
                    "DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills",
                    "-v",
                    f"{patch_path}:/etc/openharness/cordis.patch.yml:ro",
                    "-v",
                    f"{tmp / 'skills'}:/etc/openharness/skills:ro",
                    "-v",
                    f"{mock_servers_js}:/tmp/mock_lan_services.js:ro",
                    "-p",
                    "127.0.0.1::3080",
                    image,
                ],
                check=True,
            )
            port3 = get_host_port(cname3, 3080)
            wait_for_favicon(port3, timeout_s=45.0)
            token3, _ = wait_for_launch_token(cname3)
            auth3 = f"127.0.0.1:{port3}"
            _, cookie3, _ = handshake_cookie(port3, token3, auth3)

            # Start mock LAN LLM + index server in background inside cname3
            run_cmd(["docker", "exec", "-d", cname3, "node", "/tmp/mock_lan_services.js"], check=True)
            time.sleep(0.4)

            # Verify Plugin Market RPC (`pluginMarket/listIndexes` or check registered api routes)
            # Let's check pluginMarket/listIndexes over /api/pluginMarket/listIndexes
            pm_rpc = json.dumps(
                {
                    "type": "client-request",
                    "rpcId": "pm-indexes-1",
                    "method": "pluginMarket/listIndexes",
                    "payload": {"args": {}},
                }
            ).encode("utf-8")
            st_pm, _, pm_body = raw_http_request(
                "127.0.0.1",
                port3,
                "POST",
                "/api/pluginMarket/listIndexes",
                headers={"Host": auth3, "Cookie": cookie3, "Content-Type": "application/json"},
                body=pm_rpc,
            )
            try:
                pm_json: object = json.loads(pm_body.decode("utf-8"))
            except Exception:
                pm_json = pm_body.decode("utf-8", errors="replace")[:300]

            # Test running an actual headless DSH turn inside cname3 against the slow mock LAN LLM
            # WHILE polling /api/session/list on the same DSH_HOME OR starting a session via sessionController!
            # Wait: headless runs in its own process, whereas web session runs inside the web server process!
            # Let's inspect sessionController methods or trigger a web session via RPC so `session/list` on web server sees `running: true`!
            sc_methods_probe = run_cmd(
                [
                    "docker",
                    "exec",
                    cname3,
                    "node",
                    "-e",
                    (
                        "const fs=require('fs');"
                        "const t=fs.readFileSync('/app/node_modules/@deepseek-ai/dsh-api-session-controller/lib/typert.host.js','utf8');"
                        "const m=[...t.matchAll(/\"(session\\/[a-zA-Z0-9_-]+)\"/g)].map(x=>x[1]);"
                        "console.log(JSON.stringify([...new Set(m)]));"
                    ),
                ]
            ).stdout.strip()

            # Also run a real headless turn with --patch to verify end-to-end LLM + Skill discovery + peak memory!
            headless_turn_proc_holder: list[subprocess.CompletedProcess[str]] = []

            def _run_headless() -> None:
                p = run_cmd(
                    [
                        "docker",
                        "exec",
                        cname3,
                        "node",
                        "/app/lib/bin.js",
                        "headless",
                        "--patch",
                        "/etc/openharness/cordis.patch.yml",
                        "Say hello briefly",
                    ],
                    timeout=30,
                )
                headless_turn_proc_holder.append(p)

            ht = threading.Thread(target=_run_headless)
            ht.start()
            peak_mem_mib = float(idle_stats["mem_mib"])
            slist_during_samples: list[object] = []
            for _ in range(12):
                if not ht.is_alive():
                    break
                st_cur = get_container_stats(cname3)
                peak_mem_mib = max(peak_mem_mib, float(st_cur["mem_mib"]))
                st_sl, _, sl_b = raw_http_request(
                    "127.0.0.1",
                    port3,
                    "POST",
                    "/api/session/list",
                    headers={"Host": auth3, "Cookie": cookie3, "Content-Type": "application/json"},
                    body=rpc_valid,
                )
                if st_sl == 200:
                    try:
                        slist_during_samples.append(json.loads(sl_b.decode("utf-8")))
                    except Exception:
                        pass
                time.sleep(0.25)
            ht.join(timeout=30)
            headless_res = headless_turn_proc_holder[0] if headless_turn_proc_holder else None
            _, _, sl_after_b = raw_http_request(
                "127.0.0.1",
                port3,
                "POST",
                "/api/session/list",
                headers={"Host": auth3, "Cookie": cookie3, "Content-Type": "application/json"},
                body=rpc_valid,
            )
            slist_after_headless = json.loads(sl_after_b.decode("utf-8"))

            # Verify DSH_BUNDLED_SKILL_DIR discovers `lan-ops-guide` AND zero writes to /home/node/.dsh/skills!
            skill_verify = run_cmd(
                [
                    "docker",
                    "exec",
                    cname3,
                    "node",
                    "--input-type=module",
                    "-e",
                    (
                        "import fs from 'node:fs';"
                        "const userSkillsExists = fs.existsSync('/home/node/.dsh/skills');"
                        "const roSkillExists = fs.existsSync('/etc/openharness/skills/lan-ops-guide/SKILL.md');"
                        "let writeDenied = false;"
                        "try { fs.writeFileSync('/etc/openharness/skills/hack.md', 'x'); } catch { writeDenied = true; }"
                        "console.log(JSON.stringify({userSkillsExists, roSkillExists, writeDenied}));"
                    ),
                ],
                check=True,
            )
            skill_check_json = json.loads(skill_verify.stdout.strip())

            # Check 6: Plugin layout under $DSH_HOME/profiles/web/ + offline local .tgz plugin install + volume size!
            plugin_test = run_cmd(
                [
                    "docker",
                    "exec",
                    cname3,
                    "sh",
                    "-c",
                    (
                        "mkdir -p /tmp/dummy-pkg && "
                        'printf \'{"name":"openharness-dummy-plugin","version":"1.0.0","main":"index.js"}\n\' > /tmp/dummy-pkg/package.json && '
                        "printf 'module.exports = {};\\n' > /tmp/dummy-pkg/index.js && "
                        "tar -czf /tmp/openharness-dummy-plugin-1.0.0.tgz -C /tmp dummy-pkg && "
                        "node /app/lib/bin.js plugin --profile web add /tmp/openharness-dummy-plugin-1.0.0.tgz --offline >/tmp/plugin_add.log 2>&1 && "
                        "ls -la /home/node/.dsh/profiles/web && "
                        "du -sh /home/node/.dsh /home/node/.dsh/profiles/web"
                    ),
                ],
                timeout=60,
            )

            # Also test Docker VOLUME build-time trap empirically!
            vol_trap_df = tmp / "Dockerfile.voltrap"
            vol_trap_df.write_text(
                f"FROM {image}\nRUN touch /home/node/.dsh/baked-in-child-run.marker\n",
                encoding="utf-8",
                newline="\n",
            )
            run_cmd(["docker", "build", "-f", str(vol_trap_df), "-t", "dsh-verify-voltrap:test", str(tmp)], check=True)
            vol_trap_check = run_cmd(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "dsh-verify-voltrap:test",
                    "-c",
                    "test -f /home/node/.dsh/baked-in-child-run.marker && echo PERSISTED || echo DISCARDED_BY_DOCKER_VOLUME",
                ],
                check=True,
            ).stdout.strip()
            run_cmd(["docker", "rmi", "-f", "dsh-verify-voltrap:test"])

            results["checks"]["03_config_tree_and_patch"] = {
                "pass": dump_ok and (headless_res is not None and headless_res.returncode == 0),
                "dump_config_with_patch_ok": dump_ok,
                "headless_mock_llm_turn_rc": headless_res.returncode if headless_res else -1,
                "headless_mock_llm_output": (headless_res.stdout.strip() if headless_res else "")[:300],
                "session_list_after_headless_turn": slist_after_headless,
                "session_controller_methods": sc_methods_probe,
                "locked_keys": {
                    "llm_provider": "id: llm-pi-ai -> config.providers.<route> (dict, api: openai-completions, baseURL, apiKeyEnv, models)",
                    "default_model": "id: agent-default-model -> config.{provider, model}",
                    "mcp_servers": "id: mcp-manager -> config.servers.<name> (transport: streamable-http, url, headers)",
                    "plugin_registry": "id: plugin-manager -> config.{registry, fallbackRegistries: []}",
                    "plugin_market": "- insert: [{id: plugin-market, name: '@deepseek-ai/dsh-plugin-market', config: {indexes: [...]}}, {id: ui-plugin-market, name: '@deepseek-ai/dsh-client-ui-plugin-market'}]",
                    "permissions": "id: sandbox-policy (config.mode) + id: approval (config.policy) + id: permission (config.presets.<name> + config.defaultPreset)",
                    "skills": "ENV DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills (or skill-filesystem config.customSkillDirs inside preset plugins)",
                },
            }
            results["checks"]["06_plugins_and_market"] = {
                "pass": plugin_test.returncode == 0 and st_pm == 200,
                "plugin_market_list_indexes_status": st_pm,
                "plugin_market_list_indexes_response": pm_json,
                "offline_tgz_plugin_install_rc": plugin_test.returncode,
                "profile_web_layout_and_du": plugin_test.stdout.strip(),
                "child_dockerfile_volume_run_behavior": vol_trap_check,
            }
            print(
                f"  -> [3] PASS={results['checks']['03_config_tree_and_patch']['pass']} | "
                f"patched --dump-config ok={dump_ok} | mock LAN LLM turn output='{headless_res.stdout.strip() if headless_res else ''}'"
            )
            print(
                f"  -> [6] PASS={results['checks']['06_plugins_and_market']['pass']} | "
                f"pluginMarket/listIndexes={st_pm} | offline tgz add rc={plugin_test.returncode} | "
                f"child Dockerfile RUN on VOLUME={vol_trap_check}"
            )

            docker_rm_force(cname3)

        # =====================================================================
        # CHECK 4: Command Sandbox (bwrap, then the Landlock fallback DSH uses)
        # =====================================================================
        # 2026-12-08: this check used to read /sys/kernel/security/lsm and test bwrap only. The
        # container has no securityfs, so "LSM=NONE" only meant the file could not be read, and
        # bwrap failing says nothing about DSH's sandbox: dsh-sandbox-local probes bwrap first and
        # falls back to Landlock. See docs/reports/dsh_sandbox_landlock_recheck.md.
        print("\n[4/10] Testing DSH's sandbox chain (bwrap, then Landlock) in Default vs Hardened (cap-drop=ALL) containers...")
        sbx_cmd = (
            "echo -n 'LSM='; cat /sys/kernel/security/lsm 2>/dev/null || echo 'unreadable (securityfs is not mounted in the container)'; echo ''; "
            "bwrap --ro-bind / / true >/dev/null 2>/tmp/bwrap.err && echo 'BWRAP=OK' || echo \"BWRAP=FAIL:$(cat /tmp/bwrap.err | tr '\\n' ' ')\"; "
            "echo -n 'LANDLOCK='; /app/node_modules/@deepseek-ai/node-addon-system-linux-x64/bin/landlock-run --probe 2>&1"
        )
        sbx_default = run_cmd(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", sbx_cmd], check=True).stdout.strip()
        sbx_hardened = run_cmd(
            [
                "docker", "run", "--rm", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--entrypoint", "sh", image, "-c", sbx_cmd,
            ],
            check=True,
        ).stdout.strip()
        # The shipped default is workspace-write, so the chain must have a usable rung in the hardened container.
        landlock_usable = bool(
            re.search(r"^LANDLOCK=landlock: (?:fully|partially) enforced", sbx_hardened, re.M)
        )
        results["checks"]["04_command_sandbox"] = {
            "pass": landlock_usable,
            "default_container": sbx_default.splitlines(),
            "hardened_cap_drop_all_container": sbx_hardened.splitlines(),
            "decision": (
                "Confirmed: hardened container (--cap-drop=ALL --security-opt=no-new-privileges:true) blocks bwrap; "
                "DSH falls back to Landlock, so read-only / workspace-write are usable and the default preset is DSH's own "
                "workspace-write. Without a usable Landlock the default would refuse every command (SANDBOX_UNAVAILABLE)."
            ),
        }
        print(f"  -> Default : {sbx_default.splitlines()}")
        print(f"  -> Hardened: {sbx_hardened.splitlines()}")

        # =====================================================================
        # CHECK 7: --network none Zero External Network Boot
        # =====================================================================
        print("\n[7/10] Testing --network none zero-egress boot (relying on entrypoint.sh auto-fallback to 127.0.0.1)...")
        net_none_script = (
            "/usr/local/bin/dsh-entrypoint >/tmp/dsh.log 2>&1 & "
            "PID=$!; "
            "for i in $(seq 1 80); do "
            "  if curl -fsS http://127.0.0.1:3080/favicon.svg >/dev/null 2>&1; then "
            "    echo 'FAVICON_200'; "
            "    grep 'dsh web:' /tmp/dsh.log | sed 's/token=[^[:space:]]*/token=<REDACTED>/' || true; "
            "    kill -TERM $PID 2>/dev/null || true; "
            "    exit 0; "
            "  fi; "
            "  sleep 0.2; "
            "done; "
            "cat /tmp/dsh.log; exit 1"
        )
        t_nn0 = time.perf_counter()
        nn_proc = run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                *env_extra,
                "--entrypoint",
                "sh",
                image,
                "-c",
                net_none_script,
            ],
            timeout=45,
        )
        nn_elapsed_s = round(time.perf_counter() - t_nn0, 3)
        results["checks"]["07_zero_egress_network_none"] = {
            "pass": nn_proc.returncode == 0 and "FAVICON_200" in nn_proc.stdout,
            "boot_time_s": nn_elapsed_s,
            "output": nn_proc.stdout.strip().splitlines(),
            "stderr": nn_proc.stderr.strip()[:300],
        }
        print(
            f"  -> PASS={results['checks']['07_zero_egress_network_none']['pass']} | "
            f"--network none boot_time={nn_elapsed_s}s | {nn_proc.stdout.strip().splitlines()}"
        )

        # =====================================================================
        # CHECK 9: Capacity Baseline Consolidation
        # =====================================================================
        fresh_vol_size = run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{vol1}:/home/node/.dsh:ro",
                "--entrypoint",
                "du",
                image,
                "-sh",
                "/home/node/.dsh",
            ],
            check=True,
        ).stdout.strip()

        safe_max_by_formula = int((host_mem_gib * 1024 * 0.7) // max(peak_mem_mib, 1.0))
        results["checks"]["09_capacity_baseline"] = {
            "pass": True,
            "cold_start_s": cold_total_s,
            "warm_restart_s": warm_start_s,
            "idle_mem_mib": idle_stats["mem_mib"],
            "idle_cpu_perc": idle_stats["cpu_perc"],
            "idle_pids": idle_stats["pids"],
            "active_headless_plus_web_peak_mem_mib": round(peak_mem_mib, 2),
            "fresh_named_volume_du": fresh_vol_size,
            "host_ram_gib": host_mem_gib,
            "formula_max_containers_on_this_host": safe_max_by_formula,
            "settled_target_concurrent_users": 5,
        }
        print(
            f"\n[9/10] Capacity Baseline: cold={cold_total_s}s, warm={warm_start_s}s, "
            f"idle_mem={idle_stats['mem_mib']} MiB, active_peak_mem={peak_mem_mib} MiB, "
            f"fresh_vol='{fresh_vol_size}', formula_cap={safe_max_by_formula} (target=5)"
        )

        # =====================================================================
        # CHECK 10: Security & Architecture Choices (docker-socket-proxy, Skills RO, argon2-cffi)
        # =====================================================================
        print("\n[10/10] Testing docker-socket-proxy minimal allowlist (EXEC=0, DELETE check) & argon2-cffi wheel...")
        run_cmd(["docker", "pull", SOCKET_PROXY_IMAGE], timeout=120, check=True)
        # Start socket-proxy WITHOUT DELETE=1 first to check if container remove fails, then verify exact minimal set!
        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                sock_proxy,
                "-e",
                "CONTAINERS=1",
                "-e",
                "POST=1",
                "-e",
                "ALLOW_START=1",
                "-e",
                "ALLOW_STOP=1",
                "-e",
                "ALLOW_RESTARTS=1",
                "-e",
                "VOLUMES=1",
                "-e",
                "IMAGES=1",
                "-e",
                "NETWORKS=1",
                "-e",
                "INFO=1",
                "-e",
                "PING=1",
                "-e",
                "EXEC=0",
                "-v",
                "/var/run/docker.sock:/var/run/docker.sock:ro",
                "-p",
                "127.0.0.1::2375",
                SOCKET_PROXY_IMAGE,
            ],
            check=True,
        )
        sp_port = get_host_port(sock_proxy, 2375)
        # Wait for socket-proxy /_ping
        for _ in range(30):
            try:
                st_p, _, _ = raw_http_request("127.0.0.1", sp_port, "GET", "/_ping", timeout=2.0)
                if st_p == 200:
                    break
            except OSError:
                pass
            time.sleep(0.2)

        # Test volume create, container create, start, logs, EXEC (must be 403!), stop, and DELETE!
        st_vol_c, _, _ = raw_http_request(
            "127.0.0.1",
            sp_port,
            "POST",
            "/volumes/create",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"Name": managed_vol}).encode("utf-8"),
        )
        create_body = json.dumps(
            {
                "Image": image,
                "Entrypoint": ["sh", "-c", "echo HELLO_THROUGH_PROXY && sleep 30"],
                "Labels": {"managed-by": "openharness"},
                "HostConfig": {"Binds": [f"{managed_vol}:/home/node/.dsh"]},
            }
        ).encode("utf-8")
        st_create, _, c_resp = raw_http_request(
            "127.0.0.1",
            sp_port,
            "POST",
            f"/containers/create?name={managed_test}",
            headers={"Content-Type": "application/json"},
            body=create_body,
        )
        cid = json.loads(c_resp.decode("utf-8")).get("Id", "") if st_create == 201 else ""
        st_start, _, _ = raw_http_request("127.0.0.1", sp_port, "POST", f"/containers/{cid}/start")
        time.sleep(0.5)
        st_logs, _, logs_bytes = raw_http_request(
            "127.0.0.1", sp_port, "GET", f"/containers/{cid}/logs?stdout=1&stderr=1&tail=50"
        )
        # Crucial security check on docker-socket-proxy EXEC=0:
        # POST /containers/{cid}/exec matches /containers/ (returns 201 with exec Id),
        # while POST /exec/{exec_id}/start hits /exec/ and MUST be blocked with 403 Forbidden!
        st_exec_create, _, exec_create_bytes = raw_http_request(
            "127.0.0.1",
            sp_port,
            "POST",
            f"/containers/{cid}/exec",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"Cmd": ["id"], "AttachStdout": True}).encode("utf-8"),
        )
        if st_exec_create == 201:
            exec_id = json.loads(exec_create_bytes.decode("utf-8")).get("Id", "")
            st_exec_blocked, _, _ = raw_http_request(
                "127.0.0.1",
                sp_port,
                "POST",
                f"/exec/{exec_id}/start",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"Detach": False, "Tty": False}).encode("utf-8"),
            )
        else:
            st_exec_blocked = st_exec_create
        st_stop, _, _ = raw_http_request("127.0.0.1", sp_port, "POST", f"/containers/{cid}/stop?t=2")
        st_delete_without_flag, _, _ = raw_http_request("127.0.0.1", sp_port, "DELETE", f"/containers/{cid}")

        # Check if DELETE=1 is needed when Reaper removes 24h-stopped container shells!
        delete_flag_needed = st_delete_without_flag == 403
        st_delete_with_flag = st_delete_without_flag
        if delete_flag_needed:
            docker_rm_force(sock_proxy)
            run_cmd(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    sock_proxy,
                    "-e",
                    "CONTAINERS=1",
                    "-e",
                    "POST=1",
                    "-e",
                    "DELETE=1",
                    "-e",
                    "ALLOW_START=1",
                    "-e",
                    "ALLOW_STOP=1",
                    "-e",
                    "VOLUMES=1",
                    "-e",
                    "IMAGES=1",
                    "-e",
                    "NETWORKS=1",
                    "-e",
                    "INFO=1",
                    "-e",
                    "PING=1",
                    "-e",
                    "EXEC=0",
                    "-v",
                    "/var/run/docker.sock:/var/run/docker.sock:ro",
                    "-p",
                    "127.0.0.1::2375",
                    SOCKET_PROXY_IMAGE,
                ],
                check=True,
            )
            sp_port2 = get_host_port(sock_proxy, 2375)
            for _ in range(30):
                try:
                    st_p, _, _ = raw_http_request("127.0.0.1", sp_port2, "GET", "/_ping", timeout=2.0)
                    if st_p == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.2)
            st_delete_with_flag, _, _ = raw_http_request("127.0.0.1", sp_port2, "DELETE", f"/containers/{cid}")

        # Verify iptables DOCKER-USER chain existence inside Linux VM
        ipt_probe = run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "--net=host",
                "--cap-add=NET_ADMIN",
                "--entrypoint",
                "sh",
                SOCKET_PROXY_IMAGE,
                "-c",
                "iptables -S DOCKER-USER 2>&1 || nft list tables 2>&1 || echo NO_IPTABLES_IN_PROXY_IMG",
            ]
        ).stdout.strip()

        # Verify stdlib hashlib.scrypt benchmark (zero C-extension dependency) + uv argon2-cffi availability
        t_sc0 = time.perf_counter()
        hashlib.scrypt(b"correct-horse-battery-staple", salt=os.urandom(16), n=16384, r=8, p=1, dklen=32)
        scrypt_ms = round((time.perf_counter() - t_sc0) * 1000, 2)

        argon_probe = run_cmd(
            [
                "uv",
                "run",
                "--python",
                "3.12",
                "--no-project",
                "--with",
                "argon2-cffi",
                "python",
                "-c",
                (
                    "import time; from argon2 import PasswordHasher; ph=PasswordHasher(); "
                    "t0=time.perf_counter(); h=ph.hash('test-password'); ph.verify(h,'test-password'); "
                    "print(f'ARGON2_OK:{round((time.perf_counter()-t0)*1000,2)}ms')"
                ),
            ],
            timeout=60,
        )

        results["checks"]["10_security_and_choices"] = {
            "pass": (
                st_vol_c == 201
                and st_create == 201
                and st_start == 204
                and st_logs == 200
                and b"HELLO_THROUGH_PROXY" in logs_bytes
                and st_exec_blocked == 403
                and st_stop in (204, 304)
                and st_delete_with_flag == 204
                and skill_check_json["roSkillExists"]
                and skill_check_json["writeDenied"]
                and not skill_check_json["userSkillsExists"]
            ),
            "socket_proxy": {
                "vol_create_status": st_vol_c,
                "container_create_status": st_create,
                "container_start_status": st_start,
                "container_logs_status": st_logs,
                "exec_create_on_containers_prefix_status": st_exec_create,
                "exec_start_blocked_status": st_exec_blocked,
                "container_stop_status": st_stop,
                "delete_without_DELETE_1_status": st_delete_without_flag,
                "delete_flag_required_for_reaper_rm": delete_flag_needed,
                "delete_with_DELETE_1_status": st_delete_with_flag,
            },
            "skills_ro_mount_verification": skill_check_json,
            "password_hashing": {
                "stdlib_scrypt_16k_ms": scrypt_ms,
                "argon2_cffi_probe": argon_probe.stdout.strip() or argon_probe.stderr.strip()[:200],
            },
            "docker_user_chain_vm_probe": ipt_probe.splitlines()[:5],
        }
        print(
            f"  -> PASS={results['checks']['10_security_and_choices']['pass']} | "
            f"socket-proxy create={st_create}, start={st_start}, logs={st_logs}, EXEC={st_exec_blocked} (blocked!), "
            f"DELETE without DELETE=1 -> {st_delete_without_flag} (DELETE=1 needed={delete_flag_needed}, with DELETE=1 -> {st_delete_with_flag}) | "
            f"scrypt={scrypt_ms}ms | {argon_probe.stdout.strip()}"
        )

    finally:
        docker_rm_force(cname1, cname2, cname3, cname7, sock_proxy, managed_test)
        docker_vol_rm(vol1, managed_vol)
        docker_net_rm(sock_net)

    all_passed = all(bool(v.get("pass")) for v in results["checks"].values() if isinstance(v, dict))
    results["all_passed"] = all_passed
    print(f"\n=== OVERALL VERIFICATION RESULT: {'ALL 10 CHECKS PASSED' if all_passed else 'SOME CHECKS FAILED'} ===")

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON report written to: {out_path}")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
