# Stage soft limits, driver-side backlash compensation, and switch-safe moves

Status: design (not yet implemented)
Scope: `MAST_unit` — `src/stage.py` (the fold-mirror translation stage driver) and
`common/config/stage.py` (the values the driver reads).
Related: GitHub issue #442 (stage overshoots `min` into the lower limit switch); #412
(move waits for *stop*, not *arrival*); the two XILab controller profiles
`src/stage_config_for_observations.cfg` and `src/stage_config_to_release_limit_switch.cfg`
(stale, kept only as a record of prior manual setup); the Standa factory profile
`src/Standa/ximc-2.13.6/ximc/python-profiles/STANDA/8MT173-20DCE2.py`.

## 1. Motivation

The stage is a Standa **8MT173-20DCE2** motorized translation stage (20 mm travel; DC motor with
an integrated encoder — the `DCE2` suffix, confirmed live by `EngineType=DC`), driven by a Standa
8SMC USB controller over a COM port. It positions the **fold mirror** that steers the beam. Two
problems motivate this work:

1. **Controllers drift.** Reading live controllers (mast05, mast08) showed 137 of 163 settings
   identical but 26 differing — including, critically, the controller's **antiplay
   (play-compensation) enable flag**: ON on mast05, OFF on mast08. There is today no single,
   authoritative, version-controlled notion of how a stage should be configured.

2. **The controller's own backlash compensation traps the stage on the limit switch (#442).**
   When `ENGINE_ANTIPLAY` is enabled, a *downward* (from-above) move runs `Antiplay` steps
   **past** the target before returning. The measured distance is `Antiplay = 3300` (mast05) /
   `3291` (mast08). On a move to `min` (~100), that overshoot reaches `100 − 3300 = −3200`, past
   the physical lower switch (~−2000), so the controller stops at the switch with `MVCMD_ERROR`
   **before** the return leg and the stage sits jammed. `move_absolute` only range-checks the soft
   zero; `move_relative` has **no** range check at all.

The fix moves the behavior into the **driver** — one consistent, unit-testable implementation —
and reduces the controller to a few reconciled-and-asserted values, **with the controller enforcing
our travel limits as a backstop** for any non-driver client (Option B, §3, Decision 6).

### Measured facts this design rests on

| Fact | Value | Source |
|---|---|---|
| Stage model | **8MT173-20DCE2** (DC + encoder, 20 mm) | config DB; uniform mast00–mast08 |
| Antiplay distance | **3300** (mast05) / 3291 (mast08) / 3291 (Standa profile) | live + Standa profile |
| Lower switch trips at | ≈ **−2000** (trips ~−2016, releases below −872) | mast00 live (§12) |
| Standa factory soft borders | `LeftBorder=6639`, **`RightBorder=334911`** | Standa profile `8MT173-20DCE2.py` |
| Physical **upper** switch | **> 345,000** (free travel confirmed to 345k; switch beyond) | mast00 live (§12) |
| `HomeDelta` (standoff) | **2000** (Standa profile; live 2004/2004/2000) | Standa profile + live |
| Encoder placement | motor-side (can't see screw backlash) | `Position`≈`EncPosition` lockstep |

A consequence of the last row: the **true mechanical play cannot be measured electronically**, so
`backlash_distance` is a chosen value — we take the fleet's existing ~3300 as a conservative figure.
Because the driver *clamps* its own overshoot (§6), a generous value is safe.

## 2. Goals and non-goals

**Goals**
- A single authoritative travel range the **driver** validates every move against (soft limits).
- The stage can never be *commanded* onto a limit switch.
- The **controller** also enforces our limits as a soft-border backstop, so a *non-driver* client
  (XILab, or a driver bug) is stopped above the physical switch (Option B).
- Backlash compensation done **in the driver**, **from-above only**, structurally switch-safe.
- Critical controller values **reconciled** at init — EEPROM written **only when a value differs**.
- A move that stops short of its target is a **failure**, not a success (#412).

**Non-goals**
- Normalizing cosmetic controller values (sub-0.5 % speed/accel jitter).
- Measuring the true mechanical play (not possible with the motor-side encoder).
- **Automatic switch-release / self-recovery** — dropped; a tripped switch is a loud failure (§7).
- Reconciling `MicrostepMode` / `StepsPerRev` — **dropped**: stepper fields, vestigial on a
  DC+encoder stage (position is encoder-defined), so we neither force nor assert them.

## 3. Where each value lives (the three tiers)

| Tier | Values | Mechanism |
|---|---|---|
| **A. Controller-reconciled** | antiplay enable = **off**; `Feedback_type` = ENCODER; `home_standoff` = **2000**; **encoder soft-borders** `LeftBorder=0` / `RightBorder=334911` with `BORDER_IS_ENCODER` **set in operation**, toggled **off around every home**, cleared best-effort on shutdown | Read at init; **write EEPROM only if different** (§5). Identical fleet-wide. |
| **B. Controller-asserted (read-only)** | `EngineType` (DC), `DriverType` (INTEGRATE), `Encoder CountsPerTurn`, **protection ratings** | Read at init; **warn on mismatch, never auto-write** — a difference means wrong hardware/provisioning. |
| **C. Driver-internal** | `travel_min`, `travel_max`, `backlash_distance`, `park_position` | **Pure driver constants, keyed by FCU version** (v1/v2); the config `stage.model` resolves the version (`src/stage.py:375`). **No config override.** Never written to the controller. |

Antiplay-off (tier A) is the **precondition** for driver-side antiplay: if the controller also
antiplays, the two overshoots compound and #442 returns worse.

**Encoder soft-borders (Option B).** We set `BORDER_IS_ENCODER` with `LeftBorder`/`RightBorder` at
our travel limits so the controller stops *any* client at the soft border, above the physical
switch. The mast00 tests (§12) pin two facts that shape this:
- An active encoder border **blocks homing** (the descent halts at the border with a false
  `IS_HOMED`). So the home path **toggles `IS_ENCODER` off**, homes, zeroes, moves back into range,
  then sets it on again (§5).
- A border-hit is a **hard `MVCMD_ERROR` + virtual edge**, recoverable by stop + move-away. So the
  **borders sit *outside* the driver's own soft limits** (inner/outer split, below) — the driver
  never trips its own border; only a non-driver client does.
- `IS_ENCODER` is **cleared best-effort on `Component.shutdown()`** so a later XILab session can
  home. It won't run on a hard kill (e.g. a second click on VS Code's Stop); the next startup's reconcile
  re-establishes it. An XILab home with borders still set fails *obviously* and is self-clearing
  (verified §12) — a benign footgun.

### The maintained config set (driver constants, per FCU version)

The driver holds these as constants keyed by FCU version; `stage.model` resolves the version
(`8MT173-20DCE2`→v2, `8MT167-25LS-MEn1`→v1; unknown → non-operational). The only stage-config the
driver reads is `model` (resolves the version), plus the existing `presets` and `close_enough`.

```
# Tier C — driver-internal soft limits (INNER), per FCU version. Values shown are FCU-v2.
travel_min        : int   = 1000     # driver soft floor (inner); ~3000 above the switch
travel_max        : int   = 334000   # driver soft ceiling (inner); > max fleet preset 326427
park_position     : int   = 1100     # the 'min' preset: retracts the fold MIRROR FULLY OUT OF THE
#                                      FRAME (fully clear of the optical path). Any value in
#                                      [travel_min, travel_max]; reachable from above (§6).
backlash_full     : int   = 3300     # antiplay overshoot cap (steps): ~the play, with margin
backlash_low_frac : float = 0.30     # below the cap, overshoot is this fraction of the target
# Effective overshoot for target T:  d(T) = 3300 if T > 3300 else round(0.30 * T)
#   pre-position P = max(T - d(T), travel_min)  -> never below travel_min, so switch-safe.

# Tier A — reconciled into the controller at init (write EEPROM only if different)
antiplay_enabled  : bool  = False    # ENGINE_ANTIPLAY OFF (driver owns antiplay)
feedback_type     : str   = "ENCODER"
home_standoff     : int   = 2000     # HomeDelta (Standa profile); switch sits at -home_standoff.
#                                      Pinned fleet-wide; fixed-reconcile, NOT re-measured per home.
# encoder soft-borders (OUTER backstop) -- set in operation, toggled off around home:
is_encoder        : bool  = True     # BORDER_IS_ENCODER during operation (off around home; off on shutdown)
left_border       : int   = 0        # = home; just below travel_min; 2000 above the switch
right_border      : int   = 334911   # Standa factory RightBorder; just above travel_max

# Tier B — asserted only (warn on mismatch, never written)
engine_type       : str   = "DC"
driver_type       : str   = "INTEGRATE"
encoder_cpt       : int                # whatever the installed encoder reports (64 on this model)
critical_current  : int                # Maximum_ratings.* protection thresholds -- assert-only
critical_voltage  : int                #   until canonical datasheet values are confirmed
critical_temp     : int
```

All positions are the controller's **command units** (= encoder counts), not millimetres.

## 4. The coordinate frame and the enforced values

**Homing's standoff sets position 0.** `command_home` drives to the lower switch, then moves
`HomeDelta` off it and we `command_zero` **there**. So **position 0 = the standoff point; the lower
switch sits at `−home_standoff` ≈ −2000.** Every other position is measured from that zero. The
standoff is **pinned to 2000** fleet-wide (tier A), so "position N" is the same physical place on
every unit; it must clear the switch's ~1150-wide active band, so it is **not** shrunk (§12).

The **driver soft limits** (inner) sit *inside* the **controller encoder-borders** (outer), so the
driver operates strictly within the borders and never trips one; a non-driver client that strays is
caught at the border, still well above the physical switch:

```
   command units (= encoder counts)        frame: HOME = 0        (schematic, not to scale)
   ▲ up
  > 345,000  ━━━━━━━  PHYSICAL UPPER SWITCH         hardware hard stop (free travel to 345k; switch beyond)
    334,911  ───────  RightBorder  (encoder)        CONTROLLER backstop  ◄ Standa factory profile
    334,000  ╌╌╌╌╌╌╌  travel_max                    DRIVER soft ceiling (rejects targets above)
    326,427  · · · ·  highest fleet preset (mast01 spec)
    308,820  · · · ·  spec preset (mast00)
    190,000  · · · ·  sky  preset (mast00)
        ⋮
      1,100  ◆         MIN / park preset  — mirror fully OUT of the frame
      1,000  ╌╌╌╌╌╌╌  travel_min                    DRIVER soft floor (rejects below; backlash clamps here)
          0  ═══════  HOME / zero  ≡  LeftBorder     home_standoff=2000 → zero here; CONTROLLER lower backstop
      ~ −872 · · · ·  lower switch releases (clear above here)
     ~−2,000  ━━━━━━━  PHYSICAL LOWER SWITCH         hardware hard stop (trips ~−2,016)
   ▼ down

   ━ hardware limit switch   ─ controller encoder border (Option B)   ╌ driver soft limit
   ═ home/zero   ◆ preset   · reference
```

Notes:
- `travel_max = 334,000` sits just inside Standa's factory `RightBorder = 334,911` and above the
  fleet's highest preset (mast01 `spec = 326,427`). The **physical** upper switch is a hard backstop
  beyond 345,000 (§12) — we never drive to it.
- `LeftBorder = 0` is the controller's lower backstop (= home, 2000 above the switch, clear of the
  ~−872 active band). It is **below** `travel_min = 1000` deliberately, so the driver's clamped
  pre-position (which bottoms at `travel_min`) never sits on the border. This is a **deliberate
  departure from Standa's conservative `LeftBorder = 6639`**, to allow a low park (mirror fully out).

## 5. Controller reconciliation at init — write only on difference

At stage startup, after the device opens and before it is declared operational:

```
# 1. clear IS_ENCODER first (an active encoder border blocks homing, §12)
# 2. reconcile tier-A scalars (antiplay off, feedback ENCODER, home_standoff) write-if-different
# 3. home -> zero  (establishes frame: home=0, switch=-home_standoff)
# 4. move into range (>= travel_min)         # so enabling the border can't instantly violate
# 5. write LeftBorder/RightBorder and set IS_ENCODER  (the Option-B backstop, in the fresh frame)
# tier-A EEPROM save happens at most ONCE, only if some tier-A scalar differed
for tier-B value: if current != expected: log WARNING (no write)
```

Key points:
- **EEPROM is written only when a tier-A value is wrong, and then exactly once**
  (`command_save_settings` has limited endurance — never save on a clean boot).
- `set_*_settings` writes a **whole** struct → read-modify-write to preserve siblings. For
  `BorderFlags`, set `BORDER_IS_ENCODER` and leave `BORDER_STOP_LEFT`/`RIGHT` as found.
- Because `command_zero` re-frames the counters on every home, the `LeftBorder`/`RightBorder` must
  be **(re)written after the zero** — the border values are only meaningful in the post-home frame.
- The border is **toggled off around every home** (clear → home → zero → move into range → set),
  and cleared best-effort on `Component.shutdown()`.
- Tier B never writes; a mismatch is a loud warning. A failed reconcile write ⇒ non-operational.

## 6. Soft limits and driver-side backlash compensation

All moves funnel through `move_absolute(position)` (presets call it; `move_relative` resolves
`target = current + amount` then joins). Validation and antiplay live **there**, once.

For a move to target **T**, with freshly-read current position **C**:

1. **Validate.** Reject unless `travel_min ≤ T ≤ travel_max`. (Closes the `move_relative` no-check
   gap and the `move_absolute` soft-zero-only gap.)
2. **Already there.** If `|C − T| ≤ close_enough`, no-op success.
3. **From below (`C ≤ T`).** Direct `command_move(T)` — the approach already finishes upward.
4. **From above (`C > T`).** Two legs: `P = max(T − d(T), travel_min)`; `command_move(P)`, wait for
   **arrival**, then `command_move(T)`, wait for **arrival**.

**Why this cannot trip the switch or the border.** With controller antiplay **off**, a command
lands where sent (verified §12). The `travel_min` clamp guarantees every emitted command is
`≥ travel_min = 1000`, which is **above** `LeftBorder = 0` and ~3000 above the switch. So the driver
can neither command the stage onto the switch **nor trip its own encoder border** — structural, not
a margin estimate.

**Near the bottom.** For the park (T=1100): `d = round(0.30·1100) = 330`, `P = max(770, 1000) =
1000` — the two-leg move bottoms at `travel_min` (clamp binds), 1000 above the border. The backlash
take-up shrinks to 100 counts there, which is fine: the park is a stow (repeatability irrelevant),
and full compensation (`d = 3300`) applies to every precision target `T > 3300`.

**Direction under uncertainty.** If `C` is uncertain (stale read, #150), default to **from-above**
(do the antiplay); the clamp keeps it safe regardless.

**Abort between legs.** If aborted after the down-leg, the mirror rests at `P` (≥ `travel_min`); the
move reports **incomplete**, not success.

## 7. Verify arrival, not just stop

Backlash's two-leg move and honest error reporting require knowing the stage **arrived**, not merely
stopped. A stop short of target — a switch/border hit or a persistent stall — used to be logged as
"stage now at −2062 ('min')" while acquisition proceeded with the mirror wrong (#412). Two halves,
both now in place:

- **Detection (driver).** `ontimer` ends a move only when `|position − target| ≤ close_enough`. A stop
  short with `MVCMD_ERROR`, or stationary off-target past a bounded re-nudge (`MAX_MOVE_NUDGES`),
  records `Stage.move_error` (also surfaced in `why_not_operational`) and ends the `Moving` activity.
  `move_error` is **not a lockout**: it clears when the next move is commanded and on any arrival
  (including the already-there `close_enough` branch), and move commands gate on `detected`/`connected`,
  not `operational`, so a recovery move is always commandable.
- **Refusal (every consumer).** Each path that moves the stage to a preset and then assumes it got
  there now refuses to proceed on a refused **or** stopped-short move: the acquirer (`_move_stage`,
  the FCU-v2 mirror-out/SPEC phases), `autofocusing._run_autofocus` (→ Sky),
  `focus_on_star._position_stage` (→ Sky/Spec) and `flux_metering._position_folding_mirror` (→ SPEC).

There is **no** automatic switch-release (§2): a stop-short means something a human should see.

## 8. Interactions and contracts

- **Live config.** `stage.model`, `presets`, `close_enough` are read through the live `conf`
  property, never cached in `__init__` (#214; `tests/test_config_is_live.py`). Per-FCU-version
  numeric defaults are driver constants.
- **Activity flags.** Antiplay/border-toggle run inside a move/home under existing
  `StageActivities.Moving` / `Homing` — no new `common/activities.py` member.
- **No new endpoints.** Internal changes to `move_absolute`/`move_relative`/`move_to_preset` and the
  init/home path; HTTP surface unchanged.
- **Homing** gains the `IS_ENCODER` toggle (clear before, set after + rewrite borders), otherwise
  unchanged.

## 9. Testing (off-hardware first)

All of §5–§7 are unit-testable with the fake-stage pattern:

- **Reconciliation**: all-match ⇒ no writes, no save; a differing tier-A scalar ⇒ its struct
  written, `save_settings` **once**; tier-B mismatch ⇒ WARNING only; unknown model ⇒ non-operational.
- **Border toggle**: home path clears `IS_ENCODER` before `command_home`, sets it (with
  `LeftBorder`/`RightBorder`) only after `command_zero` and a move into range; `shutdown()` clears it.
- **Soft limits**: `move_absolute`/`move_relative`/`move_to_preset` reject out-of-range (incl.
  `move_relative` with a large negative `amount`).
- **Backlash**: from-below → single move; from-above → two legs ending upward, no emitted command
  `< travel_min`; low park → clamp binds; abort after leg 1 → incomplete at `P`.
- **Arrival check**: a stop short of target → failure, not success (#412).

On-hardware (validated on mast00, §12): frame/standoff, antiplay-off landing, border enforcement +
home-blocking. Still to confirm per-unit at rollout: that each unit homes and parks clear.

## 10. Phasing

1. **Config + reconciliation** (tier A/B/C constants; init clear→reconcile→home→zero→set-borders;
   assertions). No move-behavior change; lands antiplay-off + the border backstop.
2. **Soft limits + arrival check** (§6, §7) at the move chokepoints.
3. **Driver-side backlash** (§6) once antiplay-off is reconciled fleet-wide.

Each phase is independently useful and testable.

**Status (2026-12-07):** all three phases are implemented and validated on mast00 (MAST_unit#448),
together with the §7 arrival check wired into all four stage-preset consumers (acquirer, autofocus,
focus_on_star, flux_metering).

## 11. Decisions

1. **Antiplay-off** — RESOLVED: tier A, reconcile via write-if-different EEPROM (§5).
2. **`travel_min`/`travel_max`** — RESOLVED: **per FCU version**; `stage.model` resolves the version.
   FCU-v2 (`8MT173-20DCE2`): `travel_min = 1000`, `travel_max = 334,000` (inner), just inside the
   controller borders 0 / 334,911 (Standa factory `RightBorder`). The physical upper switch is
   > 345,000 (§12), so `travel_max` is not switch-limited; it clears the max preset (326,427).
3. **`park_position`** — RESOLVED: **1100**, the 'min' preset that retracts the mirror **fully out
   of the frame**. No special-casing; the backlash clamp keeps any park switch-safe (§6).
   `home_standoff` pinned to **2000** (tier A, fixed-reconcile).
4. **Protection ratings** — RESOLVED: **tier B** (assert-only).
5. **`backlash_distance`** — RESOLVED: `d(T) = 3300 if T>3300 else round(0.30·T)`; `P = max(T−d,
   travel_min)`. Self-switch-safe; full compensation for every precision target.
6. **Encoder-border enforcement (Option B)** — RESOLVED: **adopt it.** Set `BORDER_IS_ENCODER` with
   `LeftBorder=0` / `RightBorder=334,911` (outer backstop, inside which the driver's 1000/334,000
   soft limits sit), **toggled off around every home** (an active border blocks homing, §12) and
   **cleared best-effort on `shutdown()`**. This gives a controller-side backstop for non-driver
   clients (and against driver bugs) above the physical switch. The XILab footgun is benign: a home
   with borders set fails obviously and self-clears (§12). We **deviate from Standa's `LeftBorder =
   6639`** down to 0 to allow a low park. `MicrostepMode`/`StepsPerRev` are **dropped** from the
   reconcile (vestigial on a DC+encoder stage).
7. **Auto-release on switch-hit** — RESOLVED: **dropped**. A stop-short is a failure (#412, §7),
   handled by the existing move-error path.

## 12. Hardware validation (mast00, 2026-12-07)

Measured on a live production FCU-v2 controller (`8MT173-20DCE2`, COM11), read-only plus bounded
moves; every setting restored, **no EEPROM save**:

1. **Homing & frame.** Homes cleanly in ~5.5 s; after `command_home` → `command_zero`, home = 0 and
   the lower switch ≈ **−2000** (standoff ≈ 2004). Confirms §4.
2. **Switch active band is wide** — active from ≈ −2016 up to below −872, so a standoff must be
   ≳ ~1150 to clear it: **2000 clears, 100 would not** — confirms pinning `home_standoff` ~2000.
3. **Antiplay OFF ⇒ from-above moves land exactly** — downward moves to 30000 and 10000 reached
   target with **zero dip below**. The precondition for driver-side backlash (§6).
4. **Encoder-borders are enforced** — `IS_ENCODER` + `STOP`: a toward-move **truncates at the
   border** (left ~19996 for a move to 10000; right ~40002 for a move to 50000) with a latched
   `MVCMD_ERROR` + virtual edge; recovery = `command_stop` then move away. Symmetric L/R. This is
   the backstop Option B relies on.
5. **An active encoder border blocks homing** — `LeftBorder=20000` set: `command_home` halted at the
   border (~19999, `MVCMD_ERROR`), never reached the switch, and set a **false `IS_HOMED`**. So the
   home path must toggle `IS_ENCODER` off (§5).
6. **Upper end** — the stage ran **freely to 345,000** with no `RIGHT_EDGE` (the stale 334889 and
   retired 343544 are dormant with `IS_ENCODER` clear). Standa's factory `RightBorder = 334,911` is
   the intended usable top; the **physical** upper switch is beyond 345,000. → `travel_max = 334,000`
   (inside 334,911), `RightBorder = 334,911`.
7. **XILab with borders set (human-driven test)** — pressing *Go home* in XILab errored **obviously**
   (Home shown red, stopped at the border, left-limit marker on, **no** "homed" indicator) and
   **self-cleared** on the next move-away (no manual clear). XILab also **preserved** our RAM border
   settings across its session. ⇒ the Option-B XILab footgun is benign.

8. **Phases 2–3 end-to-end (full unit app, same controller).** With the driver running: a from-above
   move to the `min` preset went two-leg — `190000 → 1100 (via 1000)` → "reached pre-position 1000,
   final approach to 1100" — landing **exactly** at 1100; a from-above `move_relative` likewise
   (`101100 → 51100 via 47800`); from-below moves were single-leg. An out-of-range `move_relative`
   (`−5000` at 1100, target −3900) was **refused by the driver** (`out of range: 1000 <= position <=
   334000`), not left to the border. The encoder-border was enabled after home and cleared on
   `shutdown()` (both logged). The full unit test suite — including the §7 stop-short checks for all
   four consumers — passes on mast00 (real Windows + ximc).
