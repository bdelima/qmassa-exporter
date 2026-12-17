# qmassa-exporter

A small Python bridge that tails [`qmassa`](https://github.com/ulissesf/qmassa)'s continuous JSON trace output and serves it as a Prometheus `/metrics` endpoint.

## Why this exists

`qmassa` reads real per-engine GPU utilization via DRM fdinfo, and — unlike `intel_gpu_top` — works on Intel's `xe` driver (Panther Lake and newer), not just `i915`. `qmassa` ships its own metrics daemon (`qmmd`), but that requires a newer Rust toolchain than most current distros package. This exporter avoids that dependency entirely: it runs `qmassa` itself in continuous JSON-trace mode, tails the output, and re-serves the latest sample as standard Prometheus text format — so it only needs Python.

## Metrics exposed

- `qmassa_gpu_engine_busy_percent{device="...",name="...",engine="..."}` — per-engine GPU busy percentage (e.g. `render`, `video`, `video-enhance`), straight from DRM fdinfo.
- `qmassa_gpu_power_watts{device="...",name="...",domain="gpu|package"}` — power draw in watts, the same two figures qmassa shows in its `POWER` column (GPU power / package power). `domain="gpu"` is the GPU itself; `domain="package"` is the larger package that contains it (the card, or the SoC for an iGPU). What a driver reports varies by hardware: for example, qmassa shows `0.0` for the package figure of an Arc A380 on `i915`, so that series reads a constant 0 while `domain="gpu"` carries the real number. A GPU whose driver reports no power at all gets no power series.
- `qmassa_gpu_temperature_celsius{device="...",name="...",sensor="..."}` — temperature in °C, one series per hwmon temperature sensor qmassa finds for the GPU. `sensor` is the sensor's label if it has one, otherwise its number (for example `1`); which sensors exist depends on the driver, and a GPU with none gets no temperature series.
- `qmassa_gpu_frequency_mhz{device="...",name="...",gt="...",kind="current|actual|min|max"}` — GPU clock in MHz for each GT (graphics tile; most GPUs have one, `gt="0"`). `current` is the clock the driver has requested, `actual` the clock the GPU is really running at, `min` and `max` the limits. Idle GPUs often show `actual` near 0.
- `qmassa_gpu_memory_used_bytes` and `qmassa_gpu_memory_total_bytes` `{device="...",name="...",type="vram|system"}` — memory in bytes. `type="vram"` is a discrete card's own memory; `type="system"` is the shared system memory the GPU can use. A type whose used and total are both 0 (an iGPU has no VRAM) is left out.
- `qmassa_gpu_client_cpu_percent{device="...",name="...",pid="...",comm="..."}` — per-process CPU percent for each active GPU client qmassa is tracking.

Every GPU qmassa reports is exported. `device` is the GPU's PCI address (for example `0000:03:00.0`) and `name` is the model string qmassa reads (for example `Intel Corporation DG2 [Arc A380]`), so a host with an iGPU and a discrete card gets separate series for each. A query that selects only on `engine` (or `pid`/`comm`) matches one series per GPU; add a `device` or `name` matcher to pick one. For example, the A380's GPU power in Grafana:

```promql
qmassa_gpu_power_watts{device="0000:03:00.0",domain="gpu"}
```

Exporter health (see [When qmassa stops](#when-qmassa-stops)):

- `qmassa_exporter_build_info{version="..."}` — always 1, version in the label.
- `qmassa_exporter_qmassa_up` — 1 while the qmassa child process is running, 0 while it is down or being restarted.
- `qmassa_exporter_qmassa_restarts_total` — how many times the exporter has restarted qmassa since the exporter started.
- `qmassa_exporter_last_sample_age_seconds` — seconds since the newest usable qmassa sample (counted from exporter start until the first sample arrives).

**Note:** like all fdinfo-based GPU accounting on the `xe` driver, these numbers have known reporting-accuracy issues relative to `i915` on some engines (see [Ubuntu/Launchpad #2119526](https://bugs.launchpad.net/ubuntu/+source/linux/+bug/2119526)) — trust relative/before-after comparisons on the same host more than absolute cross-driver comparisons.

## When qmassa stops

qmassa runs under a small supervisor inside the exporter:

- If qmassa exits, the exporter logs how it ended (exit status, or the signal that killed it, and how long it had been running), logs qmassa's own output, and starts it again after a short delay (5 s, doubling up to 60 s while it keeps failing quickly). Read it with `docker logs`.
- If the newest sample is older than `QMASSA_STALE_SECONDS`, the GPU series (`qmassa_gpu_*`) are left out of `/metrics` instead of repeating the last values, so Prometheus and Grafana show a gap rather than a flat line. The `qmassa_exporter_*` health series are always served.
- A client that disconnects mid-scrape no longer prints a traceback, and a client that connects and sends nothing is dropped after 10 s.

Useful alert expressions:

```promql
qmassa_exporter_last_sample_age_seconds > 60
increase(qmassa_exporter_qmassa_restarts_total[1h]) > 0
```

## Running it

```bash
docker run -d \
  --name qmassa-exporter \
  --restart unless-stopped \
  --pid host \
  --privileged \
  --device /dev/dri:/dev/dri \
  -p 9820:9820 \
  bdelima/qmassa-exporter:latest
```

`--pid host` is required if you want to see GPU clients running in *other* containers (e.g. Frigate's ffmpeg processes) — qmassa needs the host PID namespace to resolve them. `--privileged` is usually needed for fdinfo access to other containers' processes; try dropping it first and only add it back if you hit permission errors.

### Intel integrated GPUs: load the `msr` module for power

On an Intel iGPU, qmassa reads GPU and package power from the `power` perf PMU (`energy-gpu`, `energy-pkg`) and falls back to the CPU's RAPL MSRs when the PMU has no `energy-gpu`. Some CPUs are in that second group; for example, on a Core Ultra 7 356H (Panther Lake) the PMU offers only `energy-cores`, `energy-pkg`, `energy-psys` and `energy-ram`. There the power series only appear if the host has the `msr` module loaded, and Debian does not load it by default.

On the host:

```bash
sudo modprobe msr
echo msr | sudo tee /etc/modules-load.d/msr.conf   # keep it across reboots
```

Then restart the exporter container so qmassa detects it and the container sees `/dev/cpu/*/msr`. This was tested with `--privileged` (as in the examples above). If `qmassa_gpu_power_watts` is missing for an iGPU, check `/sys/bus/event_source/devices/power/events/` for `energy-gpu`; without it, the MSR path is the only one. A discrete card's power comes from its own hwmon sensors and does not need this.

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `EXPORTER_PORT` | `9820` | Port the `/metrics` HTTP server listens on |
| `QMASSA_INTERVAL_MS` | `1000` | Sampling interval passed to `qmassa -m` |
| `QMASSA_STALE_SECONDS` | `max(30, 6 × interval)` | Age after which the GPU series are left out of `/metrics`. `0` turns this off (always serve the last values) |

### docker-compose

See [`docker-compose.example.yml`](docker-compose.example.yml) for a minimal Prometheus-scrapeable setup.

## Building locally

```bash
docker build -t qmassa-exporter .
```

## Versioning / releases

This repo publishes to Docker Hub as [`bdelima/qmassa-exporter`](https://hub.docker.com/r/bdelima/qmassa-exporter) (`linux/amd64` only) automatically whenever the `VERSION` file is bumped on a push to `main` — see `.github/workflows/docker-publish.yml`.
