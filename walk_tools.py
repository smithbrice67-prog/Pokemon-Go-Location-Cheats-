#!/usr/bin/env python3
"""
walk_tools.py - one-file iOS location toolkit (walk / fast travel / teleport / routes / wander)

WHY THIS FIXES THE "SNAPS BACK TO START" PROBLEM
-----------------------------------------------
`pymobiledevice3 developer dvt simulate-location set` keeps running while it
holds the location. If you spawn a new process per step and the new one fails,
the OLD process is still holding the old coordinate, so the phone looks like it
snapped back. This tool keeps ONE DVT session open for the whole run and just
sends new coordinates over it (`LocationSimulation.set`). Nothing is killed
between steps, so there is no gap and no fallback to the start point.

QUICK START (macOS, iPhone on USB, unlocked, Developer Mode ON)
---------------------------------------------------------------
  Terminal 1:   sudo pymobiledevice3 remote tunneld        # keep it running
  Terminal 2:   python3 walk_tools.py

  Then open http://127.0.0.1:8765 (opens automatically).

USEFUL COMMANDS
---------------
  python3 walk_tools.py --doctor          # check device / tunnel / DVT session
  python3 walk_tools.py --cleanup         # kill stray simulate-location procs from old scripts
  python3 walk_tools.py --simulate-device # demo mode: no iPhone needed (UI/route testing)
  python3 walk_tools.py --port 9000 --no-browser
  python3 walk_tools.py --udid <UDID>     # pick a device when several are attached

WHAT THE BUTTONS DO
-------------------
  Fast travel         jump to a preset dense spot (36 of them) or one you saved
  Joystick            hold to walk continuously
  Step arrows         one short hop in a direction
  Walk to             walk the whole way to a point instead of jumping to it
  Teleport            jump straight to lat/lon (starts the cooldown timer)
  Route               walk a list of lat/lon points in order, optional loop
  Wander              small random steps inside a radius around the current spot
  Stop (hold here)    stop moving, KEEP the simulated location
  Clear (real GPS)    stop the simulation and hand the phone back to real GPS

MOVEMENT MODEL (why it behaves the way it does)
-----------------------------------------------
The phone only accepts whole coordinates, so "distance walked" is just the
straight line between two of them. This tool therefore:

  * sends at most MAX_STEP_M (1.5 m) per update, never faster than
    SEND_INTERVAL_S (0.45 s) -> a hard ceiling of ~3.3 m/s (12 km/h), which is
    already faster than a human walk;
  * sends once a full step has been banked (the Step size slider), not on a
    fixed clock, so 1.2 m/s really is 1.2 m/s instead of "whatever fits in
    0.45 s";
  * optional "natural" mode adds a heading wobble, cadence jitter and short
    random pauses, so the track is not a perfect laser line.

A teleport is one giant delta and is the least human thing you can do. The
cooldown timer estimates how long the game needs before it treats you as
having travelled legitimately; movement is blocked until it expires.

NOTE: developer location simulation is a normal iOS developer feature, but
apps that check for it (Pokemon GO and friends) can refuse to run. That is a
property of the app, not of this tool. The cooldown numbers are community
estimates, not official and not a guarantee.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import pathlib
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "walk_tools"
VERSION = "2.1"
PORT = 8765
HOST = "127.0.0.1"

DEFAULT_START_LAT = 45.432075
DEFAULT_START_LON = -122.437744

MAX_STEP_M = 1.5          # hard cap per location update
MIN_STEP_M = 0.2          # below this, accumulate instead of sending
SEND_INTERVAL_S = 0.45    # never send faster than this
MAX_SPEED = 3.3           # m/s ceiling = MAX_STEP_M / SEND_INTERVAL_S (~12 km/h)
TICK_S = 0.1

NATURAL_WOBBLE_DEG = 9.0  # heading jitter in natural mode
NATURAL_PAUSE_CHANCE = 0.02

# --------------------------------------------------------------------------
# fast travel presets
# --------------------------------------------------------------------------
# Dense, stop-heavy, well known areas. Coordinates are approximate centroids -
# every row links out to a map so you can check before you jump. tag says what
# the spot is usually good for.
PLACES: list[dict] = [
    {"name": "Santa Monica Pier", "region": "Los Angeles, USA", "lat": 34.00861, "lon": -118.49867, "tag": "stops + gyms", "note": "pier and beachfront, wall to wall stops"},
    {"name": "Venice Beach Boardwalk", "region": "Los Angeles, USA", "lat": 33.98710, "lon": -118.47230, "tag": "stops", "note": "boardwalk cluster"},
    {"name": "Disneyland Esplanade", "region": "Anaheim, USA", "lat": 33.81000, "lon": -117.91880, "tag": "dense", "note": "park entrance, very dense"},
    {"name": "Universal CityWalk", "region": "Los Angeles, USA", "lat": 34.13810, "lon": -118.35340, "tag": "stops + gyms", "note": "mall strip"},
    {"name": "Pier 39", "region": "San Francisco, USA", "lat": 37.80870, "lon": -122.40980, "tag": "stops + raids", "note": "classic SF cluster"},
    {"name": "Golden Gate Park", "region": "San Francisco, USA", "lat": 37.76940, "lon": -122.48620, "tag": "gyms", "note": "park loop, spread out"},
    {"name": "Balboa Park", "region": "San Diego, USA", "lat": 32.73410, "lon": -117.14460, "tag": "stops + gyms", "note": "museums and gardens"},
    {"name": "Las Vegas Strip", "region": "Las Vegas, USA", "lat": 36.11260, "lon": -115.17450, "tag": "stops + gyms", "note": "Bellagio side of the strip"},
    {"name": "Fremont Street", "region": "Las Vegas, USA", "lat": 36.17080, "lon": -115.13980, "tag": "stops", "note": "covered street, tight cluster"},
    {"name": "Pike Place Market", "region": "Seattle, USA", "lat": 47.60970, "lon": -122.34220, "tag": "stops", "note": "market rows"},
    {"name": "Pioneer Courthouse Square", "region": "Portland, USA", "lat": 45.51890, "lon": -122.67930, "tag": "stops", "note": "downtown core"},
    {"name": "Navy Pier", "region": "Chicago, USA", "lat": 41.89170, "lon": -87.60780, "tag": "stops + gyms", "note": "pier and lakefront"},
    {"name": "Millennium Park", "region": "Chicago, USA", "lat": 41.88260, "lon": -87.62260, "tag": "dense", "note": "bean and gardens"},
    {"name": "Central Park (Bethesda)", "region": "New York, USA", "lat": 40.77400, "lon": -73.97080, "tag": "stops + gyms", "note": "terrace and fountain"},
    {"name": "Times Square", "region": "New York, USA", "lat": 40.75800, "lon": -73.98550, "tag": "dense", "note": "maximum stop density"},
    {"name": "Brooklyn Bridge Park", "region": "New York, USA", "lat": 40.70030, "lon": -73.99670, "tag": "gyms", "note": "waterfront walk"},
    {"name": "South Beach", "region": "Miami, USA", "lat": 25.78260, "lon": -80.13410, "tag": "stops", "note": "ocean drive strip"},
    {"name": "Downtown Austin", "region": "Austin, USA", "lat": 30.26720, "lon": -97.74310, "tag": "stops + gyms", "note": "Congress Ave"},
    {"name": "Denver Union Station", "region": "Denver, USA", "lat": 39.75300, "lon": -105.00020, "tag": "stops", "note": "LoDo cluster"},
    {"name": "Waikiki Beach", "region": "Honolulu, USA", "lat": 21.27660, "lon": -157.82720, "tag": "stops", "note": "beachfront hotels"},
    {"name": "Shibuya Crossing", "region": "Tokyo, Japan", "lat": 35.65950, "lon": 139.70050, "tag": "dense", "note": "the crossing itself"},
    {"name": "Ueno Park", "region": "Tokyo, Japan", "lat": 35.71480, "lon": 139.77370, "tag": "gyms", "note": "park + museums"},
    {"name": "Marina Bay Sands", "region": "Singapore", "lat": 1.28340, "lon": 103.86070, "tag": "stops + raids", "note": "promenade loop"},
    {"name": "Victoria Harbour (TST)", "region": "Hong Kong", "lat": 22.29300, "lon": 114.17220, "tag": "stops", "note": "waterfront promenade"},
    {"name": "Taipei 101", "region": "Taipei, Taiwan", "lat": 25.03390, "lon": 121.56450, "tag": "dense", "note": "mall and plaza"},
    {"name": "Sydney Opera House", "region": "Sydney, Australia", "lat": -33.85680, "lon": 151.21530, "tag": "stops + raids", "note": "circular quay"},
    {"name": "Flinders Street", "region": "Melbourne, Australia", "lat": -37.81830, "lon": 144.96710, "tag": "stops", "note": "station and river"},
    {"name": "Trafalgar Square", "region": "London, UK", "lat": 51.50800, "lon": -0.12810, "tag": "dense", "note": "central London cluster"},
    {"name": "Eiffel Tower", "region": "Paris, France", "lat": 48.85840, "lon": 2.29450, "tag": "stops + raids", "note": "Trocadero side"},
    {"name": "Brandenburg Gate", "region": "Berlin, Germany", "lat": 52.51630, "lon": 13.37770, "tag": "stops", "note": "pariser platz"},
    {"name": "Sagrada Familia", "region": "Barcelona, Spain", "lat": 41.40360, "lon": 2.17440, "tag": "stops", "note": "basilica blocks"},
    {"name": "Colosseum", "region": "Rome, Italy", "lat": 41.89020, "lon": 12.49220, "tag": "stops", "note": "historic centre"},
    {"name": "Dubai Mall", "region": "Dubai, UAE", "lat": 25.19720, "lon": 55.27440, "tag": "dense", "note": "mall + fountain"},
    {"name": "Zocalo", "region": "Mexico City, Mexico", "lat": 19.43260, "lon": -99.13320, "tag": "stops", "note": "main square"},
    {"name": "Copacabana", "region": "Rio de Janeiro, Brazil", "lat": -22.97110, "lon": -43.18220, "tag": "stops", "note": "beach promenade"},
    {"name": "V&A Waterfront", "region": "Cape Town, South Africa", "lat": -33.90360, "lon": 18.41970, "tag": "stops + gyms", "note": "harbour cluster"},
]

PLACE_INDEX = {p["name"]: p for p in PLACES}

# Rough wait after a jump. Community numbers, not official and not a promise.
COOLDOWN_TABLE = (
    (1_000, 30),
    (10_000, 60),
    (25_000, 120),
    (50_000, 300),
    (100_000, 600),
    (250_000, 900),
    (500_000, 1_800),
    (1_000_000, 2_700),
)
COOLDOWN_MAX_S = 3_600
FIRST_JUMP_COOLDOWN_S = 60.0


def cooldown_seconds(meters: float) -> float:
    if meters <= 0:
        return 0.0
    for limit, wait in COOLDOWN_TABLE:
        if meters <= limit:
            return float(wait)
    return float(COOLDOWN_MAX_S)

SPOTS_FILE = pathlib.Path.home() / ".walk_tools_spots.json"
REEXEC_ENV = "WALK_TOOLS_REEXEC"

VERBOSE = False


# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------
LOG = deque(maxlen=60)
LOG_LOCK = threading.Lock()


def log(level: str, msg: str) -> None:
    entry = {"t": time.strftime("%H:%M:%S"), "level": level, "msg": msg}
    with LOG_LOCK:
        LOG.append(entry)
    if level in ("error", "warn") or VERBOSE:
        print(f"[{entry['t']}] {level.upper():5s} {msg}", flush=True)


# --------------------------------------------------------------------------
# make sure the pymobiledevice3 *library* is importable
# --------------------------------------------------------------------------
_pmd_ready: bool | None = None
_pmd_error: str | None = None


def _can_import_dvt() -> tuple[bool, str | None]:
    """The CLI only needs the package, but this tool needs the DVT classes too."""
    try:
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider  # noqa: F401
        from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation  # noqa: F401

        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def pmd_version() -> str | None:
    try:
        import importlib.metadata as md

        return md.version("pymobiledevice3")
    except Exception:
        return None


def _candidate_python_interps() -> list[str]:
    interps: list[str] = []
    exe = shutil.which("pymobiledevice3")
    if exe:
        try:
            with open(exe, "rb") as fh:
                head = fh.readline(400).decode("utf-8", "replace").strip()
            if head.startswith("#!"):
                parts = head[2:].strip().split()
                if parts and parts[0].endswith("python3") is False and "python" not in parts[0]:
                    parts = parts[1:] or parts
                if parts:
                    cand = parts[0]
                    if cand and os.path.exists(cand):
                        interps.append(cand)
        except Exception:
            pass
    for cand in (
        sys.executable,
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/usr/bin/python3",
    ):
        if cand and cand not in interps:
            interps.append(cand)
    return interps


def ensure_pmd_importable() -> bool:
    """Import pymobiledevice3 + its DVT classes, borrowing the CLI's interpreter if needed."""
    global _pmd_ready, _pmd_error
    if _pmd_ready is not None:
        return _pmd_ready
    try:
        import pymobiledevice3  # noqa: F401

        good, err = _can_import_dvt()
        if good:
            _pmd_ready = True
            return True
        _pmd_error = err
    except Exception as exc:
        _pmd_error = f"{type(exc).__name__}: {exc}"

    # The CLI may live in pipx / a venv that system python3 cannot see.
    for interp in _candidate_python_interps():
        try:
            out = subprocess.run(
                [
                    interp,
                    "-c",
                    "import pymobiledevice3, os;"
                    "p=os.path.dirname(os.path.dirname(pymobiledevice3.__file__));"
                    "print(p)",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            site = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""
            if out.returncode == 0 and site and os.path.isdir(site):
                if site not in sys.path:
                    sys.path.insert(0, site)
                good, err = _can_import_dvt()
                if good:
                    _pmd_ready = True
                    log("info", f"using pymobiledevice3 from {site}")
                    return True
                _pmd_error = err
        except Exception:
            continue

    # Last resort: look in the usual install locations.
    for pattern in (
        str(pathlib.Path.home() / ".local/pipx/venvs/pymobiledevice3/lib/python*/site-packages"),
        "/opt/homebrew/lib/python*/site-packages",
        "/usr/local/lib/python*/site-packages",
    ):
        for path in sorted(pathlib.Path("/").glob(pattern.lstrip("/")), reverse=True):
            if (path / "pymobiledevice3").is_dir() and str(path) not in sys.path:
                sys.path.insert(0, str(path))
                good, err = _can_import_dvt()
                if good:
                    _pmd_ready = True
                    log("info", f"using pymobiledevice3 from {path}")
                    return True
                _pmd_error = err
                sys.path.remove(str(path))

    _pmd_ready = False
    return False


def _interpreter_with_pmd() -> str | None:
    """Find an interpreter that can import the DVT classes (the one owning the CLI)."""
    candidates: list[str] = []
    exe = shutil.which("pymobiledevice3")
    if exe:
        # a venv/pipx CLI always has its interpreter right next to it
        bin_dir = pathlib.Path(exe).parent
        for name in ("python3", "python"):
            cand = bin_dir / name
            if cand.exists():
                candidates.append(str(cand))
        try:
            with open(exe, "rb") as fh:
                head = fh.readline(400).decode("utf-8", "replace").strip()
            if head.startswith("#!"):
                parts = head[2:].strip().split()
                if parts and not parts[0].endswith("python3") and parts[0].endswith("env"):
                    resolved = shutil.which(parts[1]) if len(parts) > 1 else None
                    if resolved:
                        candidates.append(resolved)
                elif parts and os.path.exists(parts[0]):
                    candidates.append(parts[0])
        except Exception:
            pass
    candidates.extend(_candidate_python_interps())
    probe = (
        "from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider;"
        "from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation"
    )
    seen = set()
    for interp in candidates:
        real = os.path.realpath(interp)
        if real in seen:
            continue
        seen.add(real)
        try:
            out = subprocess.run([interp, "-c", probe], capture_output=True, text=True, timeout=25)
            if out.returncode == 0:
                return interp
        except Exception:
            continue
    return None


def maybe_reexec(argv: list[str]) -> None:
    """If pymobiledevice3 lives in another Python (pipx/venv), restart this script under it."""
    if os.environ.get(REEXEC_ENV):
        return
    try:
        good, _ = _can_import_dvt()
        if good:
            return
        interp = _interpreter_with_pmd()
        # compare absolute paths, NOT realpath: a venv's python is a symlink to the same
        # binary as the system one, but only the venv path sees its site-packages.
        if interp and os.path.abspath(interp) != os.path.abspath(sys.executable):
            print(f"switching to {interp} (it owns pymobiledevice3)", flush=True)
            os.environ[REEXEC_ENV] = "1"
            os.execv(interp, [interp, os.path.abspath(__file__), *argv])
    except Exception:
        pass


def pmd_cli_path() -> str | None:
    candidates: list[pathlib.Path] = []
    found = shutil.which("pymobiledevice3")
    if found:
        return found
    # next to the running interpreter (a venv that is not on PATH)
    candidates.append(pathlib.Path(sys.executable).parent / "pymobiledevice3")
    # next to the imported package (<venv>/lib/pythonX/site-packages -> <venv>/bin)
    try:
        import pymobiledevice3

        site = pathlib.Path(pymobiledevice3.__file__).resolve().parent.parent
        venv_root = site.parent.parent
        candidates.append(venv_root / "bin" / "pymobiledevice3")
    except Exception:
        pass
    candidates.extend(
        [
            pathlib.Path.home() / ".local/bin/pymobiledevice3",
            pathlib.Path("/opt/homebrew/bin/pymobiledevice3"),
            pathlib.Path("/usr/local/bin/pymobiledevice3"),
        ]
    )
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


# --------------------------------------------------------------------------
# geo helpers
# --------------------------------------------------------------------------
EARTH_M_PER_DEG = 111_111.0
EARTH_R_M = 6_371_008.8


def meters_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance (haversine): right for 1 m as well as 10,000 km.

    The old flat-earth version scaled longitude by cos(lat) at the *source*,
    which is fine for a 1.5 m step but reported a San Francisco -> Tokyo jump
    as 23,000 km - more than half the planet.
    """
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R_M * math.asin(min(1.0, math.sqrt(h)))


def bearing_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing, degrees clockwise from north."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


def move_point(lat: float, lon: float, meters: float, bearing_deg: float) -> tuple[float, float]:
    rad = math.radians(bearing_deg)
    dlat = meters * math.cos(rad)
    dlon = meters * math.sin(rad) / max(0.1, math.cos(math.radians(lat)))
    new_lat = max(-85.0, min(85.0, lat + dlat / EARTH_M_PER_DEG))
    new_lon = ((lon + dlon / EARTH_M_PER_DEG + 180.0) % 360.0) - 180.0
    return round(new_lat, 7), round(new_lon, 7)


# --------------------------------------------------------------------------
# device link: ONE persistent DVT session
# --------------------------------------------------------------------------
class LinkError(RuntimeError):
    pass


class DvtLink:
    """Holds one DVT + LocationSimulation session open for the whole process."""

    def __init__(self, udid: str | None = None):
        self.udid = udid
        self.kind = "dvt"
        self.transport: str | None = None
        self.tunnel_note: str | None = None
        self.connected = False
        self.error: str | None = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="pmd-loop", daemon=True)
        self._thread.start()
        self._lock = threading.RLock()
        self._session: dict | None = None

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro, timeout: float = 25.0):
        if self._loop.is_closed():
            raise LinkError("connection loop is closed")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout)

    # -- connection ------------------------------------------------------
    async def _resolve_provider(self):
        errors: list[str] = []
        try:
            from pymobiledevice3.tunneld.api import TUNNELD_DEFAULT_ADDRESS, get_tunneld_devices

            rsds = await asyncio.wait_for(get_tunneld_devices(TUNNELD_DEFAULT_ADDRESS), timeout=6)
            if rsds:
                chosen = rsds[0]
                if self.udid:
                    for rsd in rsds:
                        if getattr(rsd, "udid", None) == self.udid:
                            chosen = rsd
                            break
                for rsd in rsds:
                    if rsd is not chosen:
                        try:
                            await rsd.close()
                        except Exception:
                            pass
                self.transport = "tunneld"
                return chosen
            errors.append("tunneld is running but reports no devices")
        except Exception as exc:
            errors.append(f"tunneld: {type(exc).__name__}: {exc}")

        # remember why the tunnel was not usable: on iOS 17+ the lockdown
        # fallback below cannot open DVT, and the hint needs to say so
        self.tunnel_note = " | ".join(errors)

        # Fallback for iOS < 17, where DVT is reachable over plain lockdown.
        from pymobiledevice3.lockdown import create_using_usbmux

        try:
            if self.udid:
                lockdown = await create_using_usbmux(serial=self.udid)
            else:
                lockdown = await create_using_usbmux()
        except Exception as exc:
            raise LinkError(
                "no usable device. " + " | ".join(errors) + f" | usbmux: {type(exc).__name__}: {exc}"
            ) from exc
        self.transport = "usbmux"
        return lockdown

    def explain(self, exc: Exception) -> str:
        """Turn pymobiledevice3's terse errors into something you can act on."""
        name = type(exc).__name__
        text = str(exc)
        low = text.lower()
        if name == "InvalidServiceError" or "does not offer the requested service" in low:
            note = f" tunneld said: {self.tunnel_note}." if self.tunnel_note else ""
            return (
                f"the phone is reachable over {self.transport or 'usb'} but does not expose the "
                f"DVT service ({name}: {text}).{note} On iOS 16 and later that means one of: "
                "(1) Developer Mode is off -> Settings > Privacy & Security > Developer Mode, then reboot; "
                "(2) iOS 17+ needs the tunneld tunnel and this run fell back to plain USB because the "
                "tunnel is not running or does not list this device -> run "
                "'sudo pymobiledevice3 remote tunneld' in another terminal and leave it open; "
                "(3) the phone is locked or 'Trust this computer' was not accepted. "
                "Run 'python3 walk_tools.py --doctor' to see which one it is."
            )
        if "developer" in low and ("mode" in low or "image" in low):
            return (
                f"{name}: {text} -> Developer Mode is off, or its disk image is not mounted. "
                "Settings > Privacy & Security > Developer Mode, then reboot the phone."
            )
        if "not paired" in low or "pairing" in low or "trust" in low:
            return f"{name}: {text} -> unlock the phone and tap 'Trust' for this computer."
        return f"{name}: {text}"

    async def _open(self) -> None:
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation

        try:
            provider = await self._resolve_provider()
        except LinkError:
            raise
        except Exception as exc:
            raise LinkError(self.explain(exc)) from exc
        try:
            dvt = DvtProvider(provider)
            await dvt.__aenter__()
        except Exception as exc:
            raise LinkError(self.explain(exc)) from exc
        try:
            sim = LocationSimulation(dvt)
            await sim.__aenter__()
        except Exception:
            try:
                await dvt.__aexit__(None, None, None)
            except Exception:
                pass
            raise
        self._session = {"provider": provider, "dvt": dvt, "sim": sim}
        self.connected = True
        self.error = None
        log("info", f"device session open via {self.transport}")

    async def _close(self) -> None:
        session, self._session = self._session, None
        self.connected = False
        if not session:
            return
        for key in ("sim", "dvt"):
            obj = session.get(key)
            if obj is not None:
                try:
                    await obj.__aexit__(None, None, None)
                except Exception:
                    pass
        provider = session.get("provider")
        if provider is not None and hasattr(provider, "close"):
            try:
                await provider.close()
            except Exception:
                pass

    async def _ensure_open(self) -> None:
        if self._session is None:
            await self._open()

    # -- public ----------------------------------------------------------
    def set_location(self, lat: float, lon: float) -> None:
        with self._lock:
            try:
                self._call(self._set_async(lat, lon))
                self.connected = True
                self.error = None
            except Exception as exc:
                self.connected = False
                self.error = str(exc) if isinstance(exc, LinkError) else self.explain(exc)
                log("error", self.error)
                raise LinkError(self.error) from exc

    async def _set_async(self, lat: float, lon: float) -> None:
        try:
            await self._ensure_open()
            await self._session["sim"].set(float(lat), float(lon))
            return
        except LinkError:
            await self._close()
            raise
        except Exception as first:
            log("warn", f"location update failed ({type(first).__name__}: {first}); reconnecting")
            await self._close()
        await self._open()
        await self._session["sim"].set(float(lat), float(lon))

    def clear(self) -> None:
        with self._lock:
            try:
                self._call(self._clear_async())
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                log("warn", f"clear failed: {self.error}")

    async def _clear_async(self) -> None:
        if self._session:
            try:
                await self._session["sim"].clear()
            except Exception as exc:
                log("warn", f"stopLocationSimulation failed: {type(exc).__name__}: {exc}")
        await self._close()

    def reconnect(self) -> None:
        with self._lock:
            try:
                self._call(self._reconnect_async())
                log("info", "reconnected")
            except Exception as exc:
                self.connected = False
                self.error = f"{type(exc).__name__}: {exc}"
                log("error", self.error)
                raise LinkError(self.error) from exc

    async def _reconnect_async(self) -> None:
        await self._close()
        await self._open()

    def describe(self) -> dict:
        return {
            "kind": self.kind,
            "transport": self.transport,
            "connected": self.connected,
            "error": self.error,
        }


class CliLink:
    """Fallback: keep one CLI `simulate-location set` process alive, overlap on update."""

    def __init__(self, udid: str | None = None):
        self.udid = udid
        self.kind = "cli"
        self.transport = "cli"
        self.connected = False
        self.error: str | None = None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._exe = pmd_cli_path()
        if not self._exe:
            raise LinkError("pymobiledevice3 CLI not found")
        self._tunnel_variants = [["--tunnel", ""], []]

    def _spawn(self, lat: float, lon: float, with_tunnel: list[str]) -> subprocess.Popen:
        cmd = [self._exe, "developer", "dvt", "simulate-location", "set", *with_tunnel, "--", f"{lat:.6f}", f"{lon:.6f}"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def set_location(self, lat: float, lon: float) -> None:
        with self._lock:
            last_err = "simulate-location set failed"
            for variant in self._tunnel_variants:
                proc = self._spawn(lat, lon, variant)
                time.sleep(0.55)
                rc = proc.poll()
                if rc is None:
                    old, self._proc = self._proc, proc
                    if old is not None and old.poll() is None:
                        try:
                            old.terminate()
                            old.wait(timeout=1.0)
                        except Exception:
                            try:
                                old.kill()
                            except Exception:
                                pass
                    self.connected = True
                    self.error = None
                    return
                text = ((proc.stderr.read() or "") + (proc.stdout.read() or "")).strip()
                if text:
                    last_err = text.splitlines()[-1]
                if "tunnel" not in last_err.lower():
                    break
            self.connected = False
            self.error = last_err
            log("error", last_err)
            raise LinkError(last_err)

    def clear(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
            self._proc = None
            exe = self._exe
            if exe:
                for args in (
                    ["developer", "dvt", "simulate-location", "clear", "--tunnel", ""],
                    ["developer", "dvt", "simulate-location", "clear"],
                ):
                    try:
                        subprocess.run([exe, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    except Exception:
                        pass
            self.connected = False

    def reconnect(self) -> None:
        self.connected = False

    def describe(self) -> dict:
        return {
            "kind": self.kind,
            "transport": self.transport,
            "connected": self.connected,
            "error": self.error,
        }


class MockLink:
    """Demo link for --simulate-device: records coordinates, talks to no hardware."""

    def __init__(self, udid: str | None = None):
        self.kind = "mock"
        self.transport = "mock"
        self.connected = True
        self.error: str | None = None
        self.writes = 0

    def set_location(self, lat: float, lon: float) -> None:
        self.writes += 1
        self.connected = True

    def clear(self) -> None:
        self.connected = False

    def reconnect(self) -> None:
        self.connected = True

    def describe(self) -> dict:
        return {
            "kind": self.kind,
            "transport": self.transport,
            "connected": self.connected,
            "error": self.error,
            "writes": self.writes,
        }


def build_link(args) -> object:
    if getattr(args, "simulate_device", False):
        log("warn", "SIMULATE DEVICE mode: no iPhone is being controlled")
        return MockLink(args.udid)
    if not getattr(args, "cli_fallback", False) and ensure_pmd_importable():
        try:
            return DvtLink(args.udid)
        except Exception as exc:
            log("warn", f"DVT link unavailable ({exc}); trying CLI fallback")
    return CliLink(args.udid)


# --------------------------------------------------------------------------
# movement engine
# --------------------------------------------------------------------------
class Engine:
    def __init__(self, link, start_lat: float, start_lon: float):
        self.link = link
        self.lock = threading.RLock()
        self.lat: float | None = None
        self.lon: float | None = None
        self.start_lat = start_lat
        self.start_lon = start_lon
        self.mode = "idle"           # idle | joystick | step | route | wander | walkto
        self.paused = False
        self.speed = 1.2             # m/s
        self.step_target = 1.0       # metres banked before an update is sent
        self.natural = True          # wobble + cadence jitter + short pauses
        self.enforce_cooldown = True # refuse to move right after a teleport
        self.cooldown_until = 0.0
        self._pause_until = 0.0
        self.jump_m = 0.0            # size of the last teleport
        self.walked_m = 0.0          # distance actually sent this session
        self.walk_target: tuple[float, float] | None = None
        self.vec = (0.0, 0.0)        # joystick direction (east, north)
        self.route: list[tuple[float, float]] = []
        self.route_idx = 0
        self.route_loop = False
        self.wander: dict | None = None
        self._wander_pick = False
        self.pending_m = 0.0
        self.last_send = 0.0
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._last_tick = time.time()
        self._thread = threading.Thread(target=self._run, name="mover", daemon=True)
        self._thread.start()

    # -- internals -------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            time.sleep(TICK_S)
            try:
                self._tick()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log("error", self.last_error)

    def _tick(self) -> None:
        # one lock for compute+send so a teleport can never be overwritten by an
        # in-flight movement step computing from the previous coordinates
        with self.lock:
            self._tick_locked()

    def _tick_locked(self) -> None:
        now = time.time()
        dt = min(0.5, max(0.0, now - self._last_tick))
        self._last_tick = now
        if self.paused or self.mode == "idle" or self.lat is None:
            return
        if now < self.cooldown_until:
            return                      # teleport cooldown: hold perfectly still
        if now < self._pause_until:
            return                      # natural-walk micro pause

        bearing = None
        distance = 0.0

        if self.mode == "joystick":
            ex, ny = self.vec
            if abs(ex) < 1e-4 and abs(ny) < 1e-4:
                return
            bearing = math.degrees(math.atan2(ex, ny)) % 360.0
            distance = self.speed * dt
            # partial joystick tilt = slower
            tilt = min(1.0, math.hypot(ex, ny))
            distance *= tilt

        elif self.mode == "walkto" and self.walk_target:
            tlat, tlon = self.walk_target
            remaining = meters_between(self.lat, self.lon, tlat, tlon)
            if remaining <= max(0.8, self.step_target * 0.6):
                self.mode = "idle"
                self.walk_target = None
                log("info", "arrived at the walk-to target")
                return
            bearing = bearing_between(self.lat, self.lon, tlat, tlon)
            distance = min(self.speed * dt, remaining)

        elif self.mode == "route" and self.route:
            target = self.route[self.route_idx]
            remaining = meters_between(self.lat, self.lon, target[0], target[1])
            if remaining <= 0.6:
                self.route_idx += 1
                if self.route_idx >= len(self.route):
                    if self.route_loop:
                        self.route_idx = 0
                        log("info", "route loop restarted")
                    else:
                        self.mode = "idle"
                        log("info", "route finished")
                        return
                return
            bearing = bearing_between(self.lat, self.lon, target[0], target[1])
            distance = min(self.speed * dt, remaining)

        elif self.mode == "wander" and self.wander:
            if now < self.wander["next_at"]:
                return
            anchor_lat = self.wander["lat"]
            anchor_lon = self.wander["lon"]
            radius = self.wander["radius"]
            away = meters_between(anchor_lat, anchor_lon, self.lat, self.lon)
            if away > radius * 0.95:
                bearing = bearing_between(self.lat, self.lon, anchor_lat, anchor_lon)
            else:
                bearing = random.uniform(0, 360)
            distance = random.uniform(0.5, MAX_STEP_M)
            # schedule the next hop only after this one is actually delivered,
            # otherwise a throttled tick burns the pause without moving
            self._wander_pick = True

        if self.mode != "wander":
            self._wander_pick = False
        if bearing is None:
            return

        if self.natural:
            bearing = (bearing + random.uniform(-NATURAL_WOBBLE_DEG, NATURAL_WOBBLE_DEG)) % 360.0
            distance *= random.uniform(0.9, 1.1)

        self.pending_m += distance
        # distance-driven: send once a full step is banked, not on a fixed clock.
        # the old clock-only gate made every speed above ~3.3 m/s feel identical
        target = max(MIN_STEP_M, min(MAX_STEP_M, self.step_target))
        if self.pending_m < target:
            if self.natural and random.random() < NATURAL_PAUSE_CHANCE:
                self._pause_until = now + random.uniform(0.5, 1.6)
            return
        if now - self.last_send < SEND_INTERVAL_S:
            return

        step = min(self.pending_m, MAX_STEP_M)
        new_lat, new_lon = move_point(self.lat, self.lon, step, bearing)
        try:
            self.link.set_location(new_lat, new_lon)
        except Exception as exc:
            self.pending_m = 0.0
            self.last_error = str(exc)
            return
        self.lat, self.lon = new_lat, new_lon
        self.walked_m += step
        self.pending_m = 0.0
        self.last_send = now
        self.last_error = None
        if self._wander_pick and self.mode == "wander" and self.wander:
            self.wander["next_at"] = now + random.uniform(1.2, 3.0)
            self._wander_pick = False

    # -- commands --------------------------------------------------------
    def set_start(self, lat: float, lon: float) -> None:
        self.teleport(lat, lon)
        self.start_lat, self.start_lon = lat, lon
        log("info", f"start spot set to {lat:.6f}, {lon:.6f}")

    def teleport(self, lat: float, lon: float, label: str = "") -> dict:
        with self.lock:
            prev = (self.lat, self.lon) if self.lat is not None else None
            self.mode = "idle"
            self.wander = None
            self.walk_target = None
            self.pending_m = 0.0
            self.link.set_location(lat, lon)
            self.lat, self.lon = lat, lon
            self.last_send = time.time()
            self.last_error = None
            jump = meters_between(prev[0], prev[1], lat, lon) if prev else 0.0
            self.jump_m = jump
            wait = 0.0
            if self.enforce_cooldown:
                wait = cooldown_seconds(jump) if prev else FIRST_JUMP_COOLDOWN_S
                self.cooldown_until = time.time() + wait
            else:
                self.cooldown_until = 0.0
            where = f" to {label}" if label else ""
            log(
                "info",
                f"teleported{where}: {lat:.6f}, {lon:.6f} ({jump / 1000:,.2f} km jump)"
                + (f" - hold still {wait:.0f}s" if wait else ""),
            )
            return {"jump_m": jump, "cooldown_s": wait}

    def step_once(self, dx: float, dy: float, meters: float) -> None:
        with self.lock:
            if self.lat is None:
                raise LinkError("no position yet: set a start spot first")
            bearing = math.degrees(math.atan2(dx, dy)) % 360.0
            step = max(MIN_STEP_M, min(MAX_STEP_M, meters))
            new_lat, new_lon = move_point(self.lat, self.lon, step, bearing)
            self.link.set_location(new_lat, new_lon)
            self.lat, self.lon = new_lat, new_lon
            self.last_send = time.time()
            self.last_error = None
            log("info", f"stepped {step:.2f} m")

    def set_joystick(self, x: float, y: float) -> None:
        with self.lock:
            was = self.mode == "joystick"
            self.vec = (max(-1.0, min(1.0, x)), max(-1.0, min(1.0, y)))
            if abs(x) < 0.02 and abs(y) < 0.02:
                if self.mode == "joystick":
                    self.mode = "idle"
            else:
                self.mode = "joystick"
                self.wander = None
                # do NOT reset pending_m here: the UI streams vectors ~10x/second and
                # would otherwise keep resetting the distance accumulator mid-step
                if not was:
                    self.pending_m = 0.0

    def set_route(self, points: list[tuple[float, float]], loop: bool) -> None:
        with self.lock:
            self.route = points
            self.route_idx = 0
            self.route_loop = loop
            self.wander = None
            self.pending_m = 0.0
            self.mode = "route" if points else "idle"
            if points:
                log("info", f"route loaded: {len(points)} point(s), loop={loop}")

    def set_wander(self, enabled: bool, radius: float) -> None:
        with self.lock:
            if not enabled or self.lat is None:
                self.wander = None
                if self.mode == "wander":
                    self.mode = "idle"
                return
            self.wander = {
                "lat": self.lat,
                "lon": self.lon,
                "radius": max(1.0, min(500.0, radius)),
                "next_at": 0.0,
            }
            self.mode = "wander"
            self.route = []
            log("info", f"wandering inside {radius:.0f} m")

    def pause(self) -> None:
        with self.lock:
            self.mode = "idle"
            self.wander = None
            self.walk_target = None
            self.vec = (0.0, 0.0)
            log("info", "movement stopped (location still simulated)")

    def clear(self) -> None:
        with self.lock:
            self.mode = "idle"
            self.wander = None
            self.route = []
            self.vec = (0.0, 0.0)
            self.link.clear()
            self.walk_target = None
            self.cooldown_until = 0.0
            log("info", "simulation cleared (real GPS restored)")

    def walk_to(self, lat: float, lon: float) -> None:
        """Walk the whole way instead of jumping. No cooldown, no giant delta."""
        with self.lock:
            if self.lat is None:
                raise LinkError("no position yet: set a start spot first")
            dist = meters_between(self.lat, self.lon, lat, lon)
            if dist < 1.5:
                raise ValueError(f"target is only {dist:.1f} m away - use a Step button")
            if dist > 5000:
                log(
                    "warn",
                    f"{dist / 1000:.1f} km on foot is {dist / max(0.2, self.speed) / 60:.0f} min; "
                    "Teleport is the fast way (with a cooldown), Walk to is the safe way",
                )
            self.walk_target = (lat, lon)
            self.route = []
            self.wander = None
            self.pending_m = 0.0
            self.mode = "walkto"
            log(
                "info",
                f"walking {dist:,.0f} m to {lat:.6f}, {lon:.6f} "
                f"(~{dist / max(0.2, self.speed) / 60:.0f} min at {self.speed:.1f} m/s)",
            )

    def set_natural(self, on: bool) -> None:
        with self.lock:
            self.natural = bool(on)
            log("info", f"natural walk {'on' if on else 'off'}")

    def set_step(self, meters: float) -> None:
        with self.lock:
            self.step_target = max(MIN_STEP_M, min(MAX_STEP_M, float(meters)))

    def set_enforce(self, on: bool, clear: bool = False) -> None:
        with self.lock:
            self.enforce_cooldown = bool(on)
            if clear or not on:
                self.cooldown_until = 0.0
            log("info", f"teleport cooldown {'enforced' if on else 'off'}")

    def state(self) -> dict:
        with self.lock:
            target = None
            if self.mode == "route" and self.route and self.route_idx < len(self.route):
                target = self.route[self.route_idx]
            elif self.mode == "walkto" and self.walk_target:
                target = list(self.walk_target)
            eta = None
            if target and self.lat is not None and self.speed > 0:
                eta = meters_between(self.lat, self.lon, target[0], target[1]) / self.speed
            return {
                "lat": self.lat,
                "lon": self.lon,
                "mode": self.mode,
                "paused": self.paused,
                "speed": self.speed,
                "step": self.step_target,
                "natural": self.natural,
                "enforce_cooldown": self.enforce_cooldown,
                "cooldown_left": max(0.0, self.cooldown_until - time.time()),
                "walked_m": self.walked_m,
                "jump_m": self.jump_m,
                "eta": eta,
                "start": [self.start_lat, self.start_lon],
                "route": {
                    "count": len(self.route),
                    "index": self.route_idx,
                    "loop": self.route_loop,
                    "target": target,
                },
                "wander": None if not self.wander else {"radius": self.wander["radius"]},
                "error": self.last_error,
                "link": self.link.describe(),
            }


# --------------------------------------------------------------------------
# saved spots
# --------------------------------------------------------------------------
def load_spots() -> dict:
    try:
        data = json.loads(SPOTS_FILE.read_text())
        if isinstance(data, dict):
            return {str(k): {"lat": float(v["lat"]), "lon": float(v["lon"])} for k, v in data.items() if "lat" in v}
    except Exception:
        pass
    return {}


def save_spots(spots: dict) -> None:
    try:
        SPOTS_FILE.write_text(json.dumps(spots, indent=2, sort_keys=True))
    except Exception as exc:
        log("warn", f"could not save spots: {exc}")


SPOTS = load_spots()


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
STATE = {"engine": None}  # type: ignore[assignment]


def check_latlon(lat: float, lon: float) -> None:
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"latitude {lat} is out of range (-90..90)")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"longitude {lon} is out of range (-180..180)")
    if lat != lat or lon != lon:  # NaN
        raise ValueError("latitude/longitude is not a number")


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{VERSION}"

    def log_message(self, fmt, *args):  # silence per-request noise
        if VERBOSE:
            print(f"{self.address_string()} {fmt % args}")

    # -- helpers ---------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode() or "{}")
        except Exception:
            return {}

    def _engine(self) -> Engine:
        return STATE["engine"]  # type: ignore[return-value]

    # -- routes ----------------------------------------------------------
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, HTML.encode(), "text/html; charset=utf-8")
            return
        if path == "/api/state":
            eng = self._engine()
            with LOG_LOCK:
                logs = list(LOG)[-14:]
            self._json(
                {"ok": True, "state": eng.state(), "spots": SPOTS, "places": PLACES, "log": logs}
            )
            return
        if path == "/api/doctor":
            self._json(doctor_report())
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        eng = self._engine()
        body = self._body()
        try:
            if path == "/api/start":
                lat = float(body.get("lat", DEFAULT_START_LAT))
                lon = float(body.get("lon", DEFAULT_START_LON))
                check_latlon(lat, lon)
                eng.set_start(lat, lon)
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/teleport":
                lat, lon = float(body["lat"]), float(body["lon"])
                check_latlon(lat, lon)
                info = eng.teleport(lat, lon)
                self._json({"ok": True, "state": eng.state(), **info})
                return
            if path == "/api/place":
                name = str(body.get("name", "")).strip()
                if name in PLACE_INDEX:
                    lat, lon = PLACE_INDEX[name]["lat"], PLACE_INDEX[name]["lon"]
                elif name in SPOTS:
                    lat, lon = SPOTS[name]["lat"], SPOTS[name]["lon"]
                elif body.get("lat") is not None and body.get("lon") is not None:
                    lat, lon = float(body["lat"]), float(body["lon"])
                else:
                    raise ValueError(f"unknown place: {name!r}")
                check_latlon(lat, lon)
                info = eng.teleport(lat, lon, label=name or "place")
                self._json({"ok": True, "state": eng.state(), "spots": SPOTS, **info})
                return
            if path == "/api/walkto":
                lat, lon = float(body["lat"]), float(body["lon"])
                check_latlon(lat, lon)
                eng.walk_to(lat, lon)
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/settings":
                if "natural" in body:
                    eng.set_natural(bool(body["natural"]))
                if "enforce_cooldown" in body:
                    eng.set_enforce(bool(body["enforce_cooldown"]), clear=bool(body.get("clear_cooldown")))
                if "step" in body:
                    eng.set_step(float(body["step"]))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/step":
                eng.step_once(float(body.get("dx", 0)), float(body.get("dy", 1)), float(body.get("meters", 1.0)))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/joystick":
                eng.set_joystick(float(body.get("x", 0)), float(body.get("y", 0)))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/route":
                pts = []
                for item in body.get("points", []):
                    plat, plon = float(item[0]), float(item[1])
                    check_latlon(plat, plon)
                    pts.append((plat, plon))
                eng.set_route(pts, bool(body.get("loop", False)))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/wander":
                eng.set_wander(bool(body.get("enabled")), float(body.get("radius", 25)))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/speed":
                eng.speed = max(0.2, min(MAX_SPEED, float(body.get("speed", 1.2))))
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/stop":
                eng.pause()
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/clear":
                eng.clear()
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/reconnect":
                eng.link.reconnect()
                self._json({"ok": True, "state": eng.state()})
                return
            if path == "/api/spots":
                action = body.get("action")
                name = str(body.get("name", "")).strip()
                if action == "save" and name:
                    if body.get("lat") is None or body.get("lon") is None:
                        raise ValueError("save needs lat and lon (fill the coordinate boxes first)")
                    lat, lon = float(body["lat"]), float(body["lon"])
                    check_latlon(lat, lon)
                    SPOTS[name] = {"lat": lat, "lon": lon}
                    save_spots(SPOTS)
                    self._json({"ok": True, "spots": SPOTS})
                    return
                if action == "delete" and name:
                    SPOTS.pop(name, None)
                    save_spots(SPOTS)
                    self._json({"ok": True, "spots": SPOTS})
                    return
                if action == "load" and name in SPOTS:
                    spot = SPOTS[name]
                    eng.teleport(spot["lat"], spot["lon"])
                    self._json({"ok": True, "state": eng.state(), "spots": SPOTS})
                    return
                self._json({"ok": False, "error": "bad spot request"}, 400)
                return
            self._json({"ok": False, "error": "not found"}, 404)
        except LinkError as exc:
            self._json({"ok": False, "error": str(exc), "state": eng.state()}, 502)
        except Exception as exc:
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}", "state": eng.state()}, 500)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------
def list_simulate_processes() -> list[dict]:
    found = []
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=5)
    except Exception:
        return found
    for line in out.stdout.splitlines():
        if "simulate-location" in line and "pymobiledevice3" in line:
            pid_s, _, cmd = line.strip().partition(" ")
            try:
                found.append({"pid": int(pid_s), "cmd": cmd.strip()})
            except ValueError:
                continue
    return found


def cleanup_stray_processes() -> list[int]:
    killed = []
    for entry in list_simulate_processes():
        try:
            os.kill(entry["pid"], 15)
            killed.append(entry["pid"])
        except Exception:
            continue
    return killed


def quick_tunnel_count(timeout: float = 4.0) -> int | None:
    """How many devices tunneld is publishing, or None if it is not reachable."""
    try:
        async def probe():
            from pymobiledevice3.tunneld.api import TUNNELD_DEFAULT_ADDRESS, get_tunneld_devices

            return await get_tunneld_devices(TUNNELD_DEFAULT_ADDRESS)

        loop = asyncio.new_event_loop()
        try:
            return len(loop.run_until_complete(asyncio.wait_for(probe(), timeout=timeout)))
        finally:
            loop.close()
    except Exception:
        return None


def doctor_report() -> dict:
    report: dict = {"ok": True, "checks": []}

    def add(name: str, ok: bool, detail: str) -> None:
        report["checks"].append({"name": name, "ok": ok, "detail": detail})

    add("python", True, sys.version.split()[0])
    cli = pmd_cli_path()
    add("pymobiledevice3 CLI", bool(cli), cli or "not found in PATH")
    lib_ok = ensure_pmd_importable()
    detail = "not importable"
    if lib_ok:
        import pymobiledevice3

        detail = f"{pmd_version() or 'unknown version'} ({os.path.dirname(pymobiledevice3.__file__)})"
    elif _pmd_error:
        detail = f"DVT classes unavailable -> {_pmd_error}"
    add("pymobiledevice3 DVT API", lib_ok, detail)

    tunneld_devices = None
    if lib_ok:
        async def probe():
            from pymobiledevice3.tunneld.api import TUNNELD_DEFAULT_ADDRESS, get_tunneld_devices

            return await get_tunneld_devices(TUNNELD_DEFAULT_ADDRESS)

        try:
            loop = asyncio.new_event_loop()
            try:
                tunneld_devices = loop.run_until_complete(asyncio.wait_for(probe(), timeout=6))
            finally:
                loop.close()
            add("tunneld", bool(tunneld_devices), f"{len(tunneld_devices or [])} device(s) via 127.0.0.1:49151")
        except Exception as exc:
            add("tunneld", False, f"{type(exc).__name__}: {exc}")

    # Developer Mode is what makes the DVT service appear on iOS 16+
    if lib_ok:
        async def probe_lockdown():
            from pymobiledevice3.lockdown import create_using_usbmux

            ld = await create_using_usbmux()
            out = {"version": getattr(ld, "product_version", "?"), "dev_mode": None, "error": None}
            try:
                out["dev_mode"] = bool(await ld.get_developer_mode_status())
            except Exception as exc:
                out["error"] = f"{type(exc).__name__}: {exc}"
            try:
                await ld.close()
            except Exception:
                pass
            return out

        try:
            loop = asyncio.new_event_loop()
            try:
                info = loop.run_until_complete(asyncio.wait_for(probe_lockdown(), timeout=8))
            finally:
                loop.close()
            if info["dev_mode"] is None:
                add("developer mode", False, f"could not query ({info['error']}) - iOS {info['version']}")
            else:
                add(
                    "developer mode",
                    info["dev_mode"],
                    ("on" if info["dev_mode"] else
                     "OFF -> Settings > Privacy & Security > Developer Mode, then reboot")
                    + f" (iOS {info['version']})",
                )
        except Exception as exc:
            add("developer mode", False, f"{type(exc).__name__}: {exc} (phone connected, unlocked and trusted?)")

    strays = list_simulate_processes()
    add("stray simulate-location processes", not strays, f"{len(strays)} running" + (" -> use --cleanup" if strays else ""))

    eng = STATE.get("engine")
    if eng is not None:
        info = eng.link.describe()
        add("location session", bool(info.get("connected")), json.dumps(info))
    return report


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Walk Tools</title>
<style>
  :root{--bg:#0f1115;--card:#181c22;--line:#2a313b;--txt:#eef2f7;--dim:#9aa4b2;
        --accent:#4d9fff;--ok:#2ecc71;--warn:#f5a524;--bad:#ef4444}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;justify-content:center;padding:18px}
  .app{width:100%;max-width:430px}
  h1{margin:0;font-size:17px;letter-spacing:.2px}
  .top{display:flex;align-items:center;gap:8px;margin-bottom:4px}
  .dot{width:9px;height:9px;border-radius:50%;background:var(--bad);box-shadow:0 0 8px currentColor}
  .dot.ok{background:var(--ok)} .dot.warn{background:var(--warn)}
  .muted{color:var(--dim);font-size:12px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-top:12px}
  .coords{font:600 15px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.2px}
  .row{display:flex;gap:8px;align-items:center}
  .row.wrap{flex-wrap:wrap}
  input[type=text],input[type=number],textarea{width:100%;min-width:0;background:#0c0f13;border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:8px;font:13px ui-monospace,Menlo,monospace}
  textarea{min-height:74px;resize:vertical}
  button{background:#232a33;color:var(--txt);border:1px solid var(--line);border-radius:9px;padding:8px 11px;font-weight:600;font-size:13px;cursor:pointer}
  button:hover{background:#2b333e}
  button.primary{background:var(--accent);border-color:transparent;color:#07101d}
  button.good{background:#1f7a48;border-color:transparent;color:#eafff3}
  button.danger{background:#7a1f22;border-color:transparent;color:#ffecec}
  button:disabled{opacity:.45;cursor:default}
  .pad{width:186px;height:186px;margin:12px auto;border-radius:50%;border:2px solid var(--line);background:
        radial-gradient(circle at 50% 50%,#14181e 0 58%,#101419 58% 100%);position:relative;touch-action:none;user-select:none}
  .pad .axis{position:absolute;background:#232a33}
  .pad .axis.h{left:8px;right:8px;top:50%;height:1px}
  .pad .axis.v{top:8px;bottom:8px;left:50%;width:1px}
  .stick{position:absolute;width:56px;height:56px;border-radius:50%;background:var(--accent);left:65px;top:65px;
         box-shadow:0 6px 18px rgba(0,0,0,.45);transition:background .15s}
  .stick.active{background:#6fb4ff}
  .grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
  .plabel{display:flex;justify-content:space-between;font-size:12px;color:var(--dim);margin:10px 0 4px}
  .pill{font-size:11px;padding:2px 7px;border-radius:999px;background:#222a33;color:var(--dim);border:1px solid var(--line)}
  .log{font:11.5px ui-monospace,Menlo,monospace;color:var(--dim);max-height:130px;overflow:auto;background:#0c0f13;border:1px solid var(--line);border-radius:8px;padding:8px}
  .log div{white-space:pre-wrap;word-break:break-word;margin-bottom:2px}
  .log .error{color:#ff9b9b} .log .warn{color:#ffce7b} .log .info{color:#9fd0ff}
  details summary{cursor:pointer;font-weight:600;font-size:13px;list-style:none}
  details summary::-webkit-details-marker{display:none}
  details summary:before{content:"▸ ";color:var(--dim)}
  details[open] summary:before{content:"▾ "}
  .spot{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:5px 0;border-bottom:1px solid #232a33}
  .spot:last-child{border-bottom:none}
  .spot .n{font-size:13px}
  .err{color:#ff9b9b;font-size:12px;min-height:15px}
  .banner{display:none;margin-top:12px;border:1px solid #7a5b1f;background:#2a2113;color:#ffd89b;border-radius:12px;padding:10px 12px;font-size:12.5px}
  .banner.live{display:block}
  .banner b{font-size:16px;letter-spacing:.4px}
  .ftbar{display:flex;gap:8px;margin:8px 0}
  .plist{max-height:272px;overflow:auto;border:1px solid var(--line);border-radius:10px;background:#0c0f13}
  .place{display:flex;align-items:center;gap:7px;padding:7px 9px;border-bottom:1px solid #1d232b}
  .place:last-child{border-bottom:none}
  .place .meta{min-width:0;flex:1}
  .place .nm{font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .place .sub{font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .place .km{font-size:11px;color:var(--dim);font-variant-numeric:tabular-nums;white-space:nowrap}
  .place button{padding:6px 9px;font-size:12px}
  .tag{display:inline-block;font-size:10px;padding:1px 6px;border-radius:999px;background:#1d2a3a;color:#8fc0ff;border:1px solid #2a3d55;margin-left:5px}
  .tag.saved{background:#1d3a2a;color:#8fe0b0;border-color:#2a553d}
</style>
</head>
<body>
<div class="app">
  <div class="top">
    <span class="dot" id="dot"></span>
    <h1>Walk Tools</h1>
    <span class="pill" id="transport">connecting…</span>
    <span style="margin-left:auto" class="badge pill" id="mode">idle</span>
  </div>
  <div class="muted" id="sub">Start spot is only where you begin — it never pulls you back.</div>

  <div class="card">
    <div class="coords" id="coords">—</div>
    <div class="row" style="margin-top:8px">
      <button onclick="useStart()">Fill start</button>
      <button onclick="useHere()">Fill current</button>
      <button class="danger" style="margin-left:auto" onclick="clearAll()">Clear (real GPS)</button>
    </div>
    <div class="muted" style="margin-top:6px"><span id="walked">0 m</span> sent this session · last jump <span id="jumpLbl">—</span><span id="etaLbl"></span></div>
  </div>

  <div class="banner" id="coolBanner">
    <b id="coolTime">0s</b> teleport cooldown — hold still. Moving now is the exact
    pattern that gets accounts flagged.
    <div class="row" style="margin-top:7px"><button onclick="skipCool()">I understand, skip it</button></div>
  </div>

  <div class="card">
    <div class="plabel"><span>Fast travel — jump to a dense spot</span><span class="pill" id="ftCount"></span></div>
    <div class="ftbar"><input type="text" id="ftSearch" placeholder="search city, spot or tag…"></div>
    <div class="plist" id="ftList"></div>
    <div class="row" style="margin-top:8px">
      <input type="text" id="spotName" placeholder="save current spot as…">
      <button onclick="saveSpot()">Save</button>
    </div>
    <div class="muted" style="margin-top:6px">Coordinates are approximate — <b>map</b> opens the spot in Apple Maps so you can check first. A jump is one giant GPS delta, so the cooldown starts by itself.</div>
  </div>

  <div class="card">
    <div class="pad" id="pad">
      <div class="axis h"></div><div class="axis v"></div>
      <div class="stick" id="stick"></div>
    </div>
    <div class="plabel"><span>Joystick — hold to walk</span><span id="spdLbl">1.2 m/s</span></div>
    <input type="range" id="speed" min="0.4" max="3.3" step="0.1" value="1.2" style="width:100%">
    <div class="muted" style="margin-top:-2px">ceiling 3.3 m/s ≈ 12 km/h — anything higher is not a walk</div>
    <div class="plabel"><span>Step size (m per update)</span><span id="stepLbl">1.0 m</span></div>
    <input type="range" id="stepSize" min="0.5" max="1.5" step="0.1" value="1.0" style="width:100%">
    <div class="row" style="margin-top:8px">
      <label class="muted"><input type="checkbox" id="naturalChk" checked> natural walk (wobble + pauses)</label>
    </div>
    <div class="grid4" style="margin-top:10px">
      <button onclick="hop(0,1)">↑ N</button>
      <button onclick="hop(1,0)">→ E</button>
      <button onclick="hop(-1,0)">← W</button>
      <button onclick="hop(0,-1)">↓ S</button>
    </div>
    <div class="row" style="margin-top:8px">
      <button style="flex:1" onclick="stopMove()">Stop (hold here)</button>
      <button style="flex:1" onclick="reconnect()">Reconnect</button>
    </div>
  </div>

  <div class="card">
    <div class="plabel"><span>Teleport / start spot</span><span class="muted" id="startLbl"></span></div>
    <div class="row"><input type="text" id="latIn" placeholder="Latitude"><input type="text" id="lonIn" placeholder="Longitude"></div>
    <div class="row" style="margin-top:8px">
      <button class="primary" style="flex:1" onclick="goTo()">Teleport</button>
      <button style="flex:1" onclick="walkTo()">Walk to</button>
      <button class="good" style="flex:1" onclick="setStartFromInputs()">Set start</button>
    </div>
    <div class="err" id="err"></div>
  </div>

  <details class="card"><summary>Route (walk a list of points)</summary>
    <div class="muted" style="margin:8px 0">One point per line: <code>lat, lon</code></div>
    <textarea id="routeIn" placeholder="45.432100, -122.437700&#10;45.432300, -122.437300"></textarea>
    <div class="row" style="margin-top:8px">
      <label class="muted"><input type="checkbox" id="loopChk"> loop</label>
      <button class="good" style="margin-left:auto" onclick="startRoute()">Start route</button>
    </div>
    <div class="muted" id="routeStat" style="margin-top:6px"></div>
  </details>

  <details class="card"><summary>Wander (random short steps)</summary>
    <div class="plabel"><span>Radius</span><span id="radLbl">25 m</span></div>
    <input type="range" id="radius" min="5" max="200" step="5" value="25" style="width:100%">
    <div class="row" style="margin-top:8px">
      <button class="good" style="flex:1" onclick="startWander()">Start wander</button>
      <button style="flex:1" onclick="stopMove()">Stop</button>
    </div>
  </details>

  <details class="card"><summary>Log &amp; diagnostics</summary>
    <div class="log" id="log"></div>
    <div class="row" style="margin-top:8px"><button onclick="doctor()">Run doctor</button></div>
    <pre class="log" id="doctorOut" style="margin-top:8px;display:none"></pre>
  </details>
</div>

<script>
const $ = (id) => document.getElementById(id);
let STATE = null, dragging = false, sendingVec = 0;

function fmt(v){ return (v===null||v===undefined) ? "—" : Number(v).toFixed(6); }
function setErr(msg){ $("err").textContent = msg || ""; }

async function api(path, body){
  const opts = body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {};
  const r = await fetch(path, opts);
  let data = {};
  try { data = await r.json(); } catch(e){}
  if (!r.ok || data.ok === false) setErr(data.error || ("HTTP " + r.status));
  else setErr("");
  if (data.state) applyState(data.state);
  if (data.spots) renderSpots(data.spots);
  return data;
}

function applyState(s){
  STATE = s;
  $("coords").textContent = s.lat===null ? "no position yet — set a start spot" : fmt(s.lat) + ", " + fmt(s.lon);
  $("mode").textContent = s.mode || "idle";
  const link = s.link || {};
  $("transport").textContent = (link.kind==="mock" ? "DEMO" : (link.transport||"dvi")) + (link.connected ? " · live" : " · down");
  const dot = $("dot");
  dot.className = "dot " + (link.connected ? "ok" : "warn");
  if (s.start) $("startLbl").textContent = "start " + fmt(s.start[0]) + ", " + fmt(s.start[1]);
  if (s.error) setErr(s.error);
  $("walked").textContent = fmtM(s.walked_m || 0);
  $("jumpLbl").textContent = s.jump_m ? fmtM(s.jump_m) : "—";
  $("etaLbl").textContent = s.eta ? " · " + fmtDur(s.eta) + " left" : "";
  if (typeof s.natural === "boolean") $("naturalChk").checked = s.natural;
  renderCool(s);
  if (s.route && s.route.count) $("routeStat").textContent = `point ${Math.min(s.route.index+1,s.route.count)}/${s.route.count}` + (s.route.loop?" · looping":"");
  if (link.kind === "mock") $("sub").textContent = "DEMO MODE — nothing is being sent to a phone.";
}

function renderSpots(spots){
  const box = $("spots");
  if (!box) return;
  const names = Object.keys(spots||{}).sort();
  if (!names.length){ box.innerHTML = '<div class="muted">none saved yet</div>'; return; }
  box.innerHTML = "";
  for (const n of names){
    const d = document.createElement("div"); d.className = "spot";
    const left = document.createElement("div"); left.className = "n";
    left.textContent = `${n}  ·  ${fmt(spots[n].lat)}, ${fmt(spots[n].lon)}`;
    const right = document.createElement("div"); right.className = "row";
    const load = document.createElement("button"); load.textContent = "Go";
    load.onclick = () => api("/api/spots", {action:"load", name:n});
    const del = document.createElement("button"); del.textContent = "✕"; del.className = "danger";
    del.onclick = () => api("/api/spots", {action:"delete", name:n});
    right.append(load, del); d.append(left, right); box.append(d);
  }
}

/* ---- fast travel ---- */
let LAST_PLACES = [], LAST_SPOTS = {}, COOL_END = 0;

function fmtM(m){
  if (m === null || m === undefined) return "—";
  return m >= 1000 ? (m/1000).toFixed(2) + " km" : Math.round(m) + " m";
}
function fmtDur(sec){
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec/60), s = sec % 60;
  return m + "m" + (s ? " " + s + "s" : "");
}
function distM(lat1, lon1, lat2, lon2){
  const R = 6371000, p1 = lat1*Math.PI/180, p2 = lat2*Math.PI/180;
  const dp = (lat2-lat1)*Math.PI/180, dl = (lon2-lon1)*Math.PI/180;
  const h = Math.sin(dp/2)**2 + Math.cos(p1)*Math.cos(p2)*Math.sin(dl/2)**2;
  return 2*R*Math.asin(Math.sqrt(h));
}
let PLACE_SIG = null, PLACE_ROWS = [], KM_NODES = [];

function placeRows(q){
  const rows = [];
  for (const p of LAST_PLACES){
    if (q && !((p.name + " " + p.region + " " + p.tag + " " + p.note).toLowerCase().includes(q))) continue;
    rows.push({name:p.name, sub:p.region + " · " + p.note, tag:p.tag, lat:p.lat, lon:p.lon, kind:"preset"});
  }
  for (const n of Object.keys(LAST_SPOTS).sort()){
    if (q && !n.toLowerCase().includes(q)) continue;
    const s = LAST_SPOTS[n];
    rows.push({name:n, sub:"saved spot", tag:"saved", lat:s.lat, lon:s.lon, kind:"saved"});
  }
  return rows;
}

function updateKm(state){
  for (let i = 0; i < PLACE_ROWS.length; i++){
    const node = KM_NODES[i];
    if (!node) continue;
    const r = PLACE_ROWS[i];
    node.textContent = (state && state.lat !== null && state.lat !== undefined)
      ? fmtM(distM(state.lat, state.lon, r.lat, r.lon)) : "";
  }
}

function renderPlaces(places, spots, state){
  LAST_PLACES = places || []; LAST_SPOTS = spots || {};
  const q = ($("ftSearch").value || "").toLowerCase().trim();
  const rows = placeRows(q);
  const sig = q + "\u0001" + rows.map(r => r.name + "@" + r.lat).join("\u0001");
  // rebuild only when the set of rows changes: a full rebuild every poll would
  // reset the scroll position and could swallow a click mid-flight
  if (sig !== PLACE_SIG){
    PLACE_SIG = sig; PLACE_ROWS = rows; KM_NODES = [];
    const box = $("ftList");
    box.innerHTML = "";
    $("ftCount").textContent = rows.length + " spots";
    if (!rows.length){
      box.innerHTML = '<div class="muted" style="padding:10px">nothing matches</div>';
      return;
    }
    for (const r of rows){
      const row = document.createElement("div"); row.className = "place";
      const meta = document.createElement("div"); meta.className = "meta";
      const nm = document.createElement("div"); nm.className = "nm"; nm.textContent = r.name;
      const tg = document.createElement("span"); tg.className = "tag" + (r.kind==="saved" ? " saved" : ""); tg.textContent = r.tag;
      nm.append(tg);
      const sub = document.createElement("div"); sub.className = "sub"; sub.textContent = r.sub;
      meta.append(nm, sub);
      const km = document.createElement("div"); km.className = "km";
      const go = document.createElement("button"); go.className = "primary"; go.textContent = "Go";
      go.onclick = () => api("/api/place", {name:r.name, lat:r.lat, lon:r.lon});
      const map = document.createElement("button"); map.textContent = "map";
      map.onclick = () => window.open("https://maps.apple.com/?ll=" + r.lat + "," + r.lon, "_blank");
      row.append(meta, km, go, map);
      if (r.kind === "saved"){
        const del = document.createElement("button"); del.textContent = "✕"; del.className = "danger";
        del.onclick = () => api("/api/spots", {action:"delete", name:r.name});
        row.append(del);
      }
      box.append(row);
      KM_NODES.push(km);
    }
  }
  updateKm(state);
}
function renderCool(s){
  COOL_END = Date.now() + Math.max(0, (s.cooldown_left || 0)) * 1000;
  tickCool();
}
function tickCool(){
  const left = (COOL_END - Date.now()) / 1000;
  const b = $("coolBanner");
  if (!b) return;
  if (left <= 0.2){ b.classList.remove("live"); return; }
  b.classList.add("live");
  $("coolTime").textContent = fmtDur(left);
}
setInterval(tickCool, 200);
function skipCool(){
  if (confirm("Skip the cooldown and risk the account? The jump already happened."))
    api("/api/settings", {enforce_cooldown:false, clear_cooldown:true});
}

async function poll(){
  try {
    const r = await fetch("/api/state"); const d = await r.json();
    applyState(d.state); renderSpots(d.spots); renderPlaces(d.places, d.spots, d.state);
    const log = $("log"); log.innerHTML = "";
    for (const e of d.log.slice().reverse()){
      const div = document.createElement("div"); div.className = e.level;
      div.textContent = `${e.t}  ${e.msg}`; log.append(div);
    }
  } catch(e){ $("dot").className = "dot"; $("transport").textContent = "server offline"; }
}

/* ---- joystick ---- */
const pad = $("pad"), stick = $("stick");
function padMove(ev){
  const r = pad.getBoundingClientRect();
  const cx = r.left + r.width/2, cy = r.top + r.height/2;
  let ox = ev.clientX - cx, oy = ev.clientY - cy;
  const max = r.width/2 - 28, dist = Math.hypot(ox, oy);
  if (dist > max){ ox = ox/dist*max; oy = oy/dist*max; }
  stick.style.left = (r.width/2 + ox - 28) + "px";
  stick.style.top  = (r.height/2 + oy - 28) + "px";
  const nx = ox/max, ny = -oy/max;
  const now = Date.now();
  if (now - sendingVec > 90){ sendingVec = now; api("/api/joystick", {x:nx, y:ny}); }
}
pad.addEventListener("pointerdown", e => { dragging = true; stick.classList.add("active"); pad.setPointerCapture(e.pointerId); padMove(e); });
pad.addEventListener("pointermove", e => { if (dragging) padMove(e); });
function padRelease(){
  if (!dragging) return;
  dragging = false; stick.classList.remove("active");
  stick.style.left = "65px"; stick.style.top = "65px";
  api("/api/joystick", {x:0, y:0});
}
pad.addEventListener("pointerup", padRelease);
pad.addEventListener("pointercancel", padRelease);
pad.addEventListener("pointerleave", e => { if (e.buttons===0) padRelease(); });

/* ---- controls ---- */
function hop(dx, dy){ api("/api/step", {dx, dy, meters: parseFloat($("stepSize").value)}); }
function stopMove(){ api("/api/stop", {}); }
function clearAll(){ if (confirm("Stop simulating and restore real GPS?")) api("/api/clear", {}); }
function reconnect(){ api("/api/reconnect", {}); }
function goTo(){
  const lat = parseFloat($("latIn").value), lon = parseFloat($("lonIn").value);
  if (isNaN(lat) || isNaN(lon)){ setErr("enter a valid latitude and longitude"); return; }
  api("/api/teleport", {lat, lon});
}
function setStartFromInputs(){
  const lat = parseFloat($("latIn").value), lon = parseFloat($("lonIn").value);
  if (isNaN(lat) || isNaN(lon)){ setErr("enter a valid latitude and longitude"); return; }
  api("/api/start", {lat, lon});
}
function useStart(){ if (STATE && STATE.start) { $("latIn").value = fmt(STATE.start[0]); $("lonIn").value = fmt(STATE.start[1]); } }
function useHere(){ if (STATE && STATE.lat!==null) { $("latIn").value = fmt(STATE.lat); $("lonIn").value = fmt(STATE.lon); } }
function startRoute(){
  try {
    const pts = $("routeIn").value.split("\n").map(l => l.trim()).filter(Boolean).map(l => {
      const m = l.split(/[,\s]+/).filter(Boolean).map(Number);
      if (m.length < 2 || isNaN(m[0]) || isNaN(m[1])) throw new Error("bad line: " + l);
      return [m[0], m[1]];
    });
    if (!pts.length){ setErr("add at least one point"); return; }
    api("/api/route", {points: pts, loop: $("loopChk").checked});
  } catch(e){ setErr(e.message); }
}
function startWander(){ api("/api/wander", {enabled:true, radius: parseFloat($("radius").value)}); }
function saveSpot(){
  const name = $("spotName").value.trim(); if (!name){ setErr("name the spot first"); return; }
  const lat = parseFloat($("latIn").value), lon = parseFloat($("lonIn").value);
  if (isNaN(lat) || isNaN(lon)){ setErr("teleport coordinates are empty"); return; }
  api("/api/spots", {action:"save", name, lat, lon});
}
async function doctor(){
  const out = $("doctorOut"); out.style.display = "block"; out.textContent = "checking…";
  try {
    const r = await fetch("/api/doctor"); const d = await r.json();
    out.textContent = d.checks.map(c => (c.ok ? "✓ " : "✗ ") + c.name + ": " + c.detail).join("\n");
  } catch(e){ out.textContent = "doctor failed: " + e.message; }
}

$("speed").addEventListener("input", e => {
  const v = parseFloat(e.target.value); $("spdLbl").textContent = v.toFixed(1) + " m/s"; api("/api/speed", {speed: v});
});
$("stepSize").addEventListener("input", e => {
  const v = parseFloat(e.target.value); $("stepLbl").textContent = v.toFixed(1) + " m"; api("/api/settings", {step: v});
});
$("naturalChk").addEventListener("change", e => api("/api/settings", {natural: e.target.checked}));
$("ftSearch").addEventListener("input", () => renderPlaces(LAST_PLACES, LAST_SPOTS, STATE));
function walkTo(){
  const lat = parseFloat($("latIn").value), lon = parseFloat($("lonIn").value);
  if (isNaN(lat) || isNaN(lon)){ setErr("enter a valid latitude and longitude"); return; }
  api("/api/walkto", {lat, lon});
}
$("radius").addEventListener("input", e => { $("radLbl").textContent = parseInt(e.target.value,10) + " m"; });

$("latIn").value = "45.432075"; $("lonIn").value = "-122.437744";
poll(); setInterval(poll, 800);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    global VERBOSE, PORT, HOST

    parser = argparse.ArgumentParser(description="iOS location toolkit: walk, teleport, routes, wander.")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--udid", default=None, help="target device UDID when several are connected")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--doctor", action="store_true", help="print diagnostics and exit")
    parser.add_argument("--cleanup", action="store_true", help="kill stray simulate-location processes and exit")
    parser.add_argument("--cli-fallback", action="store_true", help="skip the DVT library and drive the CLI")
    parser.add_argument("--simulate-device", action="store_true", help="demo mode, no iPhone needed")
    parser.add_argument("--start-lat", type=float, default=DEFAULT_START_LAT)
    parser.add_argument("--start-lon", type=float, default=DEFAULT_START_LON)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    VERBOSE = args.verbose

    # run under the interpreter that actually has pymobiledevice3 (pipx/venv installs)
    if not args.simulate_device and not args.cli_fallback:
        maybe_reexec(sys.argv[1:] if argv is None else argv)

    if args.cleanup:
        killed = cleanup_stray_processes()
        print(f"killed {len(killed)} stray process(es): {killed}" if killed else "no stray simulate-location processes")
        return 0

    if args.doctor:
        ensure_pmd_importable()
        report = doctor_report()
        for check in report["checks"]:
            print(("PASS " if check["ok"] else "FAIL ") + check["name"] + ": " + check["detail"])
        return 0 if all(c["ok"] for c in report["checks"]) else 1

    link = build_link(args)
    engine = Engine(link, args.start_lat, args.start_lon)
    STATE["engine"] = engine

    PORT = args.port
    HOST = args.host
    try:
        httpd = Server((HOST, PORT), Handler)
    except OSError as exc:
        print(f"cannot listen on {HOST}:{PORT} -> {exc}")
        print("another copy may already be running; try --port 8766")
        return 1

    url = f"http://{HOST if HOST not in ('0.0.0.0','::') else '127.0.0.1'}:{PORT}"
    log("info", f"listening on {url}")
    print(f"Walk Tools {VERSION} -> {url}")
    print(f"start spot: {args.start_lat}, {args.start_lon}")
    print(f"fast travel: {len(PLACES)} presets in the UI (+ your saved spots)")
    if link.kind == "dvt":
        devices = quick_tunnel_count()
        if devices:
            print(f"tunneld: {devices} device(s) reachable")
        elif devices == 0:
            print("tunneld: running but lists 0 devices -> unlock/trust the phone, check Developer Mode")
        else:
            print("tunneld: not reachable -> run 'sudo pymobiledevice3 remote tunneld' in another terminal")
        print("(session opens on the first movement; run --doctor if it fails)")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        try:
            engine.clear()
        except Exception:
            pass
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
