@../common/CLAUDE.md

# MAST_unit — Claude Guidance

Per-unit telescope-hardware backend. Runs on each unit machine (`mast01`…`mast20`). Imports `MAST_common` as `common`, which is cloned as a **sibling** of this repo in the flat layout (`<top>/common/`, `<top>/unit/`) and put on `sys.path` by the `mast.pth` the provisioning writes into the venv. It is no longer a submodule.

## Running

```bash
cd src
python app.py   # role + identity come from the bootstrap config file
                # (/etc/wis/config.toml, or C:\WIS\config.toml on Windows);
                # set MAST_CONFIG to point elsewhere for dev/tests
```

VS Code's Stop button runs the full unit shutdown (covers closed) through `"onTerminate": "KeyboardInterrupt"` in the "MAST unit" launch configuration. Keep that line: without it, Stop kills the process with the covers as they are. See README, *Running the service*.

## Adding or changing an endpoint

Read `docs/adding-an-endpoint.md` first. The HTTP surface is declared at the definition site, and `common.endpoints.add_api_route` refuses a handler that declares nothing — so that file is the difference between a route that registers and an `UndeclaredEndpointError` at import.

**Update it in the same change; nothing checks it.** The test that asserted the guide named every check module and every `Tier` was withdrawn — a test over prose fails for the wrong reasons. So adding a `Tier` or a completion form, or changing what any static check enforces, means editing the guide's corresponding table in the same commit.

The static checks themselves live in `tests/contract/` and run in CI with the rest of the suite, so a violation reddens the pull request that introduces it. When you add or remove a module there, update the guide's table in the same change — nothing compares them.

## Gotchas

### Never copy a configuration value into an instance attribute
The unit reads its configuration **live**: `Unit.unit_conf` is a property over `Config().get_unit()`, each component's `conf` is a property over its section, and `MAST_common` keys the accessor memo on the configuration *generation*, so a property is a dict probe rather than a rebuild. Writing `self.x = self.conf.y` in `__init__` — or via a local, which is how #214 happened — opts that one value out of it silently: the operator edits it, sees no effect, and reasons from a run that used the old value.

- Read through the property at the point of use. For a multi-step operation, bind `conf = self.unit.unit_conf` **once at entry** — within one generation an accessor returns the same object, so that is a stable view for the whole operation, by design.
- Read-modify-write goes through `Config().update_unit()`, which mutates a private deep copy and re-reads before returning. Never assign into anything reached through `unit_conf`: accessors are memoized per generation, so the edit would be shared with every other reader and then silently reverted.
- A binding that genuinely cannot change without reconstructing the component (a COM object, a driver identity, a `RepeatTimer` period) goes in `CONSTRUCTION_TIME` in `tests/test_config_is_live.py` **with its reason**, or stays a local. Every entry must still match a real site.

`tests/test_config_is_live.py` enforces all of it at the source level (AST, so it runs off a unit) and drives each live attribute across a configuration change.

### `solve-field` needs lapack on PATH
Any Windows-side wrapper around the cygwin `solve-field.exe` must prepend **both** `C:\cygwin64\bin` **and** the POSIX path `/usr/lib/lapack` to `PATH` before spawning the solver:

```python
env["PATH"] = r"C:\cygwin64\bin" + os.pathsep + "/usr/lib/lapack" + os.pathsep + env.get("PATH", "")
```

Without `/usr/lib/lapack`, the `removelines` step imports numpy, fails to load `cyglapack-0.dll`, and the solve dies with a numpy `ImportError` and no `.solved` marker. Reference: `src/solvers/mastrometry.py`.

### ps3cli `--server` requires a star catalog at boot
`ps3cli.exe --server` validates a catalog on startup and exits (code 2) if absent. The minimal catalog that satisfies boot is `<cat>\UC4\Index.UC4` (may be empty) plus non-empty `<cat>\Orca\Orca0025.orc`, `StarOrca0025.orc`, `DistOrca0025.orc`. Set machine-scope `PS3CLI_DIR` and `PS3CLI_CATALOG` env vars so the app finds `ps3cli.exe` and its catalog whichever account runs it. The unit process is started by hand under the VS Code debugger as `mast`; no MAST Windows service is registered on any unit, and provisioning deletes any it finds.

### Mount offsetting: settle on the channel you commanded, never on `is_moving`
Plate-solve corrections are commanded in the **RA/DEC sky frame** (`mount_offset(ra_add_arcsec=…` / `ra_add_gradual_offset_arcsec=…`). The old wait loop tracked completion on the **axis0/axis1** offset accumulators (`while ra_progress < 1 or dec_progress < 1`, reading `offsets.axis0_arcsec/axis1_arcsec.gradual_offset_progress`) and then fell back to `while mount.is_moving`. That **worked, but not reliably** — two durable traps to preserve:

- **`gradual_offset_progress` is signed by offset direction** — it ramps `0 → ±1.0` (and may overshoot past `|1|`), so ramp-complete is `abs(progress) >= 1.0`. The old unsigned `progress < 1` test never releases a negative-direction ramp (`-1 < 1` stays true). See `_gradual_ramp_complete` in `src/mount.py`.
- **`Mount.is_moving` is a slew detector, not a settle gate** — it is `axis0/axis1 rms_error` following-error: True during slews/homing/parking, but **False during tracking and the small offsets the servo keeps up with**, and it is recomputed on a timer so a `while is_moving:` entered right after a move can read a stale pre-move `False`. It cannot gate a post-offset settle.

The fix settles via `Mount.wait_until_settled(SettleMode.SLEW | OFFSET_STEP | OFFSET_GRADUAL, channels=("ra","dec"))` — tracking the channels actually commanded with the signed-progress test (or `is_slewing` for slews), guarding the start-of-move race with a grace window, then doing a final following-distance settle.

## Project-wide LLM guidance

Cross-repo LLM guidance for MAST lives in the **`mast-claude-config`** repo (`github.com/The-MAST-project/mast-claude-config`) — the overarching home for project-wide instructions (shared coding standards, team working-style, global environment facts), deployed into `~/.claude/` by its `setup.sh`. Keep repo-specific guidance in this file; put genuinely cross-repo guidance there. See `mast-claude-config/CLAUDE.md` for what belongs where.
