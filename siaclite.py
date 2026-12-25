#!/usr/bin/env python3
"""
SIAC-lite: minimal demonstrator for the SIAC container concept.
Synthesizer-Included Audio Container.

Run:  python siaclite.py
Deps: numpy  (pip install numpy)
Opt:  soundfile (pip install soundfile)  -> for FLAC comparison
"""

import sys
try:
    import numpy as np
except ImportError:
    print("ERROR: numpy is required.  Install with: pip install numpy")
    sys.exit(1)

import json, hashlib, wave, time, zipfile, math, shutil
from pathlib import Path

SR = 44100
VERSION = "0.1-demo"
OUT_DIR = Path("siac_lite_out")

# SYNTH  (in a real SIAC this would be a WASM module)

def adsr_env(n, sr, a, d, s, r):
    env = np.zeros(n, dtype=np.float64)
    ai = min(int(a * sr), n)
    ri = min(int(r * sr), n - ai)
    if ai > 0:
        env[:ai] = np.linspace(0, 1, ai, endpoint=False)
    if ri > 0:
        env[n - ri:] = np.linspace(s, 0, ri)
    mid = n - ai - ri
    if mid > 0:
        env[ai:ai + mid] = s
    return env


def render_synth(events, params, seed, sr=SR, mix_files=None):
    """Render events to float32 audio.

    events: list of [t0_s, dur_s, pitch_midi, velocity_0_127]
    params: dict  (osc, gain, attack, decay, sustain, release)
    seed:   int   (affects phase + micro-detuning)
    """
    rng = np.random.default_rng(int(seed))
    osc = params.get("osc", "sine")
    gain = params.get("gain", 0.3)
    attack = params.get("attack", 0.005)
    decay = params.get("decay", 0.05)
    sustain = params.get("sustain", 0.7)
    release = params.get("release", 0.1)

    if not events:
        return np.zeros(sr, dtype=np.float32)

    total = max(e[0] + e[1] for e in events) + 0.5
    n = int(total * sr)
    buf = np.zeros(n, dtype=np.float64)

    for ev in events:
        t0, dur, pitch, vel = ev[0], ev[1], ev[2], ev[3]
        freq = 440.0 * 2.0 ** ((pitch - 69) / 12.0)
        freq *= 2.0 ** (rng.uniform(-0.005, 0.005) / 12.0)  # <=0.5 cent
        i0 = int(t0 * sr)
        i1 = min(int((t0 + dur) * sr), n)
        seg = i1 - i0
        if seg <= 0:
            continue
        t = np.arange(seg) / sr
        phase = rng.uniform(0, 2 * math.pi)
        ph = 2 * math.pi * freq * t + phase

        if osc == "sine":
            w = np.sin(ph)
        elif osc == "saw":
            w = 2.0 * ((ph / (2 * math.pi)) % 1.0) - 1.0
        elif osc == "square":
            w = np.sign(np.sin(ph))
        elif osc == "tri":
            w = 2.0 * np.abs(2.0 * ((ph / (2 * math.pi)) % 1.0) - 1.0) - 1.0
        else:
            w = np.sin(ph)

        env = adsr_env(seg, sr, attack, decay, sustain, release)
        buf[i0:i1] += w * env * (vel / 127.0) * gain

    if mix_files:
        for f in mix_files:
            try:
                with wave.open(str(f), "rb") as wf:
                    nf = wf.getnframes()
                    data = wf.readframes(nf)
                    arr = np.frombuffer(data, dtype=np.int16).astype(np.float64) / 32768.0
                    if len(arr) > len(buf):
                        buf = np.concatenate([buf, np.zeros(len(arr) - len(buf))])
                    buf[:len(arr)] += arr
            except Exception as e:
                print(f"  WARN: could not mix {f}: {e}")

    return buf.astype(np.float32)

# DEMO EVENTS

def demo_events_simple():
    notes = [60, 62, 64, 65, 67, 69, 71, 72]
    ev = [[i * 0.5, 0.45, p, 90] for i, p in enumerate(notes)]
    ev.append([0.0, 2.0, 48, 70])
    ev.append([2.0, 2.0, 55, 70])
    return ev


def demo_events_poly():
    chords = [
        (0.0, 1.0, [60, 64, 67]),
        (1.0, 1.0, [62, 65, 69]),
        (2.0, 1.0, [64, 67, 71]),
        (3.0, 1.0, [65, 69, 72]),
    ]
    return [[t, d, p, 80] for (t, d, ps) in chords for p in ps]


def demo_events_dense():
    ev = []
    for i in range(16):
        for j in range(3):
            ev.append([i * 0.2 + j * 0.05, 0.15, 48 + (i + j) % 24, 70])
    return ev

# AUDIO I/O

def write_wav(path, samples, sr=SR):
    x = np.asarray(samples)
    if x.dtype != np.int16:
        x = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(x.tobytes())


def make_reserve_noise(path, duration_s, sr=SR):
    rng = np.random.default_rng(123)
    noise = (rng.standard_normal(int(duration_s * sr)) * 0.1).astype(np.float32)
    write_wav(path, noise)


def sha256_array(arr):
    return hashlib.sha256(np.asarray(arr, dtype=np.float32).tobytes()).hexdigest()

# SIAC CONTAINER (ZIP-based, 5 sections + integrity)

SYNTH_STUB = (
    "# SIAC-lite demo synth stub\n"
    "# In a full SIAC this would be a WASM bytecode module.\n"
    "VERSION = '0.1-demo'\n"
)


def pack_siac(path, events, params, seed, synth_stub=None, reserve_files=None):
    reserve_files = reserve_files or []
    sections = {}

    header = {
        "magic": "SIAC",
        "version": VERSION,
        "seed": int(seed),
        "format_note": (
            "Demo: events as JSON, synth as Python stub. "
            "Full SIAC: MIDI 2.0/UMP events, WASM synth, binary sections."
        ),
        "toc": {
            "synth": "synth/synth.py",
            "midi": "midi/events.json",
            "params": "params.json",
            "reserve": [f"reserve/{Path(f).name}" for f in reserve_files],
            "integrity": "integrity.sha256",
        },
    }
    sections["header.json"] = json.dumps(header, indent=2).encode()
    sections["synth/synth.py"] = (synth_stub or SYNTH_STUB).encode()
    sections["midi/events.json"] = json.dumps(events).encode()
    sections["params.json"] = json.dumps(params, indent=2).encode()
    for f in reserve_files:
        sections[f"reserve/{Path(f).name}"] = Path(f).read_bytes()

    hashes = {n: hashlib.sha256(b).hexdigest() for n, b in sections.items()}
    sections["integrity.sha256"] = json.dumps(hashes, indent=2).encode()

    with zipfile.ZipFile(str(path), "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in sections.items():
            z.writestr(n, b)
    return path


def unpack_siac(path):
    out = OUT_DIR / (Path(path).stem + "_unpacked")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    with zipfile.ZipFile(str(path), "r") as z:
        z.extractall(out)
    return out

# DEMO COMPOSITIONS

def get_demo_compositions():
    OUT_DIR.mkdir(exist_ok=True)
    reserve = OUT_DIR / "reserve_sample.wav"
    if not reserve.exists():
        make_reserve_noise(reserve, 10.0)

    return {
        "melody": {
            "events": demo_events_simple(),
            "params": {"osc": "sine", "gain": 0.3, "attack": 0.01, "release": 0.1},
            "seed": 42, "reserve": [],
        },
        "chords": {
            "events": demo_events_poly(),
            "params": {"osc": "saw", "gain": 0.25, "attack": 0.005, "release": 0.15},
            "seed": 42, "reserve": [],
        },
        "dense": {
            "events": demo_events_dense(),
            "params": {"osc": "square", "gain": 0.2, "attack": 0.001, "release": 0.05},
            "seed": 42, "reserve": [],
        },
        "chords_reserve": {
            "events": demo_events_poly(),
            "params": {"osc": "saw", "gain": 0.25},
            "seed": 42, "reserve": [str(reserve)],
        },
    }

# RESULTS HELPER

def save_results(test_name, results):
    OUT_DIR.mkdir(exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    path = OUT_DIR / f"results_{test_name}_{ts}.json"
    with open(path, "w") as f:
        json.dump({"test": test_name, "timestamp": ts, "results": results},
                  f, indent=2, default=str)
    print(f"\n  Results saved -> {path}")

# TESTS

def test_pack():
    print("\n" + "=" * 68)
    print("TEST 1: PACK DEMO COMPOSITIONS  (.siac = ZIP-based container)")
    print("=" * 68)
    print("What: builds .siac files, shows container structure and sizes.")
    print("Each .siac has: header.json, synth/synth.py, midi/events.json,")
    print("params.json, optional reserve/, integrity.sha256.")
    print("-" * 68)

    comps = get_demo_compositions()
    results = []
    for name, comp in comps.items():
        p = OUT_DIR / f"{name}.siac"
        pack_siac(p, comp["events"], comp["params"], comp["seed"],
                  reserve_files=comp["reserve"])
        size = p.stat().st_size
        with zipfile.ZipFile(str(p), "r") as z:
            entries = z.namelist()
        print(f"\n  [{name}]  ->  {p}  ({size} bytes)")
        for e in entries:
            print(f"      {e}")
        results.append({"name": name, "path": str(p), "size": size,
                        "entries": entries})

    print("\nDone. Files in:", OUT_DIR.absolute())
    save_results("pack", results)
    return results


def test_size():
    print("\n" + "=" * 68)
    print("TEST 2: SIZE COMPARISON  (SIAC  vs  WAV  vs  FLAC)")
    print("=" * 68)
    print("What: packs .siac, renders audio, compares file sizes.")
    print("S/W = SIAC/WAV ratio.  < 1.0  means SIAC is smaller.")
    print("Pure-synth compositions -> SIAC is typically 100x+ smaller.")
    print("With reserve audio -> SIAC approaches WAV size (reserve dominates).")
    print("FLAC needs soundfile; if missing, it is skipped.")
    print("-" * 68)

    try:
        import soundfile as sf
        has_flac = True
    except ImportError:
        has_flac = False
        print("  (soundfile not installed -> FLAC column skipped)")
        print("  Install:  pip install soundfile")

    comps = get_demo_compositions()
    results = []

    for name, comp in comps.items():
        p = OUT_DIR / f"{name}.siac"
        pack_siac(p, comp["events"], comp["params"], comp["seed"],
                  reserve_files=comp["reserve"])
        siac_size = p.stat().st_size

        audio = render_synth(comp["events"], comp["params"], comp["seed"],
                             mix_files=comp["reserve"])
        wav_path = OUT_DIR / f"{name}.wav"
        write_wav(wav_path, audio)
        wav_size = wav_path.stat().st_size

        flac_size = None
        if has_flac:
            flac_path = OUT_DIR / f"{name}.flac"
            sf.write(str(flac_path), np.clip(audio, -1, 1), SR, format="FLAC")
            flac_size = flac_path.stat().st_size

        results.append({
            "name": name,
            "duration_s": round(len(audio) / SR, 2),
            "siac": siac_size,
            "wav": wav_size,
            "flac": flac_size,
            "siac_vs_wav": round(siac_size / wav_size, 4) if wav_size else None,
            "siac_vs_flac": round(siac_size / flac_size, 4) if flac_size else None,
        })

    print("\n  " + "-" * 64)
    print(f"  {'Comp':<16} {'Dur_s':>7} {'SIAC_B':>9} {'WAV_B':>9} "
          f"{'FLAC_B':>9} {'S/W':>7}")
    for r in results:
        flac = str(r["flac"]) if r["flac"] else "n/a"
        sw = f"{r['siac_vs_wav']:.3f}" if r["siac_vs_wav"] else "n/a"
        print(f"  {r['name']:<16} {r['duration_s']:>7.2f} "
              f"{r['siac']:>9} {r['wav']:>9} {flac:>9} {sw:>7}")

    print("\n  Interpretation:")
    print("  - melody/chords/dense (pure synth): SIAC much smaller than WAV.")
    print("  - chords_reserve (10s noise in reserve/): SIAC ~ WAV, because")
    print("    reserve dominates both. In real SIAC the reserve would be FLAC.")
    print("  - In a full SIAC with WASM synth (~100KB-1MB) ratios would shift.")
    save_results("size", results)
    return results


def test_reproducibility():
    print("\n" + "=" * 68)
    print("TEST 3: REPRODUCIBILITY  (same seed -> same output)")
    print("=" * 68)
    print("What: renders twice with the same seed, compares SHA-256 hashes.")
    print("Also tests pack -> unpack -> render roundtrip.")
    print("Expected: all hashes match.")
    print("Note: this is one Python runtime on one machine. Cross-platform")
    print("identity (different CPU/OS/browser) needs the full spec + WASM rules")
    print("and is NOT tested here.")
    print("-" * 68)

    events = demo_events_poly()
    params = {"osc": "saw", "gain": 0.25, "attack": 0.005, "release": 0.15}
    seed = 42

    a1 = render_synth(events, params, seed)
    a2 = render_synth(events, params, seed)
    h1, h2 = sha256_array(a1), sha256_array(a2)
    print(f"\n  Render 1 SHA-256 : {h1}")
    print(f"  Render 2 SHA-256 : {h2}")
    same = h1 == h2
    print(f"  Match            : {same}")

    # roundtrip
    p = OUT_DIR / "repro_test.siac"
    pack_siac(p, events, params, seed)
    up = unpack_siac(p)
    with open(up / "midi" / "events.json") as f:
        events2 = json.load(f)
    with open(up / "params.json") as f:
        params2 = json.load(f)
    with open(up / "header.json") as f:
        header2 = json.load(f)
    seed2 = header2["seed"]

    a3 = render_synth(events2, params2, seed2)
    h3 = sha256_array(a3)
    print(f"\n  After pack/unpack SHA-256 : {h3}")
    rt_same = h3 == h1
    print(f"  Roundtrip match           : {rt_same}")

    results = {"hash1": h1, "hash2": h2, "same": same,
               "roundtrip_hash": h3, "roundtrip_same": rt_same}
    save_results("reproducibility", results)
    return results


def test_seed_variation():
    print("\n" + "=" * 68)
    print("TEST 4: SEED VARIATION  (different seeds -> different output)")
    print("=" * 68)
    print("What: renders the same composition with different seeds.")
    print("The seed controls oscillator phase and micro-detuning (<=0.5 cent).")
    print("Expected: different hashes, small measurable RMS differences.")
    print("-" * 68)

    events = demo_events_poly()
    params = {"osc": "saw", "gain": 0.25, "attack": 0.005, "release": 0.15}
    seeds = [42, 43, 999]

    renders, hashes = {}, {}
    for s in seeds:
        a = render_synth(events, params, s)
        renders[s] = a
        hashes[s] = sha256_array(a)

    print("\n  Hashes:")
    for s in seeds:
        print(f"    seed {s:>4} : {hashes[s][:24]}...")

    print("\n  Pairwise RMS difference:")
    for i, s1 in enumerate(seeds):
        for s2 in seeds[i + 1:]:
            n = min(len(renders[s1]), len(renders[s2]))
            diff = renders[s1][:n] - renders[s2][:n]
            rms = float(np.sqrt(np.mean(diff ** 2)))
            print(f"    seed {s1} vs {s2} : RMS = {rms:.6f}")

    all_differ = len(set(hashes.values())) == len(seeds)
    print(f"\n  All seeds produce different output: {all_differ}")

    results = {"hashes": hashes, "all_differ": all_differ}
    save_results("seed_variation", results)
    return results


def test_performance():
    print("\n" + "=" * 68)
    print("TEST 5: PERFORMANCE  (render time vs polyphony)")
    print("=" * 68)
    print("What: measures render time for increasing polyphony.")
    print("RTF = real-time factor = render_time / audio_duration.")
    print("RTF < 1.0 means faster than real-time.")
    print("This is pure Python+numpy. Real WASM in AudioWorklet is much faster;")
    print("these numbers are a demo baseline only.")
    print("-" * 68)

    results = []
    for voices in [1, 4, 16, 32]:
        events = []
        for v in range(voices):
            events.append([0.0, 1.0, 48 + v % 24, 80])
            events.append([1.0, 1.0, 48 + v % 24, 80])
        t0 = time.perf_counter()
        audio = render_synth(events, {"osc": "sine", "gain": 0.2}, 42)
        dt = time.perf_counter() - t0
        dur = len(audio) / SR
        rtf = dt / dur if dur else float("inf")
        results.append({
            "voices": voices, "events": len(events),
            "render_s": round(dt, 4), "audio_s": round(dur, 2),
            "rtf": round(rtf, 3),
        })

    print("\n  " + "-" * 64)
    print(f"  {'Voices':<8} {'Events':>8} {'Render_s':>12} "
          f"{'Audio_s':>10} {'RTF':>8}")
    for r in results:
        print(f"  {r['voices']:<8} {r['events']:>8} "
              f"{r['render_s']:>12.4f} {r['audio_s']:>10.2f} "
              f"{r['rtf']:>8.3f}")

    save_results("performance", results)
    return results


def run_all():
    test_pack()
    test_size()
    test_reproducibility()
    test_seed_variation()
    test_performance()
    print("\n" + "=" * 68)
    print("ALL TESTS DONE.  Results in:", OUT_DIR.absolute())
    print("=" * 68)

# HELP / MENU

def show_help():
    print("""
=== SIAC-lite HELP ===

SIAC = Synthesizer-Included Audio Container (concept demo)

Container sections (ZIP-based, demo):
  header.json       magic, version, seed, TOC
  synth/synth.py    stand-in for WASM  (real SIAC: bytecode)
  midi/events.json  musical events     (real SIAC: MIDI 2.0/UMP)
  params.json       synth parameters
  reserve/          pre-recorded audio (real SIAC: lossless)
  integrity.sha256  SHA-256 of all sections

Tests:
  1. Pack   -- build .siac files, show container structure
  2. Size   -- SIAC vs WAV vs FLAC, with/without reserve
  3. Repro  -- same seed twice  -> same SHA-256?
  4. Seed   -- different seeds  -> different output?
  5. Perf   -- render time vs polyphony (RTF)

All output:  ./siac_lite_out/
Result JSON: ./siac_lite_out/results_<test>_<ts>.json

Requirements:  Python 3.8+, numpy  (optional: soundfile for FLAC)

Limitations of this demo (state them in the paper):
  - synth is Python, not WASM
  - single machine / single runtime: reproducibility is per-machine
  - MIDI is JSON events, not MIDI 2.0/UMP bytes
  - no security / sandboxing / licensing implemented
""")


def clean_output():
    if not OUT_DIR.exists():
        print("  Nothing to clean.")
        return
    ans = input(f"  Delete everything in {OUT_DIR} ? [y/N]: ").strip().lower()
    if ans == "y":
        shutil.rmtree(OUT_DIR)
        OUT_DIR.mkdir(exist_ok=True)
        print("  Cleaned.")
    else:
        print("  Cancelled.")


def main():
    OUT_DIR.mkdir(exist_ok=True)
    print("=== SIAC-lite demonstrator ===")
    print(f"Output directory: {OUT_DIR.absolute()}")
    print("Type '7' for help, '0' to exit.\n")

    while True:
        print("\n" + "-" * 40)
        print("MENU")
        print("-" * 40)
        print("  1. Pack demo compositions")
        print("  2. Size comparison  (SIAC / WAV / FLAC)")
        print("  3. Reproducibility  (same seed)")
        print("  4. Seed variation   (different seeds)")
        print("  5. Performance      (polyphony)")
        print("  6. Run all tests")
        print("  7. Help / instructions")
        print("  8. Clean output directory")
        print("  0. Exit")
        try:
            choice = input("\nChoice: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            return

        if   choice == "1": test_pack()
        elif choice == "2": test_size()
        elif choice == "3": test_reproducibility()
        elif choice == "4": test_seed_variation()
        elif choice == "5": test_performance()
        elif choice == "6": run_all()
        elif choice == "7": show_help()
        elif choice == "8": clean_output()
        elif choice == "0":
            print("Exiting.")
            return
        else:
            print(f"  Unknown choice: {choice!r}. Try again.")


if __name__ == "__main__":
    main()
