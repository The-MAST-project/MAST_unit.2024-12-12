This repository contains the 'unit' part of the **MAST** project.  It needs the `MAST_common` repo as a sibling clone (`<top>/common/`, reached through the venv's `mast.pth` — not a submodule; see `DECISIONS.md` 2026-08-06)

The software controls a **MAST** unit which includes:
* An EDGE class computer
* A managed DLI power switch
* A PlaneWave L550 mount
* A PlaneWave Hedrik focuser
* A PlaneWave covers unit
* A Standa translating stage
* A ZWO ASI294MM camera

Provides (via FastAPI) `autofocus` and `acquisition` interfaces

**Adding or changing an HTTP endpoint: read [docs/adding-an-endpoint.md](docs/adding-an-endpoint.md) first.**
The surface is declared rather than discovered, so registration refuses a handler that
declares nothing -- the guide covers the declaration, the preflight ordering, what the
envelope does for you, and which checks refuse what.

## Running the service

Operator procedure: [Running a unit](https://github.com/The-MAST-project/MAST/wiki/Running-a-unit).

```
python app.py [--log-level DEBUG]
```

`app.py` splits into three pieces, and the split matters if you import it:

- `start_supporting_processes()` starts PWI4, PWShutter and ps3cli and waits up to 30 s
  for PWI4 to answer. Called from `main()` only. **Importing `app` starts nothing.**
- `create_app(unit)` builds the FastAPI app — exception handlers, CORS, the favicon
  route — and mounts the unit router plus every component router the unit managed to
  build. Called with no argument it returns the bare app, which is what a schema-only
  or test caller wants. A component that failed to build has **no routes**, deliberately:
  the schema is not a contract about which components exist, and `/unit/status` is where
  a caller learns which one failed and why (`DECISIONS.md` 2026-08-31).
- `main()` validates the configuration, builds the `Unit`, calls the other two, and
  hands the app to uvicorn.

There is no module-level `app` object: an app needs a `Unit`, and building one needs
Windows, the device drivers and Mongo. `uvicorn app:app` therefore does not work —
use `python app.py`, or `create_app()` if you are constructing one yourself.

`Imager.startup()` walks the guide camera's PnP parent chain once a session and logs
the verdict on one line in the unit log: `usb-link=SuperSpeed|HighSpeed|unknown
chain="…"` at INFO, and `DEGRADED usb-link=HighSpeed …` at WARNING when a USB 2.0 hub caps
the link. `DEGRADED` is the tag for any degradation that is not a fault; the line format
is pinned in `tests/test_usb_link.py`. It never fails startup (`DECISIONS.md` 2026-09-27).

The cool-down watcher logs the cooler's verdict the same way, once per cool-down:
`cooler=regulating temp=… set-point=… power=… after=…s` at INFO when the sensor reaches the
set point, `DEGRADED cooler=stalled … rate=…C/min` at WARNING when it stops cooling short of
it (it fell less than `COOLING_STALL_MIN_DROP_DEGREES` over `COOLING_STALL_WINDOW_SECONDS`,
judged after the first window), and `DEGRADED cooler=unreached …` at WARNING when it is still
short of it after `COOLING_SLOW_WARNING_SECONDS`, the backstop. The line format is pinned in
`tests/test_cooler_verdict.py`. After either degraded verdict it logs `imager: cooling issue logged, proceeding with normal
operation`, ends `CoolingDown` with the cooler left on, and the imager becomes operational.
The watcher keeps reading the camera: a sensor that gets there late is logged
`cooler=regulating`. Every frame carries `COOLOK`, the latest verdict as a FITS boolean (`T`
the sensor reached the set point, `F` it did not); a frame taken before any verdict, or with
the cooler switched off, has no `COOLOK`.

The mount's 2 s poll guards against a runaway axis (MAST_unit#435). An axis whose setpoint
velocity has stayed below `RUNAWAY_SETPOINT_AT_REST_DEGS_PER_SECOND` for
`RUNAWAY_PERSISTENCE_SECONDS` and that still moves faster than `RUNAWAY_SPEED_DEGS_PER_SECOND`
trips it: the unit logs `DEGRADED mount-runaway=axis<N> speed=… source=… at-rest-for=…s` at
WARNING, disconnects the mount (logging an ERROR if an axis reads back still enabled), aborts
the unit and ends every mount activity. A runaway is a
fault rather than a degradation, and carries the tag so the fleet's degradation scraper
reports it. The mount then reads not operational, with the trip first in
`why_not_operational`, until a home ends at rest, which logs `mount-runaway=at-rest` at INFO.
Nothing is refused meanwhile, and a service restart forgets the trip. The replay recordings
are in `tests/data/mount_runaway/`.

## Tests

`tests/` holds a pytest suite that drives the real connector code with mocked
collaborators — no PHD2 process, no hardware, no Mongo. The component modules
bind `win32com`, pyximc and pyzwoasi at import; where those are absent,
`tests/conftest.py` stubs them (`tests/fakes/`), so the suite runs on any
platform. CI runs it on `windows-latest`, where the real modules load. Install
`requirements-dev.txt` into the venv, then from the repo root:

```
python -m pytest tests/ -v
```

`test_app_factory.py` covers `create_app()` without importing a component module.
It pins the three defects that made the HTTP surface untestable — routers mounted
only under `__main__`, processes spawned at import, and a `lifespan` that reached
for a global the `__main__` block happened to bind.

`test_response_envelope.py` covers invariant 4 of the endpoint contract (#42):
every routed handler returns a `CanonicalResponse`, with refusals as `errors`.
It builds components with `object.__new__` and gives them only the state the
path under test reads — the method under test is always the real one — and
drives two cases through a real FastAPI app to pin the wire shape.

`test_pixel_grid.py` pins the plate solver's binned/full-frame coordinate
convention. Its companion integration test, which runs astrometry.net against a
sample frame, is the one test outside this suite: it lives in `src/solvers/tests/`
and is run by hand, because it needs `solve-field` and the index set and launches
processes that `tests/conftest.py` blocks. See `src/solvers/tests/README.md`.

MAST_common carries its own platform-independent suite, run from its own clone
(`<top>/common/tests/`). It is a sibling of this repo, not a submodule.

### Static contract checks

The endpoint contract's static half (#52) is a set of pure AST passes that need no hardware,
no Mongo and no app fixture, and so run on any platform. Each asks a question about the shape
of the source that running the code cannot answer.

They live in `tests/contract/`, and CI runs them with the rest of the suite (`pytest tests/`),
so a violation reddens the pull request that introduces it. Nothing outside the directory
imports them and they import nothing outside themselves.

```bash
python -m pytest tests/contract -q     # ~2 s, any platform, no hardware
```

The runtime half is separate and is not optional: `common.endpoints.add_api_route` raises
`UndeclaredEndpointError` on a handler that declares nothing, so an undeclared route fails at
import whether or not anyone has run the checks.

The per-module list of what each one refuses lives in
[docs/adding-an-endpoint.md](docs/adding-an-endpoint.md#the-checks-and-what-each-one-refuses),
kept there rather than duplicated here — and that guide is the entry point for adding a route,
not just an index of the checks.

**It is maintained by hand, and nothing checks it.** The test that asserted the guide named
every check module and every `Tier` was withdrawn — a test over prose fails for the wrong
reasons — so adding, removing or re-scoping a check, or adding a tier or a completion form,
means editing the guide in the same change. Nothing compares the two.

Each carries a `KNOWN_*` dict of the violations present today, keyed to the issue that owns
fixing them. Only a **new** finding fails; an entry that has stopped being true is reported in
pytest's warnings summary, so landing a fix means reading that summary and removing the entry it
just made stale. Every detector also runs over a synthetic source with a known answer, so a
broken detector cannot pass by finding nothing.

What this suite deliberately does *not* enforce, and when the CI gate is worth dropping, is in
[docs/adding-an-endpoint.md](docs/adding-an-endpoint.md).
