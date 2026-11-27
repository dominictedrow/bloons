"""Calibrate every Beginner map in a row: placeable masks (land + water) and the bloon path.

    python tools/sweep_maps.py                    # all maps in ui.json map_select.beginner_pages
    python tools/sweep_maps.py tree_stump logs    # just these

Per map: open it in Sandbox (any tower can be held), or Standard Easy when Sandbox is locked
(then only towers affordable at $650 are swept). Never overwrites a saved game: a map whose
Standard Easy slot has a save is skipped. Land classes first, then a coarse Sub probe for
water; only a map with water gets the full water sweeps. Path last (masks make the keep-out
fit better). Anything already in data/maps/<map>.json is kept, so a rerun resumes.
logs/STOP between steps stops it. Each sweep is ~7.5 min; ~45-70 min per map in Sandbox.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bloons import ui                      # noqa: E402
from bloons.platform import Game           # noqa: E402
from bloons.harness import BloonsHarness   # noqa: E402

MAPS = ROOT / "bloons/data/maps"
LOG = ROOT / "logs/sweep_maps.log"
STOP = ROOT / "logs/STOP"
# class -> (hotkey, easy Standard price affordable at $650). Ice uses land_r6 OR water_r6, so its
# sweep (ok on land or water) is exactly what water_r6 needs: Ice is that class's only user.
LAND = {"land_r6": ("q", True), "land_r7": ("e", True), "land_r8": ("j", False),
        "land_r11": ("s", False), "land_heli": ("b", False), "land_ace": ("v", False)}
WATER = {"water_r7": ("x", True), "water_r8": ("c", True), "water_r6": ("t", True)}
PROBE_STEP = 0.04                          # ~20 x 14 cells, ~30 s: just "is there water?"


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def slug(name):
    return "".join(c if c.isalnum() else "_" for c in name.lower().replace("'", "")).strip("_")


def load(m):
    p = MAPS / f"{m}.json"
    return json.loads(p.read_text()) if p.exists() else None


def ensure_stub(m):
    """new_game() needs data/maps/<map>.json; the scale is the window's, not the map's."""
    if load(m) is None:
        meadow = load("monkey_meadow")
        (MAPS / f"{m}.json").write_text(json.dumps({
            "_meta": {"map": m, "game_version": meadow["_meta"]["game_version"],
                      "window_pt": meadow["_meta"]["window_pt"], "made_by": "tools/sweep_maps.py"},
            "scale": dict(meadow["scale"], source="copied from monkey_meadow (window scale, not map-specific)"),
            "obstacles": []}, indent=1) + "\n")


def clean_water(m):
    """Water-only towers (Sub, Buccaneer) can't go where a Dart can: drop those cells. Tree
    canopies hide the held-tower tint, so the sweep reads some canopy land as ok for a Sub.
    ponytail: canopy cells that are blocked for land too still slip through; a failed place()
    marks them in the spots memory. water_r6 is Ice (land OR water), so it's left alone."""
    d = load(m)
    masks = d.get("masks", {})
    if "land_r6" not in masks:
        return
    land = [r for r in masks["land_r6"]["rows"]]
    for cls in ("water_r7", "water_r8"):
        e = masks.get(cls)
        if e is None or e["grid"] != masks["land_r6"]["grid"]:
            continue
        e["rows"] = ["".join("1" if w == "1" and l == "0" else "0" for w, l in zip(wr, lr))
                     for wr, lr in zip(e["rows"], land)]
        n = sum(r.count("1") for r in e["rows"])
        e["counts"] = {"ok": n, "blocked": len(land) * len(land[0]) - n, "none": 0, "cleaned": "minus land_r6"}
    (MAPS / f"{m}.json").write_text(json.dumps(d, indent=1) + "\n")


def calibrate(*args):
    r = subprocess.run([sys.executable, str(ROOT / "tools/calibrate.py"), *args], cwd=ROOT,
                       capture_output=True, text=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(r.stdout + r.stderr)
    return r.returncode == 0, r.stdout


def in_game(h):
    h.handle_prompts()
    return h.screen_kind() == "game"


def do_map(m):
    ensure_stub(m)
    h = BloonsHarness(Game(), m, "easy")
    mode = "sandbox"
    r = h.new_game(m, "easy", "sandbox")
    if not r:
        log(f"{m}: sandbox -> {r.reason}; trying Standard Easy")
        mode = "standard"
        r = h.new_game(m, "easy", "standard")
    if not r:
        log(f"{m}: SKIPPED ({r.reason})")
        return
    log(f"{m}: in game ({mode})")

    def sweep(cls, key, *extra):
        if STOP.exists() or not in_game(h):
            raise SystemExit(f"{m}: stopped (STOP file or not on the game screen)")
        ok, out = calibrate("mask", m, cls, key, *extra)
        log(f"{m} {cls}: {'ok' if ok else 'FAILED'} {out.strip().splitlines()[-2:] if out else ''}")
        return ok, out

    have = (load(m).get("masks") or {})
    for cls, (key, cheap) in LAND.items():
        if cls not in have and (mode == "sandbox" or cheap):
            sweep(cls, key)
    if not any(c.startswith("water_") for c in have):
        probe = ROOT / "logs" / f"probe_{m}.json"
        probe.unlink(missing_ok=True)
        ok, out = sweep("water_r7", "x", "--step", str(PROBE_STEP), "--out", str(probe))
        wet = ok and json.loads(probe.read_text())["masks"]["water_r7"]["counts"]["ok"] > 0
        log(f"{m}: water {'YES' if wet else 'no'}")
        d = load(m)
        d["_meta"]["water"] = bool(wet)        # a map with no water_* mask: water towers can't go here
        (MAPS / f"{m}.json").write_text(json.dumps(d, indent=1) + "\n")
        if wet:
            for cls, (key, _) in WATER.items():
                sweep(cls, key)
            clean_water(m)
    if "path" not in load(m):
        if STOP.exists() or not in_game(h):
            raise SystemExit(f"{m}: stopped before the path")
        ok, out = calibrate("path", m, "--start", mode if mode == "sandbox" else "space")
        log(f"{m} path: {'ok' if ok else 'FAILED'} {out.strip().splitlines()[-3:] if out else ''}")
    log(f"{m}: done")


def main(argv):
    names = argv or [slug(n) for page in ui.UI["map_select"]["beginner_pages"] for n in page]
    LOG.parent.mkdir(exist_ok=True)
    log(f"start: {len(names)} maps")
    for m in names:
        try:
            do_map(m)
        except SystemExit as e:
            log(str(e))
            return 1
        except Exception as e:                 # one map's trouble shouldn't end the run
            log(f"{m}: ERROR {type(e).__name__}: {e}")
    log("all done")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
