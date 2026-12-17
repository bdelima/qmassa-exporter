#!/usr/bin/env python3
"""
qmassa-exporter: reads qmassa's continuous JSON output (through a named pipe,
so nothing accumulates on disk) and serves it as a Prometheus /metrics
endpoint. Bridges qmassa (real per-engine GPU usage via DRM fdinfo, works on
xe) into Prometheus without needing the qmmd daemon (which requires a newer
Rust than most distros currently package).

qmassa runs under a small supervisor: if it exits, the exit status and its
output are logged and it is started again. The exporter also reports how old
its newest sample is, and stops publishing the GPU series once that sample is
too old to trust, so a dead qmassa shows up as a gap instead of a flat line.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

QMASSA_BIN = "/usr/local/bin/qmassa"
STREAM_FILE = "/tmp/qmassa_stream.json"
PORT = int(os.environ.get("EXPORTER_PORT", "9820"))
INTERVAL_MS = os.environ.get("QMASSA_INTERVAL_MS", "1000")
VERSION_FILE = "/app/VERSION"

# Restart pacing: a run shorter than FAST_EXIT_SECONDS counts as a quick
# failure and doubles the wait before the next start (up to MAX_RESTART_DELAY).
RESTART_DELAY = 5
MAX_RESTART_DELAY = 60
FAST_EXIT_SECONDS = 30


def log(msg):
    print(f"qmassa-exporter: {msg}", file=sys.stderr, flush=True)


def read_version():
    # The image's version, written to VERSION_FILE at build time. The
    # APP_VERSION env var is only a fallback: a container recreated by a tool
    # that copies the old container's config (Portainer does) keeps the OLD
    # env value, while the file always belongs to the image actually running.
    try:
        with open(VERSION_FILE) as f:
            v = f.read().strip()
        if v and v != "unknown":
            return v
    except OSError:
        pass
    return os.environ.get("APP_VERSION", "unknown")


def interval_seconds():
    try:
        return max(float(INTERVAL_MS) / 1000.0, 0.001)
    except ValueError:
        return 1.0


def stale_seconds():
    # How old the newest sample may get before the GPU series are withheld.
    # QMASSA_STALE_SECONDS=0 turns that off (always serve the last values).
    try:
        return float(os.environ["QMASSA_STALE_SECONDS"])
    except (KeyError, ValueError):
        return max(30.0, 6 * interval_seconds())


APP_VERSION = read_version()
STALE_SECONDS = stale_seconds()

# One entry per GPU qmassa reports, keyed by PCI address (e.g. "0000:03:00.0"):
#   {"name": ..., "driver": ..., "eng_usage": {engine: pct},
#    "power": {"gpu": watts, "package": watts} or None, "clients": [...]}
# sample_time is when the newest usable sample arrived (time.monotonic());
# until the first one arrives it is the exporter's start time.
latest = {"devs": {}, "sample_time": time.monotonic()}
# up: 1 while the qmassa child is running. restarts: times it was restarted.
qstate = {"up": 0, "restarts": 0}
lock = threading.Lock()


def escape_label(value):
    # Prometheus text format: backslash, double quote and newline are escaped.
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def parse_power(power):
    """Newest power reading as {"gpu": watts, "package": watts}, or None.

    qmassa keeps a rolling window of {"gpu_cur_power", "pkg_cur_power"} entries
    per device (an empty list when the driver reports no power). Only the
    newest entry is used. A domain missing or not a number is left out.
    """
    if not power:
        return None
    last = power[-1]
    out = {}
    for domain, key in (("gpu", "gpu_cur_power"), ("package", "pkg_cur_power")):
        val = last.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[domain] = float(val)
    return out or None


def _number(val):
    """val as a float, or None when it is not a real number (bool excluded)."""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return None


def parse_memory(mem_info):
    """Newest memory reading as {"system": (used, total), "vram": (used, total)}.

    qmassa keeps a rolling window of {"smem_used", "smem_total", "vram_used",
    "vram_total"} entries (an empty list when the driver reports none). A kind
    whose total and used are both 0 (an iGPU has no VRAM) is left out.
    """
    if not mem_info or not isinstance(mem_info[-1], dict):
        return {}
    last = mem_info[-1]
    out = {}
    for kind, used_key, total_key in (("system", "smem_used", "smem_total"),
                                      ("vram", "vram_used", "vram_total")):
        used, total = _number(last.get(used_key)), _number(last.get(total_key))
        if used is None or total is None or (used == 0 and total == 0):
            continue
        out[kind] = (used, total)
    return out


def parse_freqs(freqs):
    """Newest clocks as {gt_index: {"current": MHz, "actual": MHz, "min": MHz, "max": MHz}}.

    qmassa keeps a rolling window; each entry is a list with one record per
    GT (graphics tile) holding "cur_freq", "act_freq", "min_freq", "max_freq".
    """
    if not freqs or not isinstance(freqs[-1], list):
        return {}
    out = {}
    for gt, rec in enumerate(freqs[-1]):
        if not isinstance(rec, dict):
            continue
        vals = {}
        for kind, key in (("current", "cur_freq"), ("actual", "act_freq"),
                          ("min", "min_freq"), ("max", "max_freq")):
            v = _number(rec.get(key))
            if v is not None:
                vals[kind] = v
        if vals:
            out[gt] = vals
    return out


def parse_temps(temps):
    """Newest temperatures as {sensor name: degrees C}.

    qmassa keeps a rolling window; each entry is a list of {"name", "temp"}
    records, one per hwmon temperature sensor (already in degrees C).
    """
    if not temps or not isinstance(temps[-1], list):
        return {}
    out = {}
    for rec in temps[-1]:
        if not isinstance(rec, dict):
            continue
        v = _number(rec.get("temp"))
        if v is not None and rec.get("name") not in (None, ""):
            out[str(rec["name"])] = v
    return out


def parse_devs(sample):
    """Turn one qmassa trace sample into {pci_dev: device dict}.

    Every GPU in the sample is exported, not just the first one. A device whose
    entry has an unexpected shape is skipped on its own, so one bad device
    never hides the others. Returns {} when the sample has no usable device.
    """
    devs = {}
    for dev in sample.get("devs_state") or []:
        try:
            pci_dev = str(dev["pci_dev"])
            dev_stats = dev.get("dev_stats", {})
            eng_usage = dev_stats.get("eng_usage", {})
            clients = dev.get("clis_stats", [])

            devs[pci_dev] = {
                "name": dev.get("vdr_dev") or pci_dev,
                "driver": dev.get("drv_name") or "",
                "eng_usage": {
                    k: (v[-1] if v else 0.0) for k, v in eng_usage.items()
                },
                "power": parse_power(dev_stats.get("power")),
                "memory": parse_memory(dev_stats.get("mem_info")),
                "freqs": parse_freqs(dev_stats.get("freqs")),
                "temps": parse_temps(dev_stats.get("temps")),
                "clients": [
                    {
                        "pid": c["pid"],
                        "comm": c["comm"],
                        "cpu": (c["cpu_usage"][-1] if c["cpu_usage"] else 0.0),
                    }
                    for c in clients
                    if c.get("is_active")
                ],
            }
        except (KeyError, IndexError, TypeError, AttributeError):
            continue
    return devs


def render_metrics(devs, version, health=None):
    """Render the Prometheus text exposition for the given devices.

    health is {"qmassa_up": 0|1, "restarts": int, "sample_age": seconds}; the
    exporter-health series are left out when it is None.
    """
    lines = [
        "# HELP qmassa_exporter_build_info Exporter build metadata (always 1, version in the label)",
        "# TYPE qmassa_exporter_build_info gauge",
        f'qmassa_exporter_build_info{{version="{version}"}} 1',
    ]
    if health is not None:
        lines += [
            "# HELP qmassa_exporter_qmassa_up 1 while the qmassa child process is running, 0 while it is down or being restarted",
            "# TYPE qmassa_exporter_qmassa_up gauge",
            f'qmassa_exporter_qmassa_up {health["qmassa_up"]}',
            "# HELP qmassa_exporter_qmassa_restarts_total Times the exporter has restarted qmassa since the exporter started",
            "# TYPE qmassa_exporter_qmassa_restarts_total counter",
            f'qmassa_exporter_qmassa_restarts_total {health["restarts"]}',
            "# HELP qmassa_exporter_last_sample_age_seconds Seconds since the newest usable qmassa sample (counted from exporter start until the first one arrives)",
            "# TYPE qmassa_exporter_last_sample_age_seconds gauge",
            f'qmassa_exporter_last_sample_age_seconds {health["sample_age"]:.3f}',
        ]

    lines.append("# HELP qmassa_gpu_engine_busy_percent GPU engine busy percentage (DRM fdinfo, via qmassa); device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_engine_busy_percent gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for engine, pct in d["eng_usage"].items():
            lines.append(
                f'qmassa_gpu_engine_busy_percent{{{dev_l},engine="{escape_label(engine)}"}} {pct}'
            )

    lines.append("# HELP qmassa_gpu_power_watts GPU power draw in watts as reported by qmassa; domain=\"gpu\" is the GPU itself, domain=\"package\" the larger package (card or SoC). A domain a driver does not report is left out or reads 0; device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_power_watts gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        if not d["power"]:
            continue
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for domain in ("gpu", "package"):
            if domain in d["power"]:
                lines.append(
                    f'qmassa_gpu_power_watts{{{dev_l},domain="{domain}"}} {d["power"][domain]}'
                )

    lines.append("# HELP qmassa_gpu_temperature_celsius GPU temperature in degrees Celsius from the driver's hwmon sensors; sensor = the sensor name qmassa reports; device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_temperature_celsius gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for sensor in sorted(d["temps"]):
            lines.append(
                f'qmassa_gpu_temperature_celsius{{{dev_l},sensor="{escape_label(sensor)}"}} {d["temps"][sensor]}'
            )

    lines.append("# HELP qmassa_gpu_frequency_mhz GPU clock in MHz per GT; kind=current is the requested clock, actual the delivered clock, min and max the limits; device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_frequency_mhz gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for gt in sorted(d["freqs"]):
            for kind in ("current", "actual", "min", "max"):
                if kind in d["freqs"][gt]:
                    lines.append(
                        f'qmassa_gpu_frequency_mhz{{{dev_l},gt="{gt}",kind="{kind}"}} {d["freqs"][gt][kind]}'
                    )

    lines.append("# HELP qmassa_gpu_memory_used_bytes GPU memory in use; type=vram is the card's own memory, type=system the shared system memory the GPU can use; device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_memory_used_bytes gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for kind in ("vram", "system"):
            if kind in d["memory"]:
                lines.append(f'qmassa_gpu_memory_used_bytes{{{dev_l},type="{kind}"}} {d["memory"][kind][0]}')
    lines.append("# HELP qmassa_gpu_memory_total_bytes GPU memory available, same type labels as qmassa_gpu_memory_used_bytes")
    lines.append("# TYPE qmassa_gpu_memory_total_bytes gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for kind in ("vram", "system"):
            if kind in d["memory"]:
                lines.append(f'qmassa_gpu_memory_total_bytes{{{dev_l},type="{kind}"}} {d["memory"][kind][1]}')

    lines.append("# HELP qmassa_gpu_client_cpu_percent Per-process CPU percent for active GPU clients; device = PCI address, name = GPU model")
    lines.append("# TYPE qmassa_gpu_client_cpu_percent gauge")
    for pci_dev in sorted(devs):
        d = devs[pci_dev]
        dev_l = f'device="{escape_label(pci_dev)}",name="{escape_label(d["name"])}"'
        for c in d["clients"]:
            comm = c["comm"].replace('"', "")
            lines.append(
                f'qmassa_gpu_client_cpu_percent{{{dev_l},pid="{c["pid"]}",comm="{comm}"}} {c["cpu"]}'
            )

    return "\n".join(lines) + "\n"


def format_duration(seconds):
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if d or h:
        parts.append(f"{h}h")
    if d or h or m:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return " ".join(parts)


def describe_exit(rc):
    # Popen.returncode is negative when the process was killed by a signal.
    if rc < 0:
        try:
            name = signal.Signals(-rc).name
        except ValueError:
            name = f"signal {-rc}"
        return f"killed by {name}"
    return f"exit status {rc}"


def pump_output(proc):
    """Forward qmassa's own output (stdout and stderr) to the exporter's log."""
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            log(f"qmassa: {line}")


def tail_fifo():
    """Read qmassa's trace from the FIFO and keep the newest sample.

    Opening a FIFO for reading blocks until qmassa opens the write end (the
    supervisor unblocks this if qmassa dies first). End of file means qmassa
    closed its end, i.e. it exited, and this run's reader is done.
    """
    try:
        with open(STREAM_FILE, "r") as f:
            # First two lines are a version string and the run's config echo,
            # not a data sample -- skip them once.
            f.readline()
            f.readline()

            got_first = False
            while True:
                line = f.readline()
                if not line:
                    return
                line = line.strip()
                if not line:
                    continue
                try:
                    sample = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # qmassa's trace stream isn't guaranteed to be one flat JSON
                # object per line (a stray/partial-write line can decode to a
                # bare scalar, e.g. a float). Guard the type before treating
                # it as a dict, and never let a single malformed sample stop
                # this loop.
                if not isinstance(sample, dict):
                    continue
                # Malformed/unexpected shape for this one sample -- skip it
                # (an empty result), keep the last good values, keep tailing.
                new_devs = parse_devs(sample)
                if not new_devs:
                    continue

                with lock:
                    latest["devs"] = new_devs
                    latest["sample_time"] = time.monotonic()
                if not got_first:
                    got_first = True
                    log(f"first sample received ({len(new_devs)} GPU(s))")
    except Exception:
        log("sample reader stopped on an error:\n" + traceback.format_exc())


def release_reader(reader):
    # If qmassa died before opening the FIFO, the reader is still blocked in
    # open(). Opening the write end (it only succeeds while a reader is
    # waiting) lets it through, and closing it again gives the reader EOF.
    deadline = time.monotonic() + 5
    while reader.is_alive() and time.monotonic() < deadline:
        try:
            os.close(os.open(STREAM_FILE, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass  # no reader waiting right now
        reader.join(0.2)
    if reader.is_alive():
        log("sample reader did not stop within 5s of qmassa exiting")


def run_qmassa_once():
    """Start qmassa, wait for it to exit, and return (returncode, seconds)."""
    # Remove whatever is at the path first (a stale FIFO from the previous
    # run, or a regular file left in the container's writable layer by an
    # older version), then make a fresh pipe: nothing is stored on disk.
    if os.path.lexists(STREAM_FILE):
        os.remove(STREAM_FILE)
    os.mkfifo(STREAM_FILE, 0o600)

    # -n -1 (default) runs indefinitely, writing one JSON line per sample to
    # the -t path until the process is killed. Each line is a full snapshot
    # of qmassa's state (a rolling window of ~40 samples per stat), and we
    # only ever use the newest line.
    proc = subprocess.Popen(
        [QMASSA_BIN, "-x", "-m", INTERVAL_MS, "-t", STREAM_FILE],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    started = time.monotonic()
    with lock:
        qstate["up"] = 1
    log(f"started qmassa (pid {proc.pid}, interval {INTERVAL_MS} ms)")

    pump = threading.Thread(target=pump_output, args=(proc,), daemon=True)
    pump.start()
    reader = threading.Thread(target=tail_fifo, daemon=True)
    reader.start()

    rc = proc.wait()
    lifetime = time.monotonic() - started
    with lock:
        qstate["up"] = 0
    pump.join(timeout=2)
    release_reader(reader)
    log(f"qmassa (pid {proc.pid}) {describe_exit(rc)} after {format_duration(lifetime)}")
    return rc, lifetime


def supervise_qmassa():
    fast_failures = 0
    while True:
        lifetime = 0.0
        try:
            _, lifetime = run_qmassa_once()
        except Exception:
            with lock:
                qstate["up"] = 0
            log("could not run qmassa:\n" + traceback.format_exc())

        fast_failures = fast_failures + 1 if lifetime < FAST_EXIT_SECONDS else 0
        delay = min(MAX_RESTART_DELAY, RESTART_DELAY * 2 ** max(fast_failures - 1, 0))
        with lock:
            qstate["restarts"] += 1
            n = qstate["restarts"]
        log(f"restart #{n} in {delay}s")
        time.sleep(delay)


class MetricsHandler(BaseHTTPRequestHandler):
    # Drop a client that connects and then says nothing instead of letting it
    # hold a thread forever.
    timeout = 10

    def do_GET(self):
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return

        with lock:
            devs = dict(latest["devs"])
            age = time.monotonic() - latest["sample_time"]
            health = {
                "qmassa_up": qstate["up"],
                "restarts": qstate["restarts"],
                "sample_age": age,
            }
        # A sample this old no longer describes the GPU. Withhold the GPU
        # series (the health series above stay) so Prometheus and Grafana
        # show a gap rather than a flat line of old values.
        if STALE_SECONDS > 0 and age > STALE_SECONDS:
            devs = {}

        body = render_metrics(devs, APP_VERSION, health).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # silence default per-request access logging


class MetricsServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A client that hangs up mid-response (or stalls until the handler
        # timeout) is the client's doing, not an exporter fault: no traceback.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


if __name__ == "__main__":
    threading.Thread(target=supervise_qmassa, daemon=True).start()
    MetricsServer(("0.0.0.0", PORT), MetricsHandler).serve_forever()
