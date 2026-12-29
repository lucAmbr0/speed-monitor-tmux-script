#!/usr/bin/env python
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
TOKEN_FILE = ROOT / ".speed-monitor-token"
STATE_FILE = ROOT / ".speed-monitor-state.json"
SSL_CONTEXT = ssl._create_unverified_context()
REQUEST_TIMEOUT = 6
DASHBOARD_TIMEOUT = 3
PING_TARGET = "1.1.1.1"
PING_COUNT = 10
PING_TIMEOUT = 12
PING_LOSS_THRESHOLD = 5.0
PING_LATENCY_THRESHOLD_MS = 80.0
CONFIRMATION_PROBES = 3
MAX_SAMPLE_GAP_SECONDS = 180
WINDOWS = (("Uptime 24h", 24 * 60 * 60), ("Uptime 7d", 7 * 24 * 60 * 60))


def request(host, port, path, method="GET", body=None, session_token=None):
    headers = {"Content-Type": "application/json"}
    if session_token:
        headers["X-Fbx-App-Auth"] = session_token
    data = json.dumps(body).encode() if body is not None else None
    req = Request(
        f"https://{host}:{port}{path}", data=data, headers=headers, method=method
    )
    try:
        with urlopen(
            req, timeout=REQUEST_TIMEOUT, context=SSL_CONTEXT
        ) as response:
            payload = json.loads(response.read())
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
        raise RuntimeError(f"Iliadbox request failed: {error}") from error
    if not isinstance(payload, dict):
        raise RuntimeError("Iliadbox API returned a non-object JSON response")
    if payload.get("success") is not True:
        raise RuntimeError(
            f"Iliadbox API error: {payload.get('error_code', 'unknown')}"
        )
    if "result" not in payload:
        raise RuntimeError("Iliadbox API response has no result")
    return payload["result"]


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def authorize(host, port):
    result = request(
        host,
        port,
        "/api/v8/login/authorize/",
        "POST",
        {
            "app_id": "speed-monitor-tmux-script",
            "app_version": "1.0",
            "app_name": "Speed Monitor",
            "device_name": "Speed Monitor",
        },
    )
    if not isinstance(result, dict) or not isinstance(
        result.get("app_token"), str
    ) or not result.get("app_token") or "track_id" not in result:
        raise RuntimeError("Iliadbox authorization response is incomplete")
    token = result["app_token"]
    track_id = quote(str(result["track_id"]), safe="")
    print("Approve the authorization request on the Iliadbox.", flush=True)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        status = request(
            host, port, f"/api/v8/login/authorize/{track_id}"
        ).get("status")
        if status == "granted":
            save_json(TOKEN_FILE, {"appToken": token})
            print(f"Authorization saved to {TOKEN_FILE}", flush=True)
            return
        if status in ("denied", "timeout"):
            raise RuntimeError(f"Iliadbox authorization {status}")
        time.sleep(2)
    raise RuntimeError("Iliadbox authorization timed out")


def load_token():
    try:
        token = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))["appToken"]
        if not isinstance(token, str) or not token:
            raise ValueError("appToken must be a non-empty string")
        os.chmod(TOKEN_FILE, 0o600)
        return token
    except FileNotFoundError as error:
        raise RuntimeError(
            "No app token; run `python speed-monitor.py --authorize`"
        ) from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"Invalid app token file {TOKEN_FILE}: {error}") from error


def open_session(host, port, app_token):
    login = request(host, port, "/api/v8/login/")
    if not isinstance(login, dict):
        raise RuntimeError("Iliadbox login response is not an object")
    challenge = login.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise RuntimeError("Iliadbox login response has no challenge")
    password = hmac.new(
        app_token.encode(), challenge.encode(), hashlib.sha1
    ).hexdigest()
    result = request(
        host,
        port,
        "/api/v8/login/session/",
        "POST",
        {
            "app_id": "speed-monitor-tmux-script",
            "app_version": "1.0",
            "password": password,
        },
    )
    if not isinstance(result, dict) or not isinstance(
        result.get("session_token"), str
    ) or not result.get("session_token"):
        raise RuntimeError("Iliadbox login response has no session token")
    return result["session_token"]


def ping():
    try:
        result = subprocess.run(
            ["ping", "-n", "-c", str(PING_COUNT), "-W", "1", PING_TARGET],
            capture_output=True,
            text=True,
            timeout=PING_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Could not run ping to {PING_TARGET}: {error}") from error

    output = f"{result.stdout}\n{result.stderr}"
    summary = re.search(
        r"(?P<sent>\d+)\s+packets transmitted,\s*"
        r"(?P<received>\d+)\s+(?:packets\s+)?received",
        output,
        re.IGNORECASE,
    )
    if not summary:
        raise RuntimeError(
            f"Could not parse ping output (exit status {result.returncode}): "
            f"{output.strip()[:400]}"
        )
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"ping to {PING_TARGET} failed with exit status "
            f"{result.returncode}: {output.strip()[:400]}"
        )

    sent = int(summary.group("sent"))
    received = int(summary.group("received"))
    if sent <= 0 or received > sent:
        raise RuntimeError(f"Invalid ping packet counts: {sent} sent, {received} received")
    average_match = re.search(
        r"(?:rtt|round-trip)\s+min/avg/max(?:/(?:mdev|stddev))?\s*=\s*"
        r"[\d.]+/([\d.]+)/",
        output,
        re.IGNORECASE,
    )
    average_ms = float(average_match.group(1)) if average_match else None
    if received and average_ms is None:
        times = [
            float(value)
            for value in re.findall(r"time[=<]([\d.]+)\s*ms", output, re.IGNORECASE)
        ]
        if times:
            average_ms = sum(times) / len(times)

    return {
        "loss_pct": (sent - received) * 100.0 / sent,
        "average_ms": average_ms,
        "received": received,
        "sent": sent,
    }


def probe(host, port, session):
    connection = request(
        host, port, "/api/v11/connection/", session_token=session
    )
    if not isinstance(connection, dict) or not isinstance(
        connection.get("state"), str
    ):
        raise RuntimeError(
            "Iliadbox connection response has no string `state` field"
        )

    ping_result = ping()
    reasons = []
    if connection["state"].casefold() != "up":
        reasons.append(f"router connection state is {connection['state']!r}")
    if ping_result["loss_pct"] > PING_LOSS_THRESHOLD:
        reasons.append(f"packet loss is {ping_result['loss_pct']:.1f}%")
    if ping_result["average_ms"] is None:
        reasons.append("no ping response")
    elif ping_result["average_ms"] > PING_LATENCY_THRESHOLD_MS:
        reasons.append(f"average ping is {ping_result['average_ms']:.1f} ms")

    return {
        "good": not reasons,
        "state": connection["state"],
        "ping": ping_result,
        "reasons": reasons,
    }


def load_state():
    if not STATE_FILE.exists():
        return {"samples": [], "alert_active": False}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Invalid state file {STATE_FILE}: {error}") from error
    if (
        not isinstance(state, dict)
        or not isinstance(state.get("samples"), list)
        or not isinstance(state.get("alert_active"), bool)
    ):
        raise RuntimeError(f"Invalid state file structure in {STATE_FILE}")
    previous_timestamp = None
    for sample in state["samples"]:
        if (
            not isinstance(sample, dict)
            or isinstance(sample.get("timestamp"), bool)
            or not isinstance(sample.get("timestamp"), (int, float))
            or not isinstance(sample.get("good"), bool)
        ):
            raise RuntimeError(f"Invalid sample in state file {STATE_FILE}")
        if (
            previous_timestamp is not None
            and sample["timestamp"] <= previous_timestamp
        ):
            raise RuntimeError(f"Unordered samples in state file {STATE_FILE}")
        previous_timestamp = sample["timestamp"]
    return state


def uptime(samples, window_seconds, now):
    if not samples:
        return None, 0.0
    start = now - window_seconds
    good_seconds = 0.0
    observed_seconds = 0.0
    for index, sample in enumerate(samples):
        sample_time = sample["timestamp"]
        next_time = (
            samples[index + 1]["timestamp"]
            if index + 1 < len(samples)
            else now
        )
        known_until = min(next_time, sample_time + MAX_SAMPLE_GAP_SECONDS)
        duration = max(0.0, min(now, known_until) - max(start, sample_time))
        observed_seconds += duration
        if sample["good"]:
            good_seconds += duration
    if observed_seconds == 0:
        return None, 0.0
    return good_seconds * 100.0 / observed_seconds, observed_seconds


def save_sample(state, good, timestamp):
    samples = state["samples"]
    if samples and timestamp <= samples[-1]["timestamp"]:
        raise RuntimeError("System clock did not advance; refusing to corrupt uptime history")
    samples.append({"timestamp": timestamp, "good": good})
    cutoff = timestamp - WINDOWS[-1][1]
    older = [sample for sample in samples if sample["timestamp"] < cutoff]
    samples[:] = (
        ([older[-1]] if older else [])
        + [sample for sample in samples if sample["timestamp"] >= cutoff]
    )


def uptime_color(percentage):
    if percentage is None:
        return "muted"
    if percentage >= 98:
        return "green"
    if percentage >= 90:
        return "orange"
    return "red"


def report_dashboard(values):
    dashboard_url = os.environ.get("MANAGER_DASHBOARD_URL", "").rstrip("/")
    parsed_url = urlsplit(dashboard_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise RuntimeError(
            "Set MANAGER_DASHBOARD_URL in the task's .env file to report uptime"
        )
    endpoint = f"{dashboard_url}/api/report/{quote(ROOT.name, safe='')}"
    for key, value, color in values:
        body = json.dumps({"key": key, "value": value, "color": color}).encode()
        req = Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=DASHBOARD_TIMEOUT) as response:
                if response.status >= 300:
                    raise RuntimeError(
                        f"Manager dashboard returned HTTP {response.status}"
                    )
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            raise RuntimeError(f"Manager uptime report failed: {error}") from error


def send_notification(host, topic, message):
    headers = {
        "Title": "Iliadbox connection degraded",
        "Tags": "warning,network",
        "Content-Type": "text/plain; charset=utf-8",
    }
    req = Request(
        f"https://{host}/{quote(topic, safe='')}",
        data=message.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            if response.status >= 300:
                raise RuntimeError(f"ntfy returned HTTP {response.status}")
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"ntfy request failed: {error}") from error


def format_probe(result, index):
    ping_result = result["ping"]
    average = (
        f"{ping_result['average_ms']:.1f} ms"
        if ping_result["average_ms"] is not None
        else "unavailable"
    )
    label = "GOOD" if result["good"] else "DEGRADED"
    message = (
        f"{label} probe {index}/{CONFIRMATION_PROBES}: "
        f"router={result['state']}, loss={ping_result['loss_pct']:.1f}%, "
        f"avg_ping={average}"
    )
    if result["reasons"]:
        message += f" ({'; '.join(result['reasons'])})"
    return message


def poll():
    host = os.environ.get("ROUTER_HOST", "192.168.1.254")
    try:
        port = int(os.environ.get("ROUTER_PORT", "443"))
    except ValueError as error:
        raise RuntimeError("ROUTER_PORT must be an integer") from error
    ntfy_host = os.environ.get("NTFY_HOST", "ntfy.sh")
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        raise RuntimeError("Set NTFY_TOPIC in the task's .env file before monitoring")

    state = load_state()
    session = open_session(host, port, load_token())
    previous_alert = state["alert_active"]
    results = []

    first = probe(host, port, session)
    results.append(first)
    print(format_probe(first, 1), flush=True)

    if not first["good"] or previous_alert:
        for index in range(2, CONFIRMATION_PROBES + 1):
            result = probe(host, port, session)
            results.append(result)
            print(format_probe(result, index), flush=True)

    degraded_count = sum(not result["good"] for result in results)
    degraded = degraded_count >= 2
    if degraded:
        reasons = sorted(
            {
                reason
                for result in results
                for reason in result["reasons"]
            }
        )
        print(
            f"Connection remains degraded in {degraded_count}/{len(results)} "
            f"consecutive probes: {'; '.join(reasons)}",
            flush=True,
        )
    elif not first["good"]:
        print(
            f"Initial probe was degraded, but only {degraded_count}/"
            f"{len(results)} probes confirmed it; no notification sent.",
            flush=True,
        )

    timestamp = time.time()
    save_sample(state, not degraded, timestamp)
    state["alert_active"] = previous_alert
    save_json(STATE_FILE, state)

    if degraded and not previous_alert:
        message = (
            "Connection quality is degraded after consecutive checks. "
            + "; ".join(reasons)
        )
        send_notification(ntfy_host, topic, message)
        state["alert_active"] = True
        save_json(STATE_FILE, state)
        print("Sent ntfy notification for confirmed degradation.", flush=True)
    elif not degraded and previous_alert:
        state["alert_active"] = False
        save_json(STATE_FILE, state)
        print("Connection recovered; future degradation alerts are re-armed.", flush=True)
    elif degraded:
        print("Degradation notification already active; not sending a duplicate.", flush=True)

    reports = []
    for key, window in WINDOWS:
        percentage, observed = uptime(state["samples"], window, timestamp)
        if percentage is None:
            value = "Collecting"
            print(f"{key}: collecting (no complete sample interval yet)", flush=True)
        else:
            value = f"{percentage:.1f}%"
            print(
                f"{key}: {value} (based on {observed / 60:.1f} observed minutes)",
                flush=True,
            )
        reports.append((key, value, uptime_color(percentage)))
    report_dashboard(reports)


def main():
    try:
        if sys.argv[1:] == ["--authorize"]:
            authorize(
                os.environ.get("ROUTER_HOST", "192.168.1.254"),
                int(os.environ.get("ROUTER_PORT", "443")),
            )
        elif sys.argv[1:]:
            raise RuntimeError("Usage: python speed-monitor.py [--authorize]")
        else:
            poll()
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"speed-monitor: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
