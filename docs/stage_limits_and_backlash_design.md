# Stage soft limits, driver-side backlash compensation, and switch-safe moves

Status: design (not yet implemented)
Scope: `MAST_unit` — `src/stage.py` (the fold-mirror translation stage driver) and
`common/config/stage.py` (the values the driver reads).
Related: GitHub issue #442 (stage overshoots `min` into the lower limit switch); #412
(move waits for *stop*, not *arrival*); the two XILab controller profiles
`src/stage_config_for_observations.cfg` and `src/stage_config_to_release_limit_switch.cfg`
(stale, kept only as a record of prior manual setup).

## 1. Motivation

The stage is a Standa **8MT173-20DCE2** motorized translation stage (20 mm travel per the
Standa model designation; DC motor with an integrated encoder — the `DCE2` suffix, confirmed
live by `EngineType=DC`), driven by a Standa 8SMC USB controller over a COM port, configured
as a **DC servo with an encoder** (`EngineType=DC`, `DriverType=INTEGRATE`,
`Feedback_type=ENCODER`). Two problems motivate this work:

1. **Controllers drift.** Reading two live controllers (mast05, mast08) showed 137 of 163
   settings identical but 26 differing — including, critically, the controller's **antiplay
   (play-compensation) enable flag**: ON on mast05, OFF on mast08. The rest were sub-0.5 %
   speed/accel/border jitter from independent manual setup. There is today no single,
   authoritative, version-controlled notion of how a stage should be configured, so each
   controller carries whatever was last entered in XILab.

2. **The controller's own backlash compensation traps the stage on the limit switch (#442).**
   When `ENGINE_ANTIPLAY` is enabled, a *downward* (from-above) move runs
   `Antiplay` steps **past** the target before returning, so the final approach is always
   upward. The measured distance is `Antiplay = 3300` steps (mast05) / `3291` (mast08). On a
   move to `min` (~100), that overshoot reaches `100 − 3300 = −3200`, past the physical lower
   limit switch (observed tripping at −1987…−2062), so the controller stops at the switch with
   `MVCMD_ERROR` **before** the return leg and the stage sits jammed there. This is not a `min`-only
   bug: any from-above move whose target is within ~3300 of the switch is exposed, and
   `move_absolute` only range-checks against the soft zero while `move_relative` has **no**
   range check at all.

The fix is to move the relevant behavior into the **driver** — where it is one consistent,
unit-testable implementation across the fleet — and to reduce the controller to a few
reconciled-and-asserted values.

### Measured facts this design rests on (session of 2026-12-01/02)

| Fact | Value | Source |
|---|---|---|
| Stage model | **8MT173-20DCE2** (DC + encoder, 20 mm) | config DB — `Config().get_unit().stage.model`; uniform across mast00–mast08 |
| Antiplay distance (overshoot) | **3300** steps (mast05), 3291 (mast08) | live `get_engine_settings` |
| Antiplay enabled? | mast05 **yes**, mast08 **no** | live `EngineFlags & ENGINE_ANTIPLAY` |
| Lower switch trips at | ~**−1990 … −2062** | unit logs (mast01/02/03) |
| Usable travel in command units | ~0 … ~**335000** | live `get_edges_settings` (L≈6600, R≈334900) |
| `BorderFlags.BORDER_IS_ENCODER` | **clear** on mast08 | live `get_edges_settings` |
| Encoder placement | motor-side (can't see screw backlash) | `Position`≈`EncPosition` lockstep |

A consequence of the last row: the **true mechanical play cannot be measured electronically**
(the encoder is upstream of the screw backlash). So `backlash_distance` is a chosen value,
not a measured one — we take the fleet's existing ~3300 as a conservative figure (presumably
≥ the real play, with margin). Because the driver *clamps* its own overshoot (see §6), a
generous distance is safe.

Note on the model: an earlier draft of this note named the stage `8MT167-25` (25 mm) from a
stale XILab `[Stage]` section. The config DB is authoritative and says `8MT173-20DCE2` for
every production unit (mast00–mast08); the `8MT167-25LS-MEn1` is a different stage that only
the workshop unit `mastw` carries. The driver maps each model to an FCU version
(`8MT173-20DCE2`→v2, `8MT167-25LS-MEn1`→v1; `src/stage.py:375`), and the per-FCU-version defaults
follow from that. No design number changes — they are all measured in command units, not derived
from a datasheet.

## 2. Goals and non-goals

**Goals**
- A single, authoritative travel range the driver validates every move against (soft limits).
- The stage can never be *commanded* onto a limit switch, so it cannot get stuck pressing one.
- Backlash compensation done **in the driver**, on **from-above approaches only**, structurally
  switch-safe.
- A small, explicit set of **critical controller values** reconciled into the controller at
  init — writing EEPROM **only when a value actually differs** from our config.
- A move that stops short of its target is reported as a **failure**, not a success (#412), so
  bad state never propagates to the caller.

**Non-goals**
- Normalizing cosmetic controller values (the sub-0.5 % speed/accel jitter) — not worth the
  EEPROM wear or the sync burden.
- Measuring the true mechanical play (not possible with the motor-side encoder; out of scope).
- **Automatic switch-release / self-recovery** — dropped. A tripped switch is surfaced as a
  failure for the existing move-error handling, not silently auto-corrected (§7).
- Changing the homing reference or the physical wiring.

## 3. Where each value lives (the three tiers)

| Tier | Values | Mechanism |
|---|---|---|
| **A. Controller-reconciled** | antiplay enable = **off**; `BorderFlags.BORDER_IS_ENCODER` = **clear**; `Feedback_type` = ENCODER; `MicrostepMode`; `StepsPerRev`; `home_standoff` | Read at init; **write EEPROM only if different** (§5). These must live in the controller and must be identical fleet-wide. |
| **B. Controller-asserted (read-only)** | `EngineType` (DC), `DriverType` (INTEGRATE), `Encoder CountsPerTurn`, **protection ratings** (critical current/voltage/temperature) | Read at init; **warn loudly on mismatch, never auto-write** — a difference means wrong hardware/provisioning (or, for ratings, values we have not yet pinned from the datasheet), and a blind write could drive the motor wrongly. |
| **C. Driver-internal** | `travel_min`, `travel_max`, `backlash_distance`, `park_position` | **Pure driver constants, keyed by FCU version** (v1/v2), as today. The stage **model** (from config, `stage.model`) defines the FCU version via the existing `match` (`src/stage.py:375`); so the lookup is **model → FCU version → values**. **No config override.** Never written to the controller. |

Antiplay-off (tier A) is the **precondition** for driver-side antiplay: if the controller
also antiplays, the two overshoots compound and the switch bug returns worse. That is why the
enable flag is the one behavioral value we insist on reconciling.

`BORDER_IS_ENCODER` (tier A) is cleared so the driver routes onto its own per-model travel
limits rather than the controller's stored borders: `stage.py` branches on exactly this bit
(`src/stage.py:407`) and takes the model-defaults else-branch when it is clear. We clear
**only** this bit; `BORDER_STOP_LEFT` / `BORDER_STOP_RIGHT` are left as found.

### The maintained config set (proposed defaults)

The driver holds these defaults as **constants, keyed by FCU version** (v1/v2), as today. The stage
**model** — read live from config (`stage.model`) — defines the FCU version via the existing
`match self.conf.model` (`src/stage.py:375`: `8MT167-25LS-MEn1`→v1, `8MT173-20DCE2`→v2; unknown →
non-operational), and the values then follow from the FCU version. There is **no config override**:
the only stage-config inputs the driver reads are `model` (which resolves the FCU version) and the
two fields that already exist on `StageConfig` — `presets` (sky/spec targets) and `close_enough`
(the arrival/settle tolerance). The defaults below are not in config.

```
# Tier C — driver-internal defaults, keyed by FCU version (the model resolves the version); the authority for movement validation and antiplay
travel_min        : int    # lowest commandable position (soft floor); INDEPENDENT of the park.
#                            The post-home zero sits ~home_standoff above the switch (Section 4),
#                            so travel_min >= 0 is inherently clear of it. Recommend 0 (or a small margin).
travel_max        : int    # highest commandable position; safely BELOW the upper switch
park_position     : int    # the 'min' park target; ANY value in [travel_min, travel_max]
#                            (50, 100, 1000, ...). Freely configurable; gets no special-casing (Q3).
backlash_full     : int   = 3300   # antiplay overshoot cap (steps): ~the play, with margin
backlash_low_frac : float = 0.30   # below the cap, overshoot is this fraction of the target
# Effective overshoot for a move to target T (Q5):
#   backlash_distance(T) = backlash_full                 if T >  backlash_full
#                          round(backlash_low_frac * T)   if T <= backlash_full
# Self-switch-safe: overshoot bottom = T - backlash_distance(T) is > 0 for every T > 0
#   (= 0.70*T for T <= 3300; = T - 3300 for T > 3300), so it never nears the lower switch,
#   and full compensation (d = 3300) applies to every precision target (T > 3300).

# Tier A — reconciled into the controller at init (write EEPROM only if different)
antiplay_enabled  : bool  = False          # ENGINE_ANTIPLAY must be OFF (driver owns antiplay)
border_is_encoder : bool  = False          # edges_settings.BorderFlags: clear BORDER_IS_ENCODER so the
#                                            driver uses its per-model travel limits, not the controller's
#                                            stored borders (stage.py else-branch). STOP_LEFT/STOP_RIGHT left as found.
feedback_type     : str   = "ENCODER"      # normal operation feedback mode
microstep_mode    : int   = 9              # 1/256; the step<->distance mapping
steps_per_rev     : int   = 200
home_standoff     : int   = 2000           # HomeDelta: homing backs off this far from the switch
#                                            and zeroes THERE, so the switch sits at -home_standoff.
#                                            Pinned fleet-wide to 2000 (live was 2004/2004/2000) so
#                                            'position N' is the same physical place everywhere (Section 4).
#                                            Fixed-reconcile: written if the controller differs; NOT
#                                            re-measured per home (unlike XILab's set_zero script).

# Tier B — asserted only (warn on mismatch, never written)
engine_type       : str   = "DC"
driver_type       : str   = "INTEGRATE"
encoder_cpt       : int                    # whatever the installed encoder reports
critical_current  : int                    # Maximum_ratings.* protection thresholds --
critical_voltage  : int                    #   assert-only until canonical datasheet values
critical_temp     : int                    #   are confirmed (Q4)
```

`travel_min` / `travel_max` / `park_position` are expressed in the controller's **command
units** (what `command_move` takes — the fine ~0…335000 range), not millimetres, and are
defined **per FCU version** (v1/v2), which the model resolves (§3). Concrete numbers are chosen
empirically (§4) and validated on one unit before fleet rollout.

## 4. The coordinate frame: the standoff defines zero

**Homing's standoff is what sets position 0.** `command_home` drives to the lower switch, then
moves `HomeDelta` (the "standoff") off it and zeroes **there**. Therefore:

> position 0 = the standoff point, and the physical switch sits at position **`−home_standoff`**.

Every other position — `travel_min`, `park_position`, `travel_max` — is measured from that
zero. So `park` and the standoff are not in tension; they are points on the same ruler. A park
at 100 clears the switch by `100 + home_standoff`.

The live standoff is **~2000** (`HomeDelta` = 2004 on mast00, 2004 on mast05, 2000 on mast08) —
*not* the 500 in the stale `..._to_release_limit_switch.cfg`. It is **pinned to 2000** fleet-wide. That is exactly why the switch
trips at ~−2000 and why the old antiplay overshoot to −3200 reached it. The practical upshot:
**position 0 already sits ~2000 steps above the switch**, so any `travel_min ≥ 0` is clear of it
by that buffer, for *any* park value.

**This is why `home_standoff` is reconciled (tier A).** It drifted (2004 vs 2000); **pinning it
fleet-wide to 2000** makes "position N" mean the *same physical place* on every unit — which is the
consistency this whole design is after. Without it, `park = 100` lands at slightly different
physical spots per controller. The standoff must still clear the switch; 2000 is comfortably
above the ~70-count trip band and matches the value that reliably clears it today — it is **not**
shrunk (a tiny standoff could zero while the switch is still active).

Soft-limit values (in command units, per FCU version — the model resolves the version; the values
below are **FCU-v2**, for `8MT173-20DCE2`):
- `travel_min` = **0** (the post-home zero), or a small positive margin. Independent of the park.
- `travel_max` = **334,900** — the measured live right border. The old FCU-v2 constant 343544
  is too high and is retired here.

Both must be **confirmed on real hardware** (home, then creep toward each end and read where the
ender trips) before trusting them fleet-wide. The controller's own `edges` are read at init as a
drift check, but **our config wins** — we do not derive the range from the controller, and
clearing `BORDER_IS_ENCODER` (§3, §5) routes the driver onto its per-model limits regardless of
the stored `LeftBorder`/`RightBorder` (`src/stage.py:407` else-branch). So the controller's
reported `LeftBorder ≈ 6617` — which does not square with moves reaching 100 and overshooting to
−2000 — **does not affect us**; the design relies on our own floor plus the standoff buffer.

## 5. Controller reconciliation at init — write only on difference

At stage startup, after the device opens and before it is declared operational:

```
for each tier-A value V with config target T:
    current = read V from the controller (get_<struct>_settings)
    if current != T:
        record (V, current, T) as a pending change
if any pending changes:
    for each affected settings struct:
        read the whole struct, set the changed field(s), set_<struct>_settings(...)   # preserves siblings
    command_save_settings()      # ONE EEPROM write for the whole reconciliation
    log each (V: current -> T) at INFO
else:
    log "stage config already matches" at DEBUG     # no EEPROM write at all
for each tier-B value: if current != expected: log WARNING (no write)
```

Key points:

- **EEPROM is written only when at least one tier-A value is wrong, and then exactly once**
  (`command_save_settings` has limited write endurance — never save on a clean boot).
- `set_*_settings` writes a **whole** struct, so each change is read-modify-write to avoid
  clobbering sibling fields. For `BorderFlags` specifically, reconciliation clears **only** the
  `BORDER_IS_ENCODER` bit and preserves `BORDER_STOP_LEFT` / `BORDER_STOP_RIGHT` as found.
- This is idempotent: a second boot finds everything matching and writes nothing.
- Tier B never writes; a mismatch there is surfaced as a loud warning for a human/provisioning
  to resolve (e.g. a controller that comes back configured as a stepper, or with the wrong
  encoder) — it is not something the app should silently "correct."
- If a reconciliation write fails, the stage refuses to come up operational and says why.

## 6. Soft limits and driver-side backlash compensation

All absolute and relative moves funnel through `move_absolute(position)` (presets call it, and
`move_relative` resolves `target = current + amount` then joins the same path). The validation
and antiplay live **there**, once, covering every caller.

For a move to target **T**, with freshly-read current position **C**:

1. **Validate.** Reject unless `travel_min ≤ T ≤ travel_max`, with a clear error. (This closes
   the `move_relative` no-check gap and the `move_absolute` soft-zero-only gap.)
2. **Already there.** If `|C − T|` ≤ tolerance, no-op success (existing `close_enough`).
3. **From below (`C ≤ T`).** Direct `command_move(T)`. No antiplay — the approach already
   finishes upward, so the screw backlash is taken up in the consistent direction.
4. **From above (`C > T`).** Two legs, finishing upward:
   - overshoot **d = backlash_distance(T)** = `backlash_full` if `T > backlash_full`, else
     `round(backlash_low_frac · T)` (Q5).
   - pre-position **P = max(T − d, travel_min)**
   - `command_move(P)`, wait for **arrival**, then `command_move(T)`, wait for **arrival**.

**Why this cannot trip the switch.** With the controller's own antiplay **off** (tier A), a
command lands where sent — no hidden overshoot. Two independent safeguards then apply: (a) the
Q5 formula keeps the overshoot bottom `T − d` **> 0** for every `T > 0` (`0.70·T` below the cap,
`T − 3300` above it), so the pre-position never nears the switch on its own; and (b) the
`travel_min` clamp guarantees every emitted command is `≥ travel_min`. So the driver **cannot
command the stage onto the switch** — a structural guarantee, not a margin estimate.

**Near the bottom.** The formula already shrinks `d` for small targets, and full compensation
(`d = 3300`) applies to every target `> 3300` — which is every precision position (spec,
mid-travel). Below that only the park region remains, where repeatability is irrelevant, so the
small antiplay leg a low park gets (≤ `0.30·park` steps) is harmless. The park is **not**
special-cased, and `travel_min` is **not** tied to it (Q3): the formula plus the `travel_min`
clamp handle any target — park at 50, 100 or 1000 — uniformly and switch-safely.

**Direction under uncertainty.** The from-above/below decision needs a fresh, settled `C`
(see #150: `position` reads can be stale). If `C` is uncertain, the safe default is to **treat
the move as from-above** (do the antiplay) — never skip it wrongly — and the clamp keeps it
safe regardless.

**Abort between legs.** If aborted after the down-leg, the mirror rests at `P` (≥ `travel_min`,
so safe) but short of `T`; the move reports **incomplete**, not success.

## 7. Verify arrival, not just stop

Backlash's two-leg move, and any honest error reporting, require knowing the stage **arrived**,
not merely **stopped**. Today `_move_stage`/the acquirer conclude on *stop*, so a switch-hit is
logged as "stage now at −2062 ('min')" and the acquisition proceeds with the mirror in the
wrong place (#412). The move path must gate completion on `|position − target| ≤ tolerance`; a
stop far from target is a **loud failure**, handled by the existing move-error path
(`_clear_mvcmd_error` and the normal error reporting) and propagated up so the caller (e.g. the
acquirer) does not proceed on bad state. There is **no** automatic switch-release (§2 non-goals):
with prevention structural (§5–§6), a switch-hit means something is wrong that a human should
see, not something the driver should quietly home away.

## 8. Interactions and contracts

- **Live config.** Every tier-C value is read through the component's live `conf` property at
  point of use, never cached in `__init__` (the #214 gotcha; `tests/test_config_is_live.py`
  enforces this at the AST level). A multi-step move may bind `conf = self.conf` once at entry
  (stable within one configuration generation) and use that view for the whole move.
- **Activity flags.** Antiplay is internal to a move; it runs under the existing
  `StageActivities.Moving` / `Homing` flags. No new activity-flag member is needed, so no
  cross-repo `common/activities.py` change (and none of its append-only hazards).
- **No new endpoints.** This changes the internals of `move_absolute` / `move_relative` /
  `move_to_preset` and the init path; the HTTP surface is unchanged, so no
  `docs/adding-an-endpoint.md` update and no contract-test impact beyond the move internals.
- **Homing untouched** by this design.

## 9. Testing (off-hardware first)

All of §5, §6 and §7 are unit-testable with the existing fake-stage pattern (no hardware):

- **Reconciliation**: a fake controller returning assorted settings → assert writes happen
  **only** for differing tier-A values, `save_settings` called **once** when any differ and
  **never** when all match, tier-B mismatches warn without writing. In particular, assert
  `BORDER_IS_ENCODER` is cleared while `BORDER_STOP_LEFT` / `BORDER_STOP_RIGHT` are preserved.
- **Soft limits**: `move_absolute`/`move_relative`/`move_to_preset` reject out-of-range targets;
  `move_relative` with a large negative `amount` is now rejected (was unguarded).
- **Backlash**: from-below → single move, no overshoot; from-above → two legs ending upward;
  low target → pre-position clamped to `travel_min` (asserts the emitted commands are never
  `< travel_min`); abort after leg 1 → reports incomplete, rests at `P`.
- **Direction under stale position** → defaults to antiplay (from-above).
- **Arrival check**: a stop short of target → reported as a failure, not success (#412).

On-hardware validation (one unit, then fleet): confirm `travel_min`/`travel_max` against where
the enders actually trip; confirm a from-above move to `park_position` no longer approaches the
switch.

## 10. Phasing

1. **Config + reconciliation** (tier A/B/C schema; init read-compare-write-once, including
   clearing `BORDER_IS_ENCODER`; assertions). No behavior change to moves yet; lands the
   consistency and the antiplay-off precondition.
2. **Soft limits + arrival check** (§6, §7) at the move chokepoints. Closes the `move_relative`
   gap and makes a switch-hit loud. Safe on its own.
3. **Driver-side backlash** (§6.4) once antiplay-off is reconciled fleet-wide (so no double
   overshoot during rollout).

Each phase is independently useful and independently testable.

## 11. Decisions

1. **Antiplay-off** — RESOLVED: reconcile via **app EEPROM write** (write-if-different, §5).
   Antiplay-off is **tier A**.
2. **`travel_min`/`travel_max`** — RESOLVED: **per FCU version** (v1/v2), as today; the config
   `stage.model` resolves the FCU version (existing `match`, `src/stage.py:375`). For FCU-v2
   (`8MT173-20DCE2`), `travel_max = 334,900` — the measured live right border, retiring 343544.
3. **`park_position` antiplay** — RESOLVED: **no special-casing; `travel_min` is independent of
   the park.** The Q5 formula + `travel_min` clamp handle any target generically (park = 50, 100,
   1000, ...); a low park gets a small, harmless antiplay leg. `travel_min` is a fixed soft floor
   (recommend 0). Related: `home_standoff` is added to tier A, **pinned to 2000** (fixed-reconcile,
   not re-measured), so the whole coordinate frame — and thus every limit/park value — is
   consistent fleet-wide (Section 4).
4. **Protection ratings** (`Maximum_ratings.*`) — RESOLVED: **tier B** (assert-only, never
   written); revisit only if canonical datasheet values are later adopted.
5. **`backlash_distance`** — RESOLVED: target-dependent — `3300` if `T > 3300`, else
   `round(0.30 · T)`. Self-switch-safe (overshoot bottom `> 0` for all `T > 0`); full
   compensation for every precision target (`T > 3300`), graceful partial degradation only in
   the park region.
6. **Encoder-border enforcement** — RESOLVED: clear **only** `BORDER_IS_ENCODER` (tier A); leave
   `BORDER_STOP_LEFT` / `BORDER_STOP_RIGHT` as found. The driver then uses its per-model travel
   limits (`src/stage.py:416` else-branch), not the controller's stored borders. **Measured on
   mast00 (§12):** encoder-borders *are* enforced (a toward-move truncates at the border with
   `MVCMD_ERROR` + a virtual edge, both L and R) **but an active encoder border blocks homing**
   (the descent halts at the border and sets a false `IS_HOMED`). So `IS_ENCODER` must stay clear
   for homing to work — which settles the "constrain non-driver clients (XILab) via encoder-borders"
   idea: **rejected**, because it breaks homing; software validation in the driver is the path. (If
   ever revisited, encoder-borders would have to be a driver-owned backstop toggled off around
   every home.)
7. **Auto-release on switch-hit** — RESOLVED: **dropped**. A stop-short is reported as a failure
   (#412 arrival check, §7) and handled by the existing move-error path; the driver does not
   auto-home off a tripped switch.

## 12. Hardware validation (mast00, 2026-12-07)

Measured on a live production FCU-v2 controller (`8MT173-20DCE2`, COM11), read-only plus bounded
moves in [+10000, +50000]; every setting restored, **no EEPROM save**:

1. **Homing & frame.** The stage homes cleanly in ~5.5 s; after `command_home` → `command_zero`,
   home = 0 and the lower switch sits at ≈ **−2000** (standoff ≈ 2004). Confirms §4.
2. **Switch active band is wide** — the lower switch stayed active from ≈ −2016 up to below −872,
   so a standoff must be ≳ ~1150 to clear it. **2004 clears it; 100 would not** — confirms pinning
   `home_standoff` at ~2000 rather than shrinking it (§4, Decision 3).
3. **Antiplay OFF ⇒ from-above moves land exactly.** Downward moves to 30000 and 10000 reached
   target with **zero dip below** (no controller overshoot) — the Tier-A antiplay-off precondition
   for driver-side backlash (§6).
4. **Encoder-borders are enforced** — with `IS_ENCODER` + `STOP`, a toward-move **truncates at the
   border** (left: stopped ~19996 for a move to 10000; right: ~40002 for a move to 50000), each with
   a latched `MVCMD_ERROR` and the matching virtual edge; recovery = `command_stop` then a move
   **away**. Symmetric L/R.
5. **An active encoder border blocks homing** — with `LeftBorder=20000` set, `command_home` halted
   at the border (~19999, `MVCMD_ERROR`) and never reached the physical switch, yet reported
   `IS_HOMED=True` (a false home). Removing the border let a clean re-home reach the switch and zero.
   (This is the basis for the Decision 6 rejection of encoder-border enforcement.)

Still unmeasured: the **real upper ender** position (we did not creep to the top switch), so
`travel_max = 334,900` remains the live right-border figure, hardware-to-confirm.
