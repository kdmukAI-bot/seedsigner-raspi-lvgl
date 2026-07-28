#!/usr/bin/env python3
"""RASPI camera-pipeline benchmark harness (Phase 2) — dev-side sampler.

Drives the native scan (or entropy) engine through ONE sustained session and samples the
debug counters over fixed windows, so the QR-scan / camera-FPS / entropy-preview benchmark
(docs/qr-scan-camera-perf-benchmark-todo.md) can compare the dev pipeline against the v0.8.7
baseline. This is the dev arm only; the v0.8.7 side is instrumented separately at that tag.

RUN ON A CAMERA-EQUIPPED #114 dev Pi, against the INSTRUMENTED .so. The app owns the
display/GPIO/camera, so stop it first, then run this as the sole camera client:

    seedsigner stop
    cd /mnt/data/seedsigner/src && python3 -u pi_scan_bench.py            # scan, run until Ctrl+C
    cd /mnt/data/seedsigner/src && python3 -u pi_scan_bench.py scan 30    # scan, 30s window
    cd /mnt/data/seedsigner/src && python3 -u pi_scan_bench.py entropy 30 # entropy preview FPS
    # ... then AIM the camera at an (ideally animated-UR) QR and watch the per-second lines.
    seedsigner start                                                      # restore the app after

DISPLAY RESOLUTION (240x240 default; SeedSigner+ is 320x240)
-----------------------------------------------------------
ST7789 resolution is not runtime-detectable, so the panel size is passed in, not sensed.
The default is the square Pi Zero panel (240x240). On the SeedSigner+ (320x240) export the
panel size first, or lvgl_init mis-sizes the display:

    BENCH_HOR=320 BENCH_VER=240 python3 -u pi_scan_bench.py scan 30   # SeedSigner+ (.96)

WHAT TO EXPECT
--------------
- The ST7789 shows the live camera preview — use it to aim at the QR.
- A per-second line. For SCAN:
    disp=<display FPS>  cap=<capture FPS>  dec/s=<zbar passes/s>  hit/s=<decodes/s>
    ratio=<hits/attempts>  ok=<mean±stddev us> [min..max]  prep=<mean us>  ur=<mean us>
  `disp`/`cap` are aim-independent (flow whether or not a QR is in view). `ok` (successful
  zbar decode time) is the headline decode metric and is aim-INVARIANT — a tight stddev is the
  evidence it isn't aim-confounded. `hit/s` and `ratio` are aim-dependent context.
- For ENTROPY: only `disp=<display FPS>` (the entropy metric is display-FPS-only by design).
- A final summary with the cumulative decode-time distribution.

BC-UR REASSEMBLY (`ur=`)
------------------------
Decoding a QR symbol is not the whole job — the payloads still have to be reassembled into a
message. That runs here through the native cUR (`uUR`) module, the same one the app uses, and
it is in the loop on purpose: the v0.8.7 baseline does the Python equivalent inside
`DecodeQR.add_image`, so leaving it out makes the two builds' decode RATES measure different
amounts of work. (`ok=` is unaffected either way — it times only the zbar call.)

    BENCH_UR=0 python3 -u pi_scan_bench.py scan 30   # skip reassembly

Run the same workload with it on and off; the difference is cUR's own cost.

The consumer round runs at the app's own cadence — `scan_consumer.run_scan`'s
`poll_interval_ms=20`, which the Pi runner does not override — not at a cadence chosen
here. `BENCH_POLL_MS` overrides it for experiments; changing it changes how much GIL
pressure the Python side puts on the native decode worker, so a run at a different value
is not comparable to the shipping loop.

MONITORING
----------
Run over SSH with `python3 -u` (unbuffered) so the lines stream live. Watch two things at once:
the SSH terminal (the numbers) and the device screen (to keep the QR framed). Several short runs
beat one long run on the fanless Zero; report mean + spread, not a single number.
"""
from __future__ import annotations

import math
import os
import sys
import time
from pathlib import Path

# Resolve `import seedsigner_lvgl_screens` whether run from the repo (tests/ -> ../src) or from
# the on-device app dir (the .so sits next to this script when deployed into src/).
_here = Path(__file__).resolve().parent
for _p in (_here, _here.parent / "src"):
    _sp = str(_p)
    if _sp not in sys.path:
        sys.path.insert(0, _sp)

import seedsigner_lvgl_screens as lv  # noqa: E402

# Panel size — 240x240 by default (square Pi Zero), overridable for the 320x240 SeedSigner+.
# ST7789 resolution is not runtime-detectable, so it is passed in, not sensed.
HOR = int(os.environ.get("BENCH_HOR", "240"))
VER = int(os.environ.get("BENCH_VER", "240"))

# BC-UR reassembly stage. The scan engine decodes QR symbols and hands the payloads up;
# turning them back into a message is the consumer's job, done here by the native cUR
# (`uUR`) module — the same module the app uses. It belongs in the loop because the
# v0.8.7 baseline carries its Python equivalent inside `DecodeQR.add_image`, so without
# it the two builds are not doing the same work and the decode RATE is not comparable.
#
#   BENCH_UR=0  skip it — the difference between a UR=on and a UR=off run over the same
#               workload is cUR's own cost.
BENCH_UR = os.environ.get("BENCH_UR", "1") != "0"

# Poll cadence. NOT a free choice: this is the app's own value. `scan_consumer.run_scan`
# declares `poll_interval_ms=20` and the Pi runner (`lvgl_screen_runner.run_camera_scan`)
# calls it without overriding, so 20 ms is what ships. The shipping loop is
# drain-to-empty -> read_status -> sleep(20); there is no pump in it, because the
# background pump thread owns rendering. Matching the cadence matters because the
# consumer's round is where the Python-side work (reassembly) competes for the GIL with
# the native decode worker.
BENCH_POLL_MS = int(os.environ.get("BENCH_POLL_MS", "20"))

try:
    import uUR  # noqa: E402
except ImportError:
    uUR = None


def _mean_stddev_us(n: int, sum_ns: int, sumsq_us2: int) -> tuple[float, float]:
    """Mean and stddev in microseconds for one timing bucket. sum is ns (accurate, incl.
    sub-us); sumsq is us^2 (overflow-safe). var = E[x^2] - E[x]^2, clamped at 0 (the us^2
    truncation can push a very tight bucket slightly negative)."""
    if n == 0:
        return 0.0, 0.0
    mean_us = sum_ns / n / 1000.0
    var_us2 = sumsq_us2 / n - mean_us * mean_us
    return mean_us, math.sqrt(var_us2) if var_us2 > 0.0 else 0.0


class URStage:
    """Feeds decoded payloads into a native cUR decoder and times the work.

    Mirrors what the app does with a scanned payload, and what v0.8.7's decode loop does
    inline: hand each UR part to a fountain decoder until the message reassembles. On
    completion the decoder is replaced so a finished payload does not end the measurement
    window part-way through — the same reason the v0.8.7 harness resets its decoder.

    Payloads that are not UR (a SeedQR, an address, plain text) are counted and skipped:
    the app routes those to a different decoder, so timing them here would not correspond
    to anything.
    """

    def __init__(self, enabled: bool):
        self.enabled = bool(enabled) and uUR is not None
        self.available = uUR is not None
        self.n = 0            # UR parts fed
        self.skipped = 0      # payloads that were not UR
        self.completions = 0  # messages fully reassembled
        self.errors = 0    # transient rejects (decoder kept)
        self.terminal = 0  # terminal states that forced a fresh decoder
        self.sum_ns = 0
        self.sumsq_us2 = 0.0
        self.min_ns = 0
        self.max_ns = 0
        self._dec = uUR.URDecoder() if self.enabled else None

    def feed(self, payload: bytes) -> None:
        if not self.enabled:
            return
        try:
            part = payload.decode("utf-8")
        except UnicodeDecodeError:
            self.skipped += 1
            return
        if not part[:3].lower() == "ur:":
            self.skipped += 1
            return

        t0 = time.perf_counter_ns()
        try:
            state = self._dec.receive_part(part)
        except Exception:
            self.errors += 1
            return
        finally:
            dt = time.perf_counter_ns() - t0
            self.n += 1
            self.sum_ns += dt
            us = dt / 1000.0
            self.sumsq_us2 += us * us
            if self.n == 1:
                self.min_ns = self.max_ns = dt
            else:
                self.min_ns = min(self.min_ns, dt)
                self.max_ns = max(self.max_ns, dt)

        # State handling follows cUR's contract (sources/cUR/src/ur_decoder.h): failures are
        # RETURNED, not raised, and exactly three states are TERMINAL -- OK, NO_RESULT and
        # ERROR_INVALID_CHECKSUM. A terminal decoder returns that state forever without
        # processing anything else, so it has to be replaced or the stage quietly stops
        # doing the work it exists to measure. Every other error is TRANSIENT: the bad part
        # was rejected and the accumulated fountain progress is intact, so replacing the
        # decoder there would throw away a partly-received message on one misread frame --
        # and stray frames are normal during a scan.
        if state == uUR.DECODER_OK:
            self.completions += 1
            self._dec = uUR.URDecoder()
        elif state in (uUR.DECODER_NO_RESULT, uUR.DECODER_ERR_INVALID_CHECKSUM):
            self.terminal += 1
            self._dec = uUR.URDecoder()
        elif state != uUR.DECODER_PROCESSING:
            self.errors += 1  # transient — keep feeding this decoder

    def mean_stddev_us(self) -> tuple[float, float]:
        return _mean_stddev_us(self.n, self.sum_ns, self.sumsq_us2)

    def label(self) -> str:
        if not self.available:
            return "ur=n/a(uUR not built)"
        if not self.enabled:
            return "ur=off"
        mean, _ = self.mean_stddev_us()
        return f"ur={mean:6.1f}us(n={self.n})"


def _poll_round(scanner, ur: URStage) -> None:
    """One round of the shipping consumer loop.

    Mirrors `scan_consumer.run_scan`: drain the UI event queue (what the Pi's
    `should_continue` does), drain the NEW ring to empty and reassemble each payload,
    then take the coalesced status read. The caller supplies the trailing sleep.

    Not mirrored: the `report()` / `segment_event()` calls that drive the overlay. Those
    would change what the display path does, and the display rate is one of the things
    being measured here.
    """
    while lv.poll_for_result() is not None:
        pass
    while True:
        payload = scanner.poll_new()
        if payload is None:
            break
        ur.feed(payload)
    try:
        scanner.read_status()
    except Exception:
        pass


def _init() -> None:
    print(f"[bench] init LVGL + native ST7789 {HOR}x{VER} (spawns the background pump thread)...")
    lv.lvgl_init(hor_res=HOR, ver_res=VER)
    lv.native_display_init()
    lv.set_flush_mode("native")
    lv.set_screensaver_timeout(0)  # keep the saver out of the way during the run
    lv.clear_result_queue()


def _teardown() -> None:
    for fn in (lambda: lv.camera_scanner.stop(),
               lambda: lv.camera_entropy.stop(),
               lv.native_display_shutdown,
               lv.lvgl_shutdown):
        try:
            fn()
        except Exception:
            pass


def run_scan(seconds: float | None) -> int:
    scanner = lv.camera_scanner
    scanner.start(instructions_text="bench")
    print("[bench] scan started — AIM at a QR. Ctrl+C to stop." +
          (f" (auto-stop in {seconds:.0f}s)" if seconds else ""))

    ur = URStage(BENCH_UR)
    if BENCH_UR and not ur.available:
        print("[bench] WARNING: uUR not importable — running WITHOUT the BC-UR stage, so "
              "the decode rate is not comparable to the v0.8.7 baseline.")

    t0 = time.monotonic()
    prev_t = t0
    prev_in = prev_pub = prev_att = prev_hit = 0

    try:
        while True:
            # Run the consumer's own round at the app's cadence for a second, then
            # sample. Batching a second's worth of payloads into one burst would
            # concentrate the GIL contention instead of interleaving it with the native
            # decode worker the way the shipping loop does.
            deadline = prev_t + 1.0
            while time.monotonic() < deadline:
                _poll_round(scanner, ur)
                time.sleep(BENCH_POLL_MS / 1000.0)

            now = time.monotonic()
            dt = now - prev_t

            fin, _fconv, fpub = scanner._debug_stats()
            att, hit = scanner._debug_decode_stats()
            tm = scanner._debug_decode_timing()

            disp = (fpub - prev_pub) / dt
            cap = (fin - prev_in) / dt
            decs = (att - prev_att) / dt
            hits = (hit - prev_hit) / dt
            ratio = (hit / att) if att else 0.0
            ok_mean, ok_std = _mean_stddev_us(tm["ok_n"], tm["ok_sum_ns"], tm["ok_sumsq_us2"])
            ok_min = tm["ok_min_ns"] / 1000.0
            ok_max = tm["ok_max_ns"] / 1000.0
            prep_mean, _ = _mean_stddev_us(tm["prep_n"], tm["prep_sum_ns"], tm["prep_sumsq_us2"])

            print(f"[{now - t0:5.0f}s] disp={disp:5.1f} cap={cap:5.1f} dec/s={decs:5.1f} "
                  f"hit/s={hits:5.1f} ratio={ratio:4.2f} "
                  f"ok={ok_mean:7.1f}±{ok_std:6.1f}us [{ok_min:6.1f}..{ok_max:7.1f}] "
                  f"prep={prep_mean:5.1f}us {ur.label()}  (ok_n={tm['ok_n']})")

            prev_t, prev_in, prev_pub, prev_att, prev_hit = now, fin, fpub, att, hit

            if seconds and (now - t0) >= seconds:
                break
    except KeyboardInterrupt:
        print("\n[bench] interrupted.")

    fin, fconv, fpub = scanner._debug_stats()
    att, hit = scanner._debug_decode_stats()
    tm = scanner._debug_decode_timing()
    scanner.stop()
    dt = max(time.monotonic() - t0, 1e-6)
    ok_mean, ok_std = _mean_stddev_us(tm["ok_n"], tm["ok_sum_ns"], tm["ok_sumsq_us2"])
    no_mean, no_std = _mean_stddev_us(tm["no_n"], tm["no_sum_ns"], tm["no_sumsq_us2"])
    prep_mean, prep_std = _mean_stddev_us(tm["prep_n"], tm["prep_sum_ns"], tm["prep_sumsq_us2"])
    print("\n===== SCAN SUMMARY =====")
    print(f"window            : {dt:.1f}s")
    print(f"display FPS (avg)  : {fpub / dt:.2f}   (published {fpub})")
    print(f"capture FPS (avg)  : {fin / dt:.2f}   (in {fin}, conv {fconv})")
    print(f"decode rate (avg)  : {att / dt:.2f}/s attempts, {hit / dt:.2f}/s hits")
    print(f"success ratio      : {(hit / att) if att else 0.0:.3f}   ({hit}/{att})")
    print(f"decode OK   (n={tm['ok_n']:>5}): {ok_mean:.1f}±{ok_std:.1f}us "
          f"[{tm['ok_min_ns'] / 1000.0:.1f}..{tm['ok_max_ns'] / 1000.0:.1f}]")
    print(f"decode no-data (n={tm['no_n']:>5}): {no_mean:.1f}±{no_std:.1f}us")
    print(f"pre-process (n={tm['prep_n']:>5}): {prep_mean:.1f}±{prep_std:.1f}us "
          f"[{tm['prep_min_ns'] / 1000.0:.1f}..{tm['prep_max_ns'] / 1000.0:.1f}]")

    if not ur.available:
        print("BC-UR stage      : uUR NOT BUILT — decode rate NOT comparable to v0.8.7")
    elif not ur.enabled:
        print("BC-UR stage      : OFF (BENCH_UR=0) — decode rate NOT comparable to v0.8.7")
    else:
        ur_mean, ur_std = ur.mean_stddev_us()
        print(f"BC-UR part  (n={ur.n:>5}): {ur_mean:.1f}±{ur_std:.1f}us "
              f"[{ur.min_ns / 1000.0:.1f}..{ur.max_ns / 1000.0:.1f}]")
        print(f"BC-UR totals     : {ur.completions} message(s) reassembled, "
              f"{ur.sum_ns / 1e6:.1f}ms of the {dt:.1f}s window "
              f"({100.0 * ur.sum_ns / 1e9 / dt:.2f}% of wall clock)"
              + (f", {ur.skipped} non-UR payload(s)" if ur.skipped else "")
              + (f", {ur.errors} rejected part(s)" if ur.errors else "")
              + (f", {ur.terminal} terminal reset(s)" if ur.terminal else ""))

    if tm["ok_n"] == 0:
        print("WARNING: 0 successful decodes — no QR was ever read (aim/focus/lighting?).")
    return 0


def run_entropy(seconds: float | None) -> int:
    ent = lv.camera_entropy
    ent.start()
    print("[bench] entropy preview started — display FPS only. Ctrl+C to stop." +
          (f" (auto-stop in {seconds:.0f}s)" if seconds else ""))

    t0 = time.monotonic()
    prev_t, prev_pub = t0, 0
    try:
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            pub = ent._debug_display_frames()
            disp = (pub - prev_pub) / (now - prev_t)
            print(f"[{now - t0:5.0f}s] disp={disp:5.1f}   (pub={pub})")
            prev_t, prev_pub = now, pub
            while lv.poll_for_result() is not None:
                pass
            if seconds and (now - t0) >= seconds:
                break
    except KeyboardInterrupt:
        print("\n[bench] interrupted.")

    pub = ent._debug_display_frames()
    ent.stop()
    dt = max(time.monotonic() - t0, 1e-6)
    print("\n===== ENTROPY SUMMARY =====")
    print(f"window            : {dt:.1f}s")
    print(f"display FPS (avg)  : {pub / dt:.2f}   (published {pub})")
    return 0


def main() -> int:
    mode = "scan"
    seconds: float | None = None
    args = sys.argv[1:]
    if args and args[0] in ("scan", "entropy"):
        mode = args.pop(0)
    if args:
        try:
            seconds = float(args[0])
        except ValueError:
            print(f"[bench] bad seconds {args[0]!r}; running until Ctrl+C")

    _init()
    return run_entropy(seconds) if mode == "entropy" else run_scan(seconds)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        _teardown()
