"""Poster benchmarks: the dashboard's page load in Chromium, API latency, and the development loop.

    .venv/Scripts/python .ecc/benchmarks/run.py baseline   # measure, save .ecc/benchmarks/baseline.json
    .venv/Scripts/python .ecc/benchmarks/run.py compare    # measure, save latest.json, compare with baseline.json
    add --only page,api,build to run part of it

The server runs the way the test suite runs it: settings from tests.conftest.BASE_ENV (never the real .env),
every outside call answered by tests.fakes.FakeUpstream, posts and activity in a throwaway SQLite file, and no
publisher thread. Chromium resolves no host but 127.0.0.1. Nothing leaves the machine and nothing is published.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
PYTHON = sys.executable
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

API_HEADERS = {"X-Poster-Request": "1", "Content-Type": "application/json"}
CRON_HEADERS = {"Authorization": "Bearer test-cron-secret"}  # BASE_ENV's CRON_SECRET

# Lighthouse's mobile profile with DevTools throttling: Slow 4G and a 4x slower CPU.
PROFILES: dict[str, dict[str, Any] | None] = {
    "desktop-localhost": None,
    "mobile-slow4g": {"latency": 562.5, "download": 1474.56 * 1024 / 8, "upload": 675 * 1024 / 8, "cpu": 4},
}
COLD_RUNS, WARM_RUNS = 5, 3
API_RUNS, API_WARMUP, API_WORKERS, API_PER_WORKER = 100, 5, 10, 20

TARGETS = {"lcp_ms": 2500, "fcp_ms": 1800, "ttfb_ms": 800, "inp_ms": 200, "cls": 0.1, "weight_kb": 1024, "js_gzip_kb": 200}


# =============================================================================
# The server (a child process, so its threads do not share the client's GIL)
# =============================================================================

def serve(db_path: str) -> None:
    import logging

    import requests
    from werkzeug.serving import make_server

    from poster import create_app
    from poster.config import Config
    from tests.conftest import BASE_ENV
    from tests.fakes import FakeUpstream

    def exit_with_parent() -> None:
        # On Windows the venv's python.exe is a launcher, so killing it leaves this interpreter running: exit when stdin closes.
        sys.stdin.read()
        os._exit(0)

    threading.Thread(target=exit_with_parent, daemon=True).start()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    upstream = FakeUpstream()
    requests.Session.request = (  # type: ignore[method-assign]
        lambda session, method, url, **kwargs: upstream.session_request(session, method, url, **kwargs))
    started = time.perf_counter()
    app = create_app(Config.from_env({**BASE_ENV, "DATABASE_URL": f"sqlite:///{db_path}"}, env_file=None))
    create_ms = (time.perf_counter() - started) * 1000
    server = make_server("127.0.0.1", 0, app, threaded=True)
    print(json.dumps({"port": server.server_port, "create_app_ms": round(create_ms, 1)}), flush=True)
    server.serve_forever()


class Server:
    def __init__(self, tmp: Path) -> None:
        self.log = tmp / "server.log"
        with self.log.open("w") as log:
            self.proc = subprocess.Popen([PYTHON, __file__, "serve", str(tmp / "bench.db")], cwd=ROOT,  # noqa: S603
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
        assert self.proc.stdout is not None  # noqa: S101
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"The server did not start:\n{self.log.read_text()}")
        info = json.loads(line)
        self.port: int = info["port"]
        self.create_app_ms: float = info["create_app_ms"]
        self.url = f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)


class Client:
    """One keep-alive connection, as a browser tab would hold."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.conn: http.client.HTTPConnection | None = None

    def request(self, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, bytes, float]:
        data = json.dumps(body).encode() if body is not None else None
        sent = {**(API_HEADERS if method == "POST" else {}), **(headers or {})}
        for attempt in (1, 2):
            if self.conn is None:
                # Blocking sockets: with a timeout, Python on Windows waits for connect() in select(), and those
                # wake-ups often land on the 15.6 ms timer tick, which would hide the server's real latency.
                self.conn = http.client.HTTPConnection("127.0.0.1", self.port)
            try:
                start = time.perf_counter()
                self.conn.request(method, path, body=data, headers=sent)
                response = self.conn.getresponse()
                payload = response.read()
                elapsed = (time.perf_counter() - start) * 1000
                if response.will_close:
                    self.close()
                return response.status, payload, elapsed
            except (http.client.HTTPException, ConnectionError):
                self.close()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def seed(client: Client) -> dict[str, int]:
    """120 queued posts (60 schedules to a Page and its Instagram account) and a full activity log (1000 entries)."""
    now = datetime.now(UTC).replace(microsecond=0)
    for i in range(60):
        due = (now + timedelta(days=1, minutes=17 * i)).isoformat().replace("+00:00", "Z")
        body = {"text": f"Benchmark post {i}: new arrivals this week, in store and online. #poster #bench{i}",
                "channelIds": ["pg1", "ig1"], "dueAt": due, "mediaUrl": f"https://cdn.example.com/{i}.jpg", "requestKey": f"bench-{i}"}
        status, payload, _ = client.request("POST", "/api/social/schedule", body)
        if status != 200:
            raise RuntimeError(f"Seeding a post failed: {status} {payload[:300]!r}")
    levels, categories = ["info", "success", "warn", "error"], ["user", "ai", "schedule", "retry"]
    for batch in range(10):
        entries = [{"id": f"log_{n:05d}", "level": levels[n % 4], "category": categories[n % 4], "message": f"Benchmark entry {n}",
                    "ts": (now - timedelta(seconds=n)).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
                   for n in range(batch * 100, batch * 100 + 100)]
        status, payload, _ = client.request("POST", "/api/activity", {"entries": entries})
        if status != 200:
            raise RuntimeError(f"Seeding the activity log failed: {status} {payload[:300]!r}")
    return {"posts": 120, "activity": 1000}


# =============================================================================
# API latency
# =============================================================================

def percentiles(values: list[float]) -> dict[str, float]:
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return {"p50": round(cuts[49], 2), "p95": round(cuts[94], 2), "p99": round(cuts[98], 2),
            "mean": round(statistics.fmean(values), 2), "max": round(max(values), 2)}


def bench_api(server: Server) -> dict[str, Any]:
    client = Client(server.port)
    _, html, _ = client.request("GET", "/")
    css = re.search(r'/assets/[^/"]+/css/poster\.css', html.decode())
    endpoints: list[tuple[str, str, str, Any, dict[str, str]]] = [
        ("GET /api/health", "GET", "/api/health", None, {}),
        ("GET /api/config", "GET", "/api/config", None, {}),
        ("GET / (dashboard)", "GET", "/", None, {}),
        ("GET poster.css", "GET", css.group(0) if css else "/", None, {}),
        ("POST /api/social/posts", "POST", "/api/social/posts", {}, {}),
        ("POST /api/activity/list", "POST", "/api/activity/list", {}, {}),
        ("GET /api/settings/status", "GET", "/api/settings/status", None, {}),
        ("GET /api/settings/integrations", "GET", "/api/settings/integrations", None, {}),
        ("GET /api/publish/due (none due)", "GET", "/api/publish/due", None, CRON_HEADERS),
    ]
    names = [e[0] for e in endpoints]
    timings: dict[str, list[float]] = {n: [] for n in names}
    statuses: dict[str, Counter[int]] = {n: Counter() for n in names}
    sizes: dict[str, int] = {}
    # Round-robin, not one endpoint after another: a burst of load from elsewhere on the machine then lands on
    # every endpoint alike instead of making one of them look slow.
    for round_no in range(API_WARMUP + API_RUNS):
        for name, method, path, body, headers in endpoints:
            status, payload, ms = client.request(method, path, body, headers)
            if round_no >= API_WARMUP:
                timings[name].append(ms)
                statuses[name][status] += 1
                sizes[name] = len(payload)
    client.close()

    def worker(offset: int) -> list[tuple[str, float]]:
        """One of API_WORKERS clients at once, each cycling through every endpoint from its own starting point."""
        own, out = Client(server.port), []
        try:
            for i in range(API_PER_WORKER * len(endpoints)):
                name, method, path, body, headers = endpoints[(offset + i) % len(endpoints)]
                out.append((name, own.request(method, path, body, headers)[2]))
            return out
        finally:
            own.close()

    started = time.perf_counter()
    with ThreadPoolExecutor(API_WORKERS) as pool:
        loaded = [sample for chunk in pool.map(worker, range(API_WORKERS)) for sample in chunk]
    wall = time.perf_counter() - started
    results: dict[str, Any] = {"endpoints": {}, "mixed_load": {"workers": API_WORKERS, "requests": len(loaded),
                                                              "throughput_rps": round(len(loaded) / wall, 1)}}
    for name in names:
        results["endpoints"][name] = {"sequential": percentiles(timings[name]),
                                      "concurrent": percentiles([ms for n, ms in loaded if n == name]),
                                      "bytes": sizes[name], "statuses": dict(statuses[name])}
        r = results["endpoints"][name]
        print(f"  api  {name:34} p50 {r['sequential']['p50']:7.2f} ms  p95 {r['sequential']['p95']:7.2f} ms"
              f"  mixed x{API_WORKERS} p95 {r['concurrent']['p95']:8.2f} ms", flush=True)
    print(f"  api  mixed load, {API_WORKERS} clients: {results['mixed_load']['throughput_rps']} req/s", flush=True)
    return results


# =============================================================================
# Page load
# =============================================================================

INIT_SCRIPT = """(() => {
  const b = window.__bench = {lcp: 0, lcpElement: '', cls: 0, inp: 0, events: [], marks: []};
  const label = el => el ? el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') : '';
  const watch = (type, fn, extra) => {
    try { new PerformanceObserver(list => list.getEntries().forEach(fn)).observe({type, buffered: true, ...extra}); } catch (e) {}
  };
  watch('largest-contentful-paint', e => { b.lcp = e.startTime; b.lcpElement = label(e.element); });
  watch('layout-shift', e => { if (!e.hadRecentInput) b.cls += e.value; });
  watch('event', e => {
    if (!e.interactionId) return;
    b.inp = Math.max(b.inp, e.duration);
    const el = e.target && e.target.closest ? (e.target.closest('[id]') || e.target) : null;
    b.events.push({id: e.interactionId, name: e.name, target: label(el), start: e.startTime, duration: e.duration,
                   processingStart: e.processingStart, processingEnd: e.processingEnd});
  }, {durationThreshold: 16});
})();"""

COLLECT = """() => {
  const nav = performance.getEntriesByType('navigation')[0];
  const fcp = performance.getEntriesByName('first-contentful-paint')[0];
  return {
    ttfb: nav.responseStart, docEnd: nav.responseEnd, dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd,
    html: {transfer: nav.transferSize, decoded: nav.decodedBodySize},
    fcp: fcp ? fcp.startTime : null, bench: window.__bench,
    resources: performance.getEntriesByType('resource').map(r => ({
      url: r.name, start: r.startTime, end: r.responseEnd, transfer: r.transferSize, encoded: r.encodedBodySize,
      decoded: r.decodedBodySize, blocking: r.renderBlockingStatus || ''})),
  };
}"""


def kind(url: str) -> str:
    path = urlparse(url).path
    if "/api/" in path:
        return "api"
    for ext, name in ((".js", "js"), (".css", "css"), (".jpg", "img"), (".jpeg", "img"), (".png", "img"), (".webp", "img"),
                      (".avif", "img"), (".svg", "img"), (".woff2", "font")):
        if path.endswith(ext):
            return name
    return "other"


def module_levels() -> dict[str, Any]:
    """How many round trips the browser needs to discover every module: main.js, then what it imports, and so on."""
    from tools.check_js import IMPORT_RE, STAR_IMPORT_RE, resolve

    js_dir = STATIC_DIR / "js"
    graph: dict[str, set[str]] = {}
    for file in js_dir.rglob("*.js"):
        name = file.relative_to(js_dir).as_posix()
        src = file.read_text(encoding="utf-8")
        graph[name] = {resolve(name, m.group(2)) for regex in (IMPORT_RE, STAR_IMPORT_RE) for m in regex.finditer(src)}
    depth, queue = {"main.js": 1}, deque(["main.js"])
    while queue:
        module = queue.popleft()
        for target in graph.get(module, ()):
            if target not in depth:
                depth[target] = depth[module] + 1
                queue.append(target)
    deepest = max(depth.values())
    return {"modules": len(depth), "levels": deepest, "per_level": dict(sorted(Counter(depth.values()).items())),
            "deepest": sorted(m for m, d in depth.items() if d == deepest)}


def load_once(context: Any, url: str, profile: dict[str, Any] | None, interact: bool) -> dict[str, Any]:
    page = context.new_page()
    page.set_default_timeout(20_000)
    failed: list[str] = []
    errors: list[str] = []
    page.on("requestfailed", lambda r: failed.append(r.url))
    page.on("pageerror", lambda e: errors.append(str(e)))
    if profile:
        cdp = context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": profile["latency"],
                                                      "downloadThroughput": profile["download"], "uploadThroughput": profile["upload"]})
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": profile["cpu"]})
    started = time.perf_counter()
    page.goto(url, wait_until="load", timeout=180_000)
    page.wait_for_load_state("networkidle", timeout=180_000)
    settled_ms = (time.perf_counter() - started) * 1000
    interaction_error = ""
    if interact:
        steps: list[tuple[str, Callable[[], None]]] = [
            ("theme toggle (to dark)", lambda: page.click("#theme-toggle")),
            ("theme toggle (to light)", lambda: page.click("#theme-toggle")),
            ("open settings", lambda: page.click("#open-settings")),
            ("close settings (Escape)", lambda: page.keyboard.press("Escape")),
        ]
        try:
            for label, act in steps:  # each interaction is named after the step that caused it
                page.evaluate("label => window.__bench.marks.push([label, performance.now()])", label)
                act()
            page.wait_for_timeout(600)  # event timing entries arrive after the next paint
        except Exception as exc:  # a missing control is reported, not fatal
            interaction_error = str(exc).splitlines()[0]
    data: dict[str, Any] = page.evaluate(COLLECT)
    page.close()
    data.update(failed=failed, errors=errors, settled_ms=settled_ms, interaction_error=interaction_error)
    return data


def interactions(events: list[dict[str, Any]], marks: list[list[Any]]) -> list[dict[str, Any]]:
    """Event timing entries grouped by interaction: how long until the handlers ran, how long they ran, and how long
    until the next frame was painted. Named after the benchmark step that started just before it."""
    grouped: dict[int, list[dict[str, Any]]] = {}
    for event in events:
        grouped.setdefault(event["id"], []).append(event)
    out = []
    for entries in grouped.values():
        first = min(entries, key=lambda e: e["start"])
        worst = max(entries, key=lambda e: e["duration"])
        end = max(e["start"] + e["duration"] for e in entries)
        handlers_end = max(e["processingEnd"] for e in entries)
        target = next((e["target"] for e in entries if e["target"]), "")
        step = [label for label, at in marks if at <= first["start"]]
        name = step[-1] if step else f"{first['name']} {target}".strip()
        out.append({"interaction": name, "target": target, "duration": worst["duration"],
                    "input_delay": round(first["processingStart"] - first["start"], 1),
                    "processing": round(sum(e["processingEnd"] - e["processingStart"] for e in entries), 1),
                    "presentation": round(end - handlers_end, 1)})
    return sorted(out, key=lambda i: -i["duration"])


def summarize_load(data: dict[str, Any], origin: str) -> dict[str, Any]:
    by_kind: dict[str, dict[str, float]] = {}
    for r in data["resources"]:
        k = kind(r["url"]) if r["url"].startswith(origin) else "outside"
        slot = by_kind.setdefault(k, {"count": 0, "transfer_kb": 0.0, "decoded_kb": 0.0})
        slot["count"] += 1
        slot["transfer_kb"] += r["transfer"] / 1024
        slot["decoded_kb"] += r["decoded"] / 1024
    js = [r for r in data["resources"] if r["url"].startswith(origin) and kind(r["url"]) == "js"]
    b = data["bench"]
    return {
        "ttfb_ms": data["ttfb"], "doc_ms": data["docEnd"], "fcp_ms": data["fcp"], "lcp_ms": b["lcp"], "lcp_element": b["lcpElement"],
        "cls": b["cls"], "inp_ms": b["inp"], "interactions": interactions(b["events"], b["marks"]), "dcl_ms": data["dcl"], "load_ms": data["load"],
        "settled_ms": data["settled_ms"],
        "js_chain_ms": (max(r["end"] for r in js) - min(r["start"] for r in js)) if js else 0,
        "requests": len(data["resources"]) + 1,
        "weight_kb": (data["html"]["transfer"] + sum(r["transfer"] for r in data["resources"])) / 1024,
        "html_kb": data["html"]["decoded"] / 1024, "by_kind": {k: {n: round(v, 1) for n, v in s.items()} for k, s in by_kind.items()},
        "render_blocking": [urlparse(r["url"]).path for r in data["resources"] if r["blocking"] == "blocking"],
        "outside_requests_blocked": len(data["failed"]), "page_errors": data["errors"], "interaction_error": data["interaction_error"],
    }


def gzip_sizes(urls: list[str]) -> dict[str, float]:
    """What the loaded JS and CSS weigh compressed (Flask's dev server sends them uncompressed)."""
    sizes = {"js_raw_kb": 0.0, "js_gzip_kb": 0.0, "css_raw_kb": 0.0, "css_gzip_kb": 0.0}
    for url in urls:
        match = re.match(r"/assets/[^/]+/(.+)$", urlparse(url).path)
        k = kind(url)
        if not match or k not in ("js", "css"):
            continue
        raw = (STATIC_DIR / match.group(1)).read_bytes()
        sizes[f"{k}_raw_kb"] += len(raw) / 1024
        sizes[f"{k}_gzip_kb"] += len(gzip.compress(raw, 6)) / 1024
    return {key: round(value, 1) for key, value in sizes.items()}


def median_of(runs: list[dict[str, Any]], key: str) -> float:
    values = [r[key] for r in runs if r[key] is not None]
    return round(statistics.median(values), 4 if key == "cls" else 1) if values else -1


def bench_page(server: Server) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    url = server.url + "/"
    out: dict[str, Any] = {"modules": module_levels(), "profiles": {}}
    with sync_playwright() as p:
        # Only 127.0.0.1 resolves: the seeded posts' image URLs and anything else outside fail at once.
        browser = p.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        out["chromium"] = browser.version
        for name, profile in PROFILES.items():
            cold, warm = [], []
            for run in range(COLD_RUNS):
                context = browser.new_context(viewport={"width": 1400, "height": 1000}, locale="en-GB", timezone_id="UTC")
                context.add_init_script(INIT_SCRIPT)
                try:
                    data = load_once(context, url, profile, interact=True)
                    cold.append(summarize_load(data, server.url))
                    if run == 0:
                        out["gzip"] = gzip_sizes([r["url"] for r in data["resources"]])
                        html = Client(server.port).request("GET", "/")[1]
                        out["gzip"] |= {"html_raw_kb": round(len(html) / 1024, 1), "html_gzip_kb": round(len(gzip.compress(html, 6)) / 1024, 1)}
                    if run < WARM_RUNS:  # a second visit in the same context: the hashed assets come from the cache
                        warm.append(summarize_load(load_once(context, url, profile, interact=False), server.url))
                finally:
                    context.close()
            keys = ("ttfb_ms", "doc_ms", "fcp_ms", "lcp_ms", "cls", "inp_ms", "dcl_ms", "load_ms", "settled_ms", "js_chain_ms", "weight_kb")
            by_interaction: dict[str, list[dict[str, Any]]] = {}
            for run_data in cold:
                for item in run_data["interactions"]:
                    by_interaction.setdefault(item["interaction"], []).append(item)
            out["profiles"][name] = {
                "throttling": profile, "cold": {k: median_of(cold, k) for k in keys}, "warm": {k: median_of(warm, k) for k in keys},
                "interactions": {label: {k: median_of(items, k) for k in ("duration", "input_delay", "processing", "presentation")}
                                 | {"seen_in_runs": len(items)} for label, items in by_interaction.items()},
                "cold_first": cold[0], "warm_first": warm[0], "runs": {"cold": cold, "warm": warm}}
            c = out["profiles"][name]["cold"]
            print(f"  page {name:18} cold: TTFB {c['ttfb_ms']:.0f}  FCP {c['fcp_ms']:.0f}  LCP {c['lcp_ms']:.0f}  CLS {c['cls']:.3f}"
                  f"  INP {c['inp_ms']:.0f}  weight {c['weight_kb']:.0f} KB", flush=True)
        browser.close()
    return out


# =============================================================================
# The development loop
# =============================================================================

def timed(cmd: list[str], runs: int, prepare: Callable[[], None] | None = None) -> dict[str, Any]:
    times, failures, tail = [], [], ""
    for _ in range(runs):
        if prepare:
            prepare()
        started = time.perf_counter()
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")  # noqa: S603
        times.append(time.perf_counter() - started)
        lines = [line.strip() for line in (result.stdout + result.stderr).splitlines() if line.strip()]
        tail = lines[-1] if lines else ""
        if result.returncode != 0:  # kept, so an intermittent failure can be diagnosed afterwards
            failures.append([line for line in lines if line.startswith(("FAILED", "ERROR", "E "))][-15:] or lines[-15:])
    return {"median_s": round(statistics.median(times), 2), "min_s": round(min(times), 2), "max_s": round(max(times), 2), "runs": runs,
            "ok": not failures, "failed_runs": len(failures), "failures": failures, "last_line": tail[:200]}


def bench_build(tmp: Path, server: Server | None) -> dict[str, Any]:
    cache = tmp / "mypy-cache"
    steps: list[tuple[str, list[str], int, Callable[[], None] | None]] = [
        ("python startup", [PYTHON, "-c", "pass"], 5, None),
        ("import poster (cold start)", [PYTHON, "-c", "import poster.web"], 5, None),
        ("ruff check (no cache)", [PYTHON, "-m", "ruff", "check", ".", "--no-cache"], 3, None),
        ("mypy strict (cold cache)", [PYTHON, "-m", "mypy", "--cache-dir", str(cache)], 2, lambda: shutil.rmtree(cache, ignore_errors=True)),
        ("mypy strict (warm cache)", [PYTHON, "-m", "mypy", "--cache-dir", str(cache)], 3, None),
        ("check_js", [PYTHON, "tools/check_js.py"], 3, None),
        ("pytest server suite", [PYTHON, "-m", "pytest", "tests", "--ignore=tests/browser", "-q"], 3, None),
        ("pytest browser suite", [PYTHON, "-m", "pytest", "tests/browser", "-q"], 1, None),
    ]
    out: dict[str, Any] = {}
    for name, cmd, runs, prepare in steps:
        out[name] = timed(cmd, runs, prepare)
        state = "ok" if out[name]["ok"] else f"FAILED {out[name]['failed_runs']}/{runs} runs"
        print(f"  build {name:28} {out[name]['median_s']:7.2f} s  {state}  {out[name]['last_line'][:70]}", flush=True)
        for failure in out[name]["failures"]:
            print("        " + "\n        ".join(failure), flush=True)
    out["import poster (cold start)"]["net_s"] = round(out["import poster (cold start)"]["median_s"] - out["python startup"]["median_s"], 2)
    if server:
        out["create_app_ms"] = server.create_app_ms
    out["not_applicable"] = {"cold build / HMR": "no build step: plain ES modules, assets hashed when the app starts",
                             "docker build": "no Dockerfile (deployed as a Vercel Python function)"}
    return out


# =============================================================================
# Flat metrics, saving and comparing
# =============================================================================

def flatten(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every comparable number: name -> value, unit, and whether lower or higher is better."""
    m: dict[str, dict[str, Any]] = {}

    def add(name: str, value: float, unit: str, better: str = "lower") -> None:
        m[name] = {"value": value, "unit": unit, "better": better}

    page = result.get("page")
    if page:
        for profile, data in page["profiles"].items():
            for phase in ("cold", "warm"):
                for key, unit in (("ttfb_ms", "ms"), ("doc_ms", "ms"), ("fcp_ms", "ms"), ("lcp_ms", "ms"), ("cls", ""), ("inp_ms", "ms"),
                                  ("dcl_ms", "ms"), ("load_ms", "ms"), ("js_chain_ms", "ms"), ("weight_kb", "KB")):
                    # DevTools throttling delays the body, not the headers: TTFB is only meaningful unthrottled.
                    if (phase == "warm" and key == "inp_ms") or (key == "ttfb_ms" and data["throttling"]):
                        continue
                    add(f"page.{profile}.{phase}.{key}", data[phase][key], unit)
        first = page["profiles"]["desktop-localhost"]["cold_first"]
        add("page.requests", first["requests"], "count")
        add("page.html_kb", round(first["html_kb"], 1), "KB")
        for key, value in page["gzip"].items():
            add(f"page.{key}", value, "KB")
        add("page.module_levels", page["modules"]["levels"], "count")
    api = result.get("api")
    if api:
        for name, data in api["endpoints"].items():
            add(f"api.{name}.p50", data["sequential"]["p50"], "ms")
            add(f"api.{name}.p95", data["sequential"]["p95"], "ms")
            add(f"api.{name}.mixed.p95", data["concurrent"]["p95"], "ms")
            add(f"api.{name}.bytes", data["bytes"], "B")
        add("api.mixed_load.rps", api["mixed_load"]["throughput_rps"], "req/s", "higher")
    for name, data in (result.get("build") or {}).items():
        if isinstance(data, dict) and "median_s" in data:
            add(f"build.{name}", data["net_s"] if "net_s" in data else data["median_s"], "s")
    create_ms = (result.get("build") or {}).get("create_app_ms")
    if create_ms is not None:
        add("build.create_app", float(create_ms), "ms")
    return m


NOISE_FLOOR = {"ms": 3.0, "s": 0.3, "KB": 0.5, "B": 64, "count": 0, "req/s": 10.0, "": 0.005}
# (warn, regression) relative change for timings. Measured with an unchanged rerun on a busy Windows workstation:
# millisecond latencies moved up to ~55% and whole-command timings ~25%, so tighter limits only report noise.
TIMING_LIMITS = {"s": (0.20, 0.40), "ms": (0.30, 0.60), "req/s": (0.25, 0.50)}


def verdict(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, str]:
    b, a, unit = before["value"], after["value"], after["unit"]
    delta = a - b
    worse = delta > 0 if after["better"] == "lower" else delta < 0
    sign = "+" if delta >= 0 else ""
    shown = f"{sign}{delta:.3f}" if unit == "" else f"{sign}{delta:.1f}{unit}"
    if abs(delta) <= NOISE_FLOOR.get(unit, 0) or b == a:
        return shown, "SAME"
    rel = abs(delta) / abs(b) if b else 1.0
    deterministic = unit in ("KB", "B", "count")
    if not worse:
        return shown, "BETTER" if (deterministic or rel > TIMING_LIMITS.get(unit, (0.10, 0.25))[0]) else "SAME"
    if deterministic:
        return shown, "REGRESSION" if rel > 0.10 else "WARN"
    warn, regress = TIMING_LIMITS.get(unit, (0.10, 0.25))
    return shown, "REGRESSION" if rel > regress else ("WARN" if rel > warn else "SAME")


def compare(before: dict[str, Any], after: dict[str, Any]) -> str:
    old, new = flatten(before), flatten(after)
    rows = ["| Metric | Before | After | Delta | Verdict |", "|---|---|---|---|---|"]
    counts: Counter[str] = Counter()
    for name in new:
        if name not in old:
            continue
        shown, result = verdict(old[name], new[name])
        counts[result] += 1
        unit = new[name]["unit"]
        rows.append(f"| {name} | {old[name]['value']}{unit} | {new[name]['value']}{unit} | {shown} | {result} |")
    rows.append("")
    rows.append(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    same_machine = ("os", "cpus", "python", "processor")
    if any((before.get("machine") or {}).get(k) != (after.get("machine") or {}).get(k) for k in same_machine):
        rows.append("Note: the baseline was measured on a different machine or setup; timings are not comparable.")
    return "\n".join(rows)


def git_state() -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()  # noqa: S603, S607
    return {"commit": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


def main() -> int:
    if len(sys.argv) > 2 and sys.argv[1] == "serve":
        serve(sys.argv[2])
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["baseline", "compare", "run"])
    parser.add_argument("--only", default="page,api,build", help="comma-separated: page, api, build")
    args = parser.parse_args()
    parts = set(args.only.split(","))
    result: dict[str, Any] = {
        "schema": 1, "label": args.mode, "created": datetime.now(UTC).isoformat(timespec="seconds"), "git": git_state(),
        "machine": {"os": platform.platform(), "cpus": os.cpu_count(), "python": platform.python_version(), "processor": platform.processor()},
        "method": {"server": "werkzeug threaded dev server, hermetic (BASE_ENV + FakeUpstream), SQLite file",
                   "seed": None, "page_runs": {"cold": COLD_RUNS, "warm": WARM_RUNS}, "api_runs": API_RUNS,
                   "api_concurrency": f"{API_WORKERS} workers x {API_PER_WORKER} requests", "targets": TARGETS},
    }
    with tempfile.TemporaryDirectory(prefix="poster-bench-", ignore_cleanup_errors=True) as tmp_name:
        tmp = Path(tmp_name)
        server = Server(tmp) if parts & {"page", "api", "build"} else None
        try:
            if server:
                result["method"]["seed"] = seed(Client(server.port))
            if "api" in parts and server:
                print("API latency", flush=True)
                result["api"] = bench_api(server)
            if "page" in parts and server:
                print("Page load", flush=True)
                result["page"] = bench_page(server)
                result["machine"]["chromium"] = result["page"]["chromium"]
        finally:
            if server:
                server.stop()
        if "build" in parts:
            print("Development loop", flush=True)
            result["build"] = bench_build(tmp, server)
    name = {"baseline": "baseline.json", "compare": "latest.json", "run": "latest.json"}[args.mode]
    previous = OUT_DIR / name
    if args.mode == "baseline" and parts != {"page", "api", "build"} and previous.exists():
        # A partial baseline replaces only the sections it measured.
        kept = json.loads(previous.read_text(encoding="utf-8"))
        result = {**kept, **{k: v for k, v in result.items() if k not in ("page", "api", "build")},
                  **{k: result[k] for k in ("page", "api", "build") if k in result}}
        result["machine"] = {**kept.get("machine", {}), **result["machine"]}
        result["partial_update"] = sorted(parts)
    result["metrics"] = flatten(result)
    (OUT_DIR / name).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved {OUT_DIR / name}")
    if args.mode == "compare":
        baseline = OUT_DIR / "baseline.json"
        if not baseline.exists():
            print("No baseline.json yet: run `baseline` first.")
            return 1
        print(compare(json.loads(baseline.read_text(encoding="utf-8")), result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
