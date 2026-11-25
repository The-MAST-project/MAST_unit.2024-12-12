# MAST Unit -- Architecture Decisions

---

## [2026-11-29] Autofocus accepts a solution whose sweep brackets focus; `max_tolerance` only warns

**Why:** ps3cli's `tolerance` is the depth of focus, `sqrt(0.05) * d0 / sqrt(a)`, not an
error on the vertex (#237). Gating on it rejected every broad V-curve however well measured
(mast03, 2026-11-27: five fits at 22332 +- 24, all rejected) and passed a fit whose vertex lay
outside its own sweep (mast01, 2026-11-26: 23460 saved as known-good, about 385 ticks from
focus).

**What:** team decision, 2026-11-29. Confined to `autofocusing.py`.
- `focus_solution_problem` is the gate: reject a missing or NaN `tolerance`, a vertex outside
  the sampled range, or the smallest stars at either end of the sweep (which also rejects fewer
  than three valid samples). On the 17 recorded fits of 2026-09-14 and 2026-11-26/27 it trusts
  exactly the ones the nights' outcomes endorse.
- `autofocus.max_tolerance` stays in the schema; exceeding it logs a warning and the solution is
  accepted. No MAST_common or database change.
- `start_autofocus` defaults `ticks_per_step` and `number_of_images` to the unit's
  `autofocus.spacing` and `autofocus.images`; the hard-coded 50 and 5 hid them.
- Retries are unchanged: each re-runs the same sweep around the start position, so a sweep that
  misses focus still misses it on every try. Moving the sweep between tries is left for later.
- The dormant PWI4 path in `unit.py` is untouched and still gates on `max_tolerance`.

**Implications:** a run that does not bracket focus fails and restores the focuser, as before;
the operator widens or moves the sweep. No R-squared or edge-rise threshold: the calibration
path's (0.85, 1.25) were tuned for HFD over wider sweeps and would reject 8 of 11 good ps3cli
fits.

## [2026-11-29] A cooler that cannot reach its set point is a degradation, not a hang

**Why:** mast04's guide camera has a broken sensor that sits near 30 C against a 5.0 C set point.
The cool-down watcher logged `DEGRADED cooler=unreached` after 900 s and kept `CoolingDown` up
for the rest of the session, so the imager and the unit read not operational at every service
start. On 2026-11-26 and 2026-11-27 a hand patch on the unit skipped the wait so mast04 could
observe. MAST_unit#436.

**What:** the watcher detects a stall: past the first `COOLING_STALL_WINDOW_SECONDS` (60 s), a
sensor above the set point plus tolerance that fell less than `COOLING_STALL_MIN_DROP_DEGREES`
(0.5 C) over the last window logs `DEGRADED cooler=stalled … rate=…C/min`. A fixed deadline,
`COOLING_SLOW_WARNING_SECONDS` (600 s), stays as the backstop and logs `DEGRADED
cooler=unreached`. After either verdict `do_cool_down` logs `imager: cooling issue logged,
proceeding with normal operation` and ends `CoolingDown`; the cooler stays on. A cooler falling
at 0.5 C/min or faster is not released by the stall rule; one falling slower is, as stalled. A sensor that
reaches the set point still holds the imager until it does: the full wait on a working camera
is kept for consistent frames (team decision, 2026-11-29). The verdict needs a reading from the
same poll, so a stale reading cannot release the imager, and it no longer shares its once-only
flag with the no-reading warning, which had suppressed it. After the release the watcher keeps
reading the camera, and a sensor that gets there late is logged `cooler=regulating`. Each
cool-down has a token, so a watcher whose cool-down was ended (cooler off, disconnect) or
replaced stops instead of applying its deadline to the next one, and a re-arm of a cooler whose
cool-down is still watched (a re-run `startup`, PHD2's guide-path re-arm) does not start another
wait. The latest verdict is kept on the imager (`cooler_reached_set_point`, cleared when
the cooler is switched off) and every frame carries it as `COOLOK` (`imaging.fits_cards`, on
both the PHD2 and the ZWO/ASCOM write paths), beside the existing `CCD-TEMP` and `SET-TEMP`.

**Implications:** a unit with a dead cooler is operational about two minutes after start (a
60 s grace, then one 60 s window), and its frames say they were taken warm. The 600 s backstop catches a cooler that
keeps falling fast enough not to stall but has still not arrived (1 C/min from 20 C). Healthy units reached 5 C in
0-170 s over 2026-10-19 to 2026-11-28 (mast01-03 and mast05, about 90 starts). The stall
constants were checked on cold starts of mast01-05 on 2026-11-29 (5 C set point): healthy
coolers fell 3.7-4.2 C/min and arrived at 148-151 s; mast01 (bottoms at 9.0 C) stalled at 329 s
and mast04 (flat near 32 C) at 197 s. The sensor reads in steps of about 0.4 C, so 0.5 C is the
floor for the drop. A cooler released warm
logs `cooler=regulating` if it gets there later, and `COOLOK` turns `T`. After a release the watcher polls the camera for the rest of the
session, at `imager.temp_check_interval`. An earlier suggestion to become operational at
10-15 C, above the set point, was considered and set aside. `COOLOK` reflects the cool-down's
verdict; regulation lost after it is still MAST_unit#375.
## [2026-11-18] Source selection in the solver (off | shadow_only | full); the fit order stays 1
## [2026-11-25] Original against selective: the harness, and the result against Gaia

**Why:** the selective stage had been compared with the original only through the residuals of the stars each fit used, which favour
the fit with fewer, nearer stars. The question is which is closer to the truth, and what it costs.

**What:** `tools/compare_solver_modes.py` solves each frame that has a stored shadow model for its `STAGEPOS` in both stages through
`MastrometryDotNet` (the selective one handed the stored model), and reports time per step, the stars used, and the position
difference; `--build-store` detects one model per stage position into the run's own folder (never the machine's store).
`source_survey._solve_via_solver` takes an optional `shadow`, and reads `result.selection` with `getattr` (an `original` solve has
none, which made `--via-solver --solver-modes original` fail on every frame). Scored against Gaia DR3 with
`gaia_accuracy_survey.py analyse`.

**Result (mast08, 48 mast02 frames, docs/mastrometry_stages.md 9.11):** selective is 2.0x faster (2.86 s against 5.76 s median, with a
stored shadow model) and closer to Gaia near the fibre in 23 of 23 frames (median 0.11" against 0.47"; the original is about 0.4" north
of Gaia there). Far from the fibre (1200 to 1800 px) it is slightly worse (0.14" against 0.10").

**Implications:** the selective stage's speed depends on the stored shadow model: without one the shadow detection (7 to 8 s) costs
more than it saves. The pointing survey is still the test of where the fibre points. Not covered: the stage's repeatability against a
stored model, binning 2 input, mirror in.

---

## [2026-11-25] `MastrometryDotNet`'s selective stage selects on the 2x2 solve grid

**Why:** the user wants every calculation on binned images (the ZWO imager's hardware binning is coming: a frame a quarter the size,
no software downsample), and the selection's cost is in its pixels.

**What:** `selection_stage._prepare_selective` downsamples first (`to_solve_grid`: hot pixels filled at full resolution, blocks
averaged, saturated blocks marked) and selects on the grid (`select_on_grid`, the shadow scaled with `ShadowModel.binned`); the
xylist is in grid pixels, CRPIX comes from the grid's origin, and the grid (the plain block mean, `SolveGrid.image`) is the image
solved and kept in the solved FITS. `original` and `shadowed` keep their order, with `block_mean` (strided sums, the same values).

- **Measured on mast08, 37 survey frames:** the same 36 solve (the 2 s exposure fails in both); position against the full-resolution
  selection: median east +0.008", north -0.025" (rms 0.036" / 0.051", max 0.18"); residual rms 0.231" against 0.240"; select step
  0.52 s against 1.63 s, plus 0.31 s for the downsample. The 0.025" south is about twice what the seeing estimator leaves (0.010");
  the rest is not traced, and is inside the 0.06" taken as tolerable.
- **Shadow detection** still runs on the full frame when no model is supplied (production supplies one); on a hardware-binned frame it
  needs the binned frame and its thresholds rechecked. **A failed selection still fails the solve.**
- **mast01's mirror-in frames improve** (plain rms 2.06 -> 0.35", 1.53 -> 0.34", 1.48 -> 1.11"): not traced.

---

## [2026-11-25] The seeing is the half-light radius on the half-maximum scale: `seeing_scale = 0.61`

**Why:** the half-maximum pixel count read 12-33% wider on 2x2 blocks, which widened the centroid window and moved the fibre ~0.06"
south on the binned grid. The user wants all calculations on binned images (ZWO hardware binning is coming), so the estimate must
not depend on the pixels.

**What:** `SelectionParams.seeing_scale` (0.61) times twice the half-light radius of each source (`sep.flux_radius`, aperture of 2.5
default widths). The grid's seeing is within 1-6% of full resolution and its offset at the fibre 0.010". `FLUX_RADIUS_REACH` = 2.5
is the circle the calibration used; a wider one takes in more neighbours.

- **The scale is empirical, from 8 mast02 frames.** A straight swap (scale 1) shifted all solutions 0.18" south (the window is 1.4
  times wider); 0.704 (the per-star ratio) left the seeing 15% wide; 0.61 is the ratio of the selection's own seeing values.
  It reproduces the old solutions on mast02 (median 0.00", rms 0.02-0.04") and **not** on mast01's mirror-in frames (seeing 12.4 px
  against 7.3-9.0; position up to 0.13"; median residual better, plain rms worse from a few mis-matched stars of 7-10").
- **The window moves the solved position ~0.2" per unit of fractional width.** Which scale is right is a question for the Gaia
  survey, not for this one: neither estimator has been compared with the sky.
- **Not done:** a refit that drops stars far above the median residual (the mis-matches stay in the fit); whether the scale should depend on
  the frame; the binned grid as the only path in `MastrometryDotNet`.
- **Time (mast08, 37 frames, full-resolution solve):** select step 20.5 s (photutils, whole frame), 9.1 s (`sep`), 1.6 s (`sep`, window,
  cap); the cap changes no position by more than 0.05" and loses no frame.

---

## [2026-11-24] The selection looks only in the candidate region, and that is the default

**Why:** the selection detected and filtered the whole frame, then widened a radius over what it had found: 13-21 s at full
resolution. Most of that was spent on sources it would never use: in the shadow, or so far off axis that the coma shifts them
too far to help the fit.

**What:** a window from the low-coma region that grows until there are enough stars (`solvers/selection_window.py`), bounded by
`SelectionParams.reach_factor` (1.7 low-coma radii) -- **2.5 when the whole shadow is in the frame** -- and without the shadow.
Detection is masked to that area, and the first window of a whole shadow holds sky on both sides of it. Short of 8 stars at the
cap the frame fails (`too_few_sources`); nothing searches the whole frame. `SourceSelectionSettings.windowed` and
`select_on_grid(windowed=)` are gone; `select_sources(windowed=False)` stays for tests of the per-source logic.

- **2.5 was chosen by hand ("play it safe").** On the survey frames a centred shadow (mast01 `spec`) has 8-10 survivors within 1.7
  radii and 55-65 within 2.5; every other group has at least 38 within 1.7. The coma those far stars carry rests on `coma_px` = 2,
  never calibrated: measure the residual per matched star against radius before trusting 2.5, or 1.7.
- **Done 2026-11-25 (below):** the selection now runs on the binned grid in `MastrometryDotNet`. Still open: what a frame that fails
  the selection should do (fall back to the image solve?).

---

## [2026-11-24] `sep` is the source detector, and a requirement

**Why:** on the 2x2 grid most of a selection's time was photutils interpolating its background meshes and segmenting
(`scipy.ndimage.zoom` was 40-57% of it). `sep` does the same steps in C. The guider will use it too, so it is not an
optional speed-up.

**What:** `SelectionParams.detector` is `"sep"` by default (`solvers/sep_detect.py`, the contract of `extract_sources`, with
`sep`'s filter, deblending and cleaning off so it detects what photutils does); `"photutils"` is kept to compare the two.
`sep==1.4.1` is in `requirements.txt` and imported with the selection: no fallback, a machine without it fails at import.
On mast08 the grid selection takes 0.45-0.6 s with the window, against 1.3-4 s with photutils, and chooses the same stars on
two frames.

- **Made the default before the solutions were compared.** The SNR floors and the loosened parameters were tuned on photutils
  and `sep`'s background estimator is not the same. Run the survey and Gaia frames with both detectors and compare the solved
  positions; `--param detector=photutils` is the other arm.
- **The calibration keeps photutils:** `extract_sources` is shared with the optical-centre fit and is unchanged.
- **Not added to MAST_common's `SourceSelectionConfig`.**

---

## [2026-11-24] Shadow models: kept in the unit's local filing area, for binnings 1 and 2

**Why:** `imaging/shadow_store.py` (2026-11-23) wrote `<unit folder on the share>/Calibration/shadow_models.json`; on the
units' hosts nothing was ever saved there (no `MAST/mast08/Calibration/` exists on the share, nor a `shadow_models.json`
for mast01-04). A model is a measurement of this unit's own mirror and stage and costs 7-8 s to detect, so it should
survive a restart and not depend on reaching the share.

**What:** `ShadowStore.for_machine()` is `Filer().local.root` + `Calibration/shadow_models.json`
(`C:/MAST/Calibration/shadow_models.json`). An entry carries its `binning` and whether it is `derived`. A model detected at
binning 1 is also saved for binning 2 (`ShadowModel.binned(2)`: lengths along the perpendicular coordinate halve, angle,
depth and profile values unchanged), marked derived; one detected on a binning 2 frame replaces the derived one and a later
binning 1 detection never replaces it. Older files, with no `binning`, read as binning 1.

- **Derived, not detected, for binning 2:** the 2x2 imager (ZWO, hardware binning) is not in service yet, so there is no
  native binning 2 frame to detect on. The derived model is a rescaling and is as good as its binning 1 source, no better.
- **Not done:** a stored model is not checked against the current frame; `max_age_days` and `refresh=True` are the controls.

---

## [2026-11-19] Hot pixel masks: one per camera, in the unit's folder on the share

**Why:** the `hot_pixel` reject of the source selection turned out to be a size/sharpness test that mostly
catches noise peaks (0.0-0.3% of the sources it flags recur at the same sensor pixel in another frame). Real hot
pixels exist, are fixed on the sensor, and never form the 5 connected pixels detection needs, but one inside a
star's centroid window drags the centroid (>0.5 px in a synthetic test).

**What:** `imaging/hot_pixels.py` finds them by persistence -- a pixel far above the *local sky*, whose brightest
neighbour is not, in >= 80% of many frames of one camera -- and fills each with the median of its non-hot
neighbours. The map is `MAST/<unit>/Calibration/hot_pixels.json` on the share, built by
`tools/build_hot_pixels.py` (it keeps an earlier map beside the new one). The *shadowed* and *selective* stages fill
before anything else; *original* is untouched; a map for another frame size is not applied, and a crop is filled
by the map's full-frame pixels. The survey takes `--hot-pixels FILE|UNIT`.

- **The reference for "isolated" is the sky, not the 3x3 median:** a compact star's 3x3 median is its own flux, and
  a bright star at the same pixel in every frame looked like a hot pixel.
- **A map belongs to its period.** On mast02 the 24 frames of September, October (uncooled, 28-30 C) and November
  (5 C) held three populations whose hot pixels do not overlap at all; no pixel was persistent in the mixture and the
  first map came out empty. The build uses frames at the set temperature (`--temp-tolerance`) and the most recent
  nights (`--last-nights`), and warns when many pixels persist in half the frames but none in 80%. mast01's map has
  held for weeks and temperatures (the six pixels found by hand in 10 s, 33 C October frames are in the map built
  from 2-5 s, 5 C frames; 46 of 47 found independently in 17 one-second frames are in it).
- **Built 2026-11-19:** mast00 45, mast01 131, mast02 137, mast03 101, mastw 24 pixels, and **mast04 12 from frames at
  32-48 C** (the camera uncooled): rebuild it from frames at its operating temperature.
- **Effect:** small. 131 pixels in 46.8 million touch about 0.2% of the sources (1 of 700-1900 detections), and the
  centroids moved <= 0.05 px. The mask guards the rare star; it does not change the survey's results.

---

## [2026-11-18] Source selection in the solver (original | shadowed | selective); the fit order stays 1

**Why:** Stage 2 of the source-filtering plan, run on real frames (mast01 traverse, 10 s, full frame, three
`spec` and three `sky` frames, plus the detector on 255 frames of three units).

**What:** `MastrometryDotNet` takes `solving.source_selection.mode` (MAST_common `SourceSelectionConfig`;
default `original`): `shadowed` darkens the fold-mirror shadow's band and solves the image; `selective` solves the
selected sources as an xylist and falls back to the image solve. `tools/source_survey.py --via-solver` drives
the real solver in each mode.

- **The shadow is not at a fixed place.** Centred when the mirror is in (~4000 px wide, depth ~0.5), and with
  its edge at a vertical edge of the frame at the `sky` position (partial, depth ~0.65; even only a penumbra).
  Nothing about its position or size is assumed; checked on 18 real frames and their mirror images.
- **Detector faults found on real frames:** a saturated star lifted a profile bin's *mean* and the continuum, so
  flat sky read as a 20% dip (fixed by clipping to 5% above the local sky); the whole-profile MAD as noise made
  wide bands score ~3; the tilt picked by score or by arbitrary depth ties gave a mask 730 px too wide.
- **Selection:** detection and SNR use the *local* background RMS. One global threshold was 1.7 sigma in the
  bright flanks and 2.7 in the dark centre; 3073 detections fell to 1455. The `hot_pixel` reject is a
  size/sharpness test and mostly catches noise peaks (0.0-0.3% recur at the same sensor position); real hot
  pixels exist (55 at 10 sigma in three frames) but never form the 5 connected pixels detection needs.
- **The xylist route is exact.** astrometry.net's own `image2xy` agrees with `to_solve_grid(origin=1)` to
  (-0.02, -0.03) binned px, and solving its 342 sources through the `selective` route at order 2 reproduces the
  image solve to 0.004". Origin, binning conversion and flags are verified.
- **Results (median residual):** `shadowed` is 11-20% below `original` on all six frames, `selective` 2-3 times below.
  Plain RMS is dominated by single bad stars (3-13" in every mode), so the survey now reports the median.

**The shadow's depth gate stays at 0.04.** Seventeen mast01 `direct-c5-full` frames (1 s, bright, 2026-11-16) show,
by eye in ds9, a very faint shadow (near mid-frame or a bit right of centre); the detector finds the same width
(penumbra ~2100 px, umbra ~1330 px) but at depth 0.024-0.028, so it reports them absent. Left so: a shadow that
shallow is below the selection's own tolerance (`max_shadow_deficit` 0.05), so it rejects no star and needs no
darkening. The detector's centre for them is 250-450 px left of where the eye puts it; not investigated.

**The fit order stays 1.** On the same stars, order 1 puts CRVAL 0.54" west of order 2 at CRPIX = frame centre,
which is the whole offset between `selective` and `original`. We are interested in accuracy at the *fibre position*, so
order 1 fits better; the distortion elsewhere does not matter. This is not measured against a truth yet: the
further stage is an on-sky test with a Gaia star at the fibre, comparing the solution with its Gaia position.
Until then the survey's `--crpix-center` (not the fibre pixel) is the caveat on every number here.

**Open:** the 2-sigma / 5-pixel detection threshold; `selective` on frames with strong coma outside the shadow
needs the loosened centroid and blend parameters (they are parameters, not yet defaults); `solvers/tests` by
hand on a unit with the indexes. (The `hot_pixel` reject keeps its name: it is a size/sharpness test, and the
real hot pixels are handled by the mask, see the 2026-11-19 entry.)

**Names.** The three stages of `MastrometryDotNet` are called *original* (the image as it always was), *shadowed*
(the shadow's band darkened, then the image) and *selective* (the selected sources, as an xylist). The config values
of `solving.source_selection.mode` are these names; the setting itself is still called `mode`.

---

## [2026-11-18] Source selection: four fixes from the review of the Stage 0 code

**Why:** a review of `select_sources` (`mast-claude-config`, `plans/mastrometry_source_selection_design.md`,
"Known issues in the Stage 0 code") found four faults that would have shaped what the first real-frame
survey shows. MAST has no field corrector, so coma is at full strength and the first fault mattered.

**What:** (1) the centroid-shift test (`bad_centroid`) applies inside the low-coma radius only: off axis
coma makes that shift, and the coma term of the ranking handles it; a centroid that did not converge is
bad anywhere. (2) The saturation level comes from the FITS header when `--full-scale` is not given:
`SATURATE`, `MAXADU`, `DATAMAX`, else what `BITPIX`/`BSCALE`/`BZERO` allow (BITPIX 16 with BZERO 32768 is
65535), else the dtype. A float frame stored as floats with none of those is still not tested;
`Selection.full_scale_source` says where the level came from. (3) The half-maximum FWHM counts the
source's own segment only (`extract_sources` now also returns `segment_map` and `labels`). (4)
`n_target` is counted after the grid quota, so crowded stars do not stop the radius from widening.

**Implications:** the unit does not write a saturation keyword today, so a header-derived level is the
integer range, not the sensor's. A faint star whose half maximum is below the detection threshold now
has its width undercounted; it is below the SNR cuts that use the width anyway. Not changed: order 2
from central stars still extrapolates to the corners (acceptable while only the fibre matters), and
`faint` stays the first reported reason.

**Update, same day:** the fit order is always 1 (`FIT_ORDER`); `order_one_below` is gone. This was
issue 5 of the review (order 2 fitted from central stars extrapolates to the corners). Decided because
only the position accuracy at CRPIX matters here -- production gives astrometry.net the fibre pixel as
CRPIX -- not the distortion elsewhere in the frame. Note: the survey's `--solve` still passes
`--crpix-center`, which is the fibre pixel only when the ROI is centred on it.

---

## [2026-11-16] The source selection exists as a pure function and a survey; it is not in the solve

**Why:** the plan for filtering the sources MASTrometry hands to astrometry.net
(`mast-claude-config`, `plans/mastrometry_source_selection_design.md`) rests on simulation. Stage 0
is to see what the selection does on real frames before anything is wired into a solve.

**What:** `solvers/source_selection.py` (`select_sources`) and `tools/source_survey.py`, which runs it
on saved FITS frames and writes a picture, CSVs, an exclusion-width sweep and a cross-frame
consistency table under `--out` only. `MastrometryDotNet` is untouched.

**Implications:** the parameters are the design's starting values, to be tuned from the survey. With
`--solve` the survey also hands the kept list to `solve-field` (`solvers/survey_solve.py`) and marks
the stars the solver used; that was written without a `solve-field` at hand and is checked only
against a stub, so its xylist assumptions (1-based positions, a `.xyls` input) are to be confirmed
on a unit from the `-solve.txt` it keeps. `faint` is the first reason
reported for a source that fails several tests, which differs from the order the design lists them
in; all failed tests are recorded.

---
## [2026-11-16] Each kept solve leaves a star map: the stars it extracted and the stars it used

**Why:** the unit kept only the solved FITS, so nothing showed which stars astrometry.net found or
which it matched, and there was no way to see whether a bad solve leaned on a blend, a hot pixel or a
star in the fold-mirror shadow. The source-selection design (`mast-claude-config`,
`plans/mastrometry_source_selection_design.md`, Step 0) needs the same picture.

**What:** `solve-field` is given `--corr <scratch>/<stem>.corr` instead of `--corr none`. After the
solve, the cleanup thread reads that file and the `.axy` extraction list and writes
`<stem>,solver=mastrometry.net-stars.jpg` and `-stars.json` beside the solved FITS (`solvers/star_map.py`).
The JSON carries, per used star, its residual, leverage, Cook's distance and fibre shift. The shift is
how far the reported point (CRPIX, the fibre on the spec path) would move if the star were left out.

**Implications:** the influence numbers are a proxy from a least-squares polynomial fit, not
astrometry.net's own fit; they rank stars. The picture is on the solved frame's binned, cropped grid, so
the coordinate surface is not touched, but the solve-field flags changed, so
`solvers/tests/test_star_map_integration.py` has to be run by hand on a unit. A solve with
`keep_artifacts=False` (the guiding validation) makes no star map.

---

## [2026-11-12] PHD2's cooler comes on at `startup()`, never at construction

**Why:** a `production` unit waits in `INITIALIZED` until `PUT /unit/startup`, commanding no
hardware it does not have to. `PHD2Connector.__init__` switched the guide camera's cooler on, so
such a unit sat cooling with nothing watching the cool-down. PHD2 was the only backend that did
this; ASCOM and ZWO switch the cooler on in `startup()`. MAST_unit#111; team decision,
2026-11-04 (the supervisor deployment plan, step 4).

**What:**
- `__init__` no longer switches the cooler on. It switches it **off** when it finds it on:
  `phd2.exe` outlives an app that dies alone (a crash, a kill by PID, the supervisor's
  `TerminateProcess`), so after such a restart the cooler would otherwise still run in
  `INITIALIZED`. A VS Code debugger stop ends PHD2 with the app.
- `startup()` switches the cooler on and starts the cool-down whether or not PHD2 was already
  connected. On the first startup after `__init__` it used to do nothing. It does so before
  `Imager.startup()`'s set-point check, since PHD2 reports no set point while the cooler is off.

**Implications:** a `development` unit is unchanged in effect, since `start_lifespan` runs
`startup()` at once. Under `production` the cooler is off until startup. The stage still homes at
construction, which the same team decision kept. The exposure path still switches an off cooler
on lazily. Checked on mast01 on 2026-11-16 from a cooler left on in a surviving PHD2, in `production`
and `development`.

## [2026-10-20] `ImagerSettings.roi` is unbinned sensor pixels for every writer, `/expose` included

**Why:** `/unit/expose` was the one writer that stored a binned rect. PHD2's `set_limit_frame` and
`make_file_name` both bin the rect themselves, so at binning 2 it was binned twice: a full-frame
expose would read out the sensor's upper-left quarter, and the `binned_roi=` tag named a rect at a
quarter of the real scale. MAST_unit#335.

**What:** `_expose_repeatedly` stores `ImagerRoi.from_other(UnitRoi(...))` with the binning carried
separately in `binning`, like acquisition, autofocus, guiding, calibration, flux metering, spiral
search and the fixed limit frame. **Supersedes** the clause of the 2026-10-13 entry "The unit sends
PHD2 only limit frames its camera accepts" that says the binning-2 `/expose` path hands over binned
coordinates and is not changed.

**Implications:** at binning 2 PHD2 now gets the rect it divides correctly, and the file name's tag
matches the frame. The ZWO and ASCOM backends still treat `roi` as binned in places (ZWO's start
position, ASCOM's `StartX`/`NumX`); no unit runs either, and every other writer already hit them
this way, so that is left to its own fix.
## [2026-10-29] A spiral session that takes no frames, and the guards between spiral and expose

**Why:** a caller off the unit (the flux-meter orchestrator on mast-ns-spec) needs PWI4's spiral
to move the mount cell by cell and `/expose` to take several imager frames at each cell. An
imaging spiral session holds an exposure series from `spiral_new_path` to `spiral_end_path`,
and `/expose` opening its own overwrites it (#232). The spiral itself stays in the unit, as the
one point of reference for spiral-like processes. MAST_unit#385.

**What:**
- `spiral_new_path` takes `frames=false`: the session moves the mount and takes no frame,
  opens no series and measures nothing. It logs an origin entry, so step numbers and `revisit`
  read as in an imaging session, and `spiral_end_path` leaves tracking as it was found (the
  #302 convention; #304 remains for the imaging session).
- Every spiral verb refuses while `Exposing` is set, and the hour's timeout re-arms instead of
  closing under a frame. `/expose` holds the session from its checks until `Exposing` is raised,
  and refuses an imaging session, a step in flight, and, during a frameless session,
  coordinates or offsets. These are per-endpoint guards: #303's table is keyed by activity,
  and a spiral session has none.
- A spiral session and a flux-metering run refuse each other: both drive PWI4's one spiral.
- `unit/abort` closes an open session without waiting; a session whose step is in flight is
  closed when the step lets go, unless a new one has been opened by then.
- `status.latest.spiral.frames` says which kind it is. A frameless session has succeeded when
  `spiral_end_path` closed it.

**Implications:** #232 stays open: the imaging session and `/expose` are kept apart, not
serialized. The flux-metering walkers still drive PWI4's spiral directly and go with the
removal of in-unit flux metering. #377 also rewrites `SpiralSearch.start`; whichever lands
second is rebased onto the other.
## [2026-11-03] A spiral session is reported in status.latest.spiral

**Why:** a caller off the unit following a manual spiral session, the flux-metering
orchestrator on mast-ns-spec, had no record of it and no path to its frames on the share. A
step whose exposure failed answered as if no frame had been asked for, and the hour's
abandonment timer ran from the start of the session, so a long session could close under its
caller.

**What:** the session is `status.latest.spiral` (MAST_common `LatestSpiral`), replaced when a
session opens and written as `latest.json` into the session folder when it closes. It ends
failed, with the reason, when the timeout closes it, a new session supersedes it, or its final
frame fails. `spiral_next_step` and `spiral_previous_step` return the step frame's path on the
share as `image`, or null with `image_error`. The timer restarts on every step; a timer that
fired while a step held the lock carries its arming number and leaves the session alone.

**Implications:** while the share is demoted the frames stay on the unit's fallback and the
record names no share path (MAST_common#212).
## [2026-11-03] status.latest.guiding: the guide start's settle outcome

**Why:** a caller off the unit could not tell whether a guide start settled. `is_settling`
stayed true after the first settle (#362), `SettleDone`'s error was read from a key PHD2 does
not send, and nothing recorded the outcome. The flux-metering orchestrator needs it to start
measuring only on a settled guide. MAST_unit#383.

**What:** one `LatestGuiding` (MAST_common) per guide start, begun before `start_guiding`
answers, or in `Guider.start_guiding` for the acquisition's handover. PHD2's first
`SettleDone` sets `settle`, `settled_at` and `settle_error`. A failed settle does not end the
record or stop guiding: guiding goes on with the failure recorded, and the client decides. The
record ends at `GuidingStopped` (the boundary `sky_quality.while_guiding` uses), on
`stop_guiding`, abort or `stop_acquisition_and_guiding`, and fails on a refused start or a lost
PHD2 connection. It is built on `main`, not stacked on #30, so its clients do not wait on #30.

**Implications:** `is_settling` means a settle in progress. Only the first settle of a guide
start is recorded; a later one in the same guide start is not.
## [2026-10-29] expose reports each frame in status.latest.exposure

**Why:** `expose` answers before it exposes, and its record carried only a count and the last
frame's path on the unit. A caller off the unit could not tell which files a run wrote, when
each was exposed, or which failed, and on PHD2 a failed frame (no file written, no exception)
was counted as saved and handed to the mover. The flux-metering orchestrator needs each
frame's window to pair it with the flux camera's frames. MAST_unit#327.

**What:** `LatestExposure.frames` (MAST_common) lists every frame attempted: `name`,
`date_obs` and `exposure_seconds` read from the saved FITS (`EXPTIME` where `EXPOSURE` is
absent), and `error`. `DATE-OBS` is reported aware UTC; PHD2 writes it without a zone. A frame
with no file is recorded failed and not moved; a refused start or a failed wait is recorded
before it ends the run; an aborted frame is recorded as `aborted`. `completed` and
`last_frame` are computed from `frames`, keeping their wire keys. The record is read in the
expose loop, not in the PHD2 backend that #30 rewrites. No run id: the record replaced before
`expose` answers is the run, and the caller's `subfolder` identifies it.

**Implications:** `completed` no longer counts frames PHD2 failed to save, so a run with one
reads `succeeded: false` with `k of n frames`. On the ASCOM and ZWO backends `DATE-OBS` is the
save time, so the window is wrong there; no unit runs them.
## [2026-11-03] Spiral steps are arcsec on the sky in both axes

**Why:** the x step went to PWI4 as arcseconds of RA, so a cell was `cos(dec)` narrower on the
sky than it was tall: at Dec +80 a 30" step moved the mount 5" on the sky. The search was not
square anywhere off the equator. MAST_unit#136.

**What:** `x_step_arcsec` and `y_step_arcsec` are on the sky. `commanded_ra_step` turns the x
step into the RA step PWI4 is given, `x_step_arcsec / cos(dec)` at the mount's declination,
and refuses with no declination or past ten times the step (|dec| > 84.3 deg). Every spiral on
the unit uses it: `spiral_new_path` refuses before tracking starts, and `acquire_and_find_max_flux`
widens its walk the same way. The commanded step and the declination it was sized at are
reported (`ra_step_commanded_arcsec`, `dec_for_ra_step_degs`) and kept in `result.json`.
`spiral_correlate_steps` applies `cos(dec)` only to a run with no commanded step on record,
one written before this change.

**Implications:** no spiral near either pole; the refusal says why. Old runs reduce as before.
## [2026-10-28] The cool-down watcher logs a cooler verdict for the degradation scraper

**Why:** on mast04, night of 2026-10-19, the guide camera sat at 47.7 C against a 5.0 C set
point at 100 % cooler power. The watcher warned about it after seven of the night's eight
starts, but in an untagged line the degradation scraper does not collect, so it was found from
FITS headers after the night. Its wording also blamed the ambient temperature for what was a
cooler fault. MAST_unit#374.

**What:** `imagers/cooler.py` logs the cool-down's verdict in the `usb-link` shape:
`cooler=regulating …` at INFO where the watcher used to log `cooled to`, and
`DEGRADED cooler=unreached …` at WARNING in place of the `still cooling` warning. The line
carries the temperature, the set point, the cooler power and the elapsed time, and names no
cause. Cooler power is read once, at the verdict. A watcher that never got a reading still
warns, untagged, since there is nothing to report as a verdict.

**Implications:** the latest `cooler=` line per unit is its camera's state as of its last
cool-down. A cooler that stops regulating after the first cool-down is not covered; nothing
watches once `CoolingDown` ends (MAST_unit#375). A cooler switched off during the cool-down is
reported as `unreached` with its last reading, since PHD2 then reports no set point.
## [2026-10-26] The acquisition tolerance is on the sky; offsets stay in plain RA

**Why:** `Solver._solve_and_correct` compared the plain-RA offset (the RA coordinate
difference, as `mount_offset` takes it) with the configured RA tolerance, so on the sky the RA
side shrank to `ra_arcsec x cos(dec)`. On mast01 on 2026-10-25, at Dec +79.9, that was 0.087"
against about 0.4" of solve noise per axis: a strip arm used all 20 SPEC tries, most of them
within 0.1-0.4" of the target on the sky, and failed, and a full-field arm at the same pointing needed 9.
MAST_unit#191 (Oren's #3 before it).

**What:** team decision, 2026-10-26. `ToleranceConfig` is on the sky. Offsets stay in plain RA,
and the RA side of the tolerance is applied in plain RA as `ra_arcsec / cos(target dec)`
(`src/sky_offsets.py`). `corrections.json` (`ra_delta`, and `tolerance_ra`, now the plain-RA
value applied) and the gradual-approach rate ladder stay in plain RA. No cap toward the pole:
for a target at the pole the Dec test alone bounds the distance, which the unbounded tolerance
gives, and a cap would refuse every RA there. The orphan `dec_avg_rad` is gone with the
question it marked. The combined acquisition plot draws RA and Dec tolerance lines separately.

**Implications:** at high declination the loop stops once the target is within tolerance on
the sky; the 2026-10-25 strip arm would have stopped at its 3rd solve, the full-field arm at its
4th, and no arm nearer the equator changes. `tolerance_ra` in `corrections.json` now varies with
the target's Dec and is very large within arcseconds of the pole; compare RA across nights only
after scaling by `cos(target_dec)`.

---

## [2026-10-20] start_guiding sets the guide exposure from the config DB

**Why:** `start_guiding` never sent an exposure, so PHD2 guided at its profile's
`ExposureDurationMs`, which persists across restarts and changes whenever anyone edits it. A
bench test left mast03's profile at 10 ms, and on the night of 2026-10-19/20 guiding lost or
never found its star in four of nine starts. Restarting PHD2 re-read the same value.
`units.<unit>.guiding.exposure` was in the config all along but never reached PHD2.
MAST_unit#352.

**What:** after the binning and bpp checks, `start_guiding` rounds `guiding.exposure` to
milliseconds, checks it against PHD2's `get_exposure_durations`, and sends `set_exposure`. A
value PHD2 does not offer is refused like a binning mismatch, because PHD2 rejects it with an
RPC error anyway. There is no read-back: a `set_exposure` that succeeds cannot leave a different
value. The default is 3 s, matching what the PHD2 profiles held. Team decision, 2026-10-20:
`units.common.guiding.exposure` changed from 5 to 3 that day, before this landed.

**Implications:** editing the exposure in PHD2's GUI no longer sticks. The next `start_guiding`
overwrites it, and on units with `phd2.validation_interval` set, that is the next validation
tick. Change `guiding.exposure` in the DB instead, to one of PHD2's offered durations. A value
PHD2 does not offer stops guiding from starting. Until MAST_unit#351 and #332 land, that refusal
reaches the log only, and a validation restart that is refused leaves the unit reporting
`Guiding`. `validate_guiding`'s frame already used `guiding.exposure`, so it went from 5 s to 3 s
with the DB change. Guide gain (`guiding.gain`) still does not reach PHD2: its JSON-RPC has no
gain setter.

---

## [2026-10-13] The unit sends PHD2 only limit frames its camera accepts; the full sensor goes as none

**Why:** PHD2's ZWO driver widens a limit frame to 32-px boundaries, in binned coordinates, and
does not keep the result inside the sensor (`constrain_roi`, upstream `cam_zwo.cpp`). The camera
rejects a frame widened past the sensor, PHD2 only logs it, and it then copies the camera's rows
with the rejected frame's stride. mast03's derived frame, 7952x5628@10,14, widened to 7968x5664 on
a 5644-row sensor and sheared every guide frame of 2026-10-12. A full-sensor frame is rejected the
same way and came out right only while the camera's last accepted ROI was full width: after
guiding on a narrower frame it was sheared too (mast03, 2026-10-13). MAST_unit#330.

**What:**
- `phd2/limit_frame.py` states PHD2's rule once: at binning b a frame must end within the binned
  sensor floored to 32, which is 8288x5632 at bin 1. It has no connector imports, so the solver
  uses it too.
- `derived_guiding_roi` there is the one derivation of the fiber-centered guiding frame, bounded
  by that extent. `make_guiding_settings` and mastrometry's spec phase both call it. mast03's
  frame becomes 7952x5604@10,26; frames that already fit are unchanged, and centers are kept.
- A frame PHD2 would widen to the whole sensor is sent as no limit frame (`roi: None`). That
  covers the exact sensor and a full frame trimmed by `ImagerRoi` conditioning (MAST_common#17),
  such as the 8256x5636@14,2 a default `/expose` sends at binning 1. At binning 2 that path hands
  over binned coordinates, which PHD2 reads as unbinned; that predates this and is not changed. `None` reads out the full 8288x5644 and resets
  the camera's ROI, so such an image is now the true full frame, a few px larger than its name says.
- `start_guiding` and `start_exposure` refuse a frame that does not fit, next to their binning and
  bpp checks and before raising `Guiding` / `Exposing`; `set_limit_frame` raises
  `PHD2ConnectorError` as a backstop.

**Implications:** the unit now depends on a private PHD2 rounding rule. It can go once PHD2
keeps the widened frame inside the sensor and that build is deployed (reported upstream). A
misplaced `fixed` frame no longer guides on sheared frames; the refusal is a WARNING and an error
in the backend's response, which `Guider.start_guiding` does not pass on, the same as for the
binning and bpp refusals.
## [2026-10-13] An acquisition waits for the slew before its first exposure, on every path

**Why:** the only slew wait in `do_acquire` sat in the FCU v1 `sky` phase. On FCU v2 -- every
production unit -- and on v1 with `skip_sky`, the `spec` phase waited only for the stage and a
fixed 5 s, so any longer slew was still moving when the first frame was taken (mast04,
2026-10-12: a 10 s slew to Markab, exposure started 5 s in). Each acquisition lost one iteration
to a trailed frame. MAST_unit#315.

**What:** `do_acquire` records when it commanded the goto, and `Acquirer._await_slew` waits on
`wait_until_settled(SettleMode.SLEW)` after each phase's stage wait, so the slew overlaps the
stage move and the 5 s sleep. Two arguments make that wait cheap where it would otherwise not be:

- `dist_tolerance_arcsec=SLEW_SETTLE_TOLERANCE_ARCSEC` (10"), the calibration slew's tolerance,
  now defined in `mount.py` for both. The acquisition asks "did we arrive?"; the 0.5" default
  asks "is tracking quiet?", which wind can keep answering no until the 120 s timeout.
- `start_grace_seconds` is only the part of `SETTLE_START_GRACE_SECONDS` not yet spent since the
  goto. The grace guards a stale `is_slewing` read right after the goto; after the stage wait it
  has usually run out, and waiting it again cost 3 s and a warning on every acquisition. The
  slew wait now checks `is_slewing` at least once, so a zero grace still waits out a slew in
  progress, and logs a slew it never saw as a warning only when a grace was asked for.

A settle timeout is logged by the mount and does not fail the acquisition, as before in the v1
`sky` phase: the correction loop recovers from a frame taken slightly off.

**Implications:** an acquisition that did not slew no longer waits on the mount at all, in either
phase. A cancel during the slew is honored only once the settle returns, because
`wait_until_settled` does not poll a cancel flag. Other `SLEW` callers keep the full grace and
their own tolerance.

## [2026-10-13] Flux metering puts the folding mirror in after the acquisition, not before

**Why:** the run moved the mirror to SPEC, then the acquisition took it out to solve on FCU v2 and
put it back: two 42 s traverses that undid each other on every run (mast03, 2026-10-12, runs 0004
and 0008). MAST_unit#312.

**What:** `do_acquire_and_find_max_flux` opens the meter, acquires, then calls
`_position_folding_mirror`. After an acquisition the mirror is normally already at SPEC, so that
call returns at once; if the acquisition left it elsewhere, it is moved and waited on by
position as before. A `skip_acquisition` run positions the mirror first, as before.

**Implications:** a stage that cannot reach SPEC is now found after the acquisition rather than
before it. The acquirer's own stage waits do not confirm arrival; that, and refusing up front for
an unhomed stage or an out-of-travel preset, stay with MAST_unit#312.

---

## [2026-10-13] Flux metering runs its acquisition itself and reads how it ended

**Why:** `FluxMeteringSession._acquire` started the acquisition through the endpoint, which spawns
a thread and returns, then waited while `Acquiring` was set. The thread raises the flag a moment
after it starts, so a first poll inside that window read "finished" and the spiral ran during the
acquisition (mast03, 2026-10-12, run 0005). The flag also clears on every exit, so a phase that
missed tolerance read as success. MAST_unit#316.

**What:** `Acquirer.prepare_acquisition` holds the endpoint's checks and builds the `Acquisition`
(or returns the refusal); the endpoint is now prepare-then-thread. `do_acquire` returns None on
success or the reason it did not acquire, and `run_acquisition` records it on
`Acquisition.failure`, including a raised exception. The flux session calls `prepare_acquisition`
and `run_acquisition` on its own thread, so the call returns when the acquisition ends, and fails
the run with `acquisition.failure` when it is set. `ACQUISITION_TIMEOUT_SECONDS` is gone: the
acquisition is bounded by its own tries, and an abort clears `Acquiring`, which it honors.

**Implications:** the HTTP endpoint behaves as before. An outside caller still cannot see
`failure`; exposing it in status is left for the flux orchestrator work.
## [2026-10-13] Stage homing waits 150 s, enough for a homing from the far end

**Why:** `Stage.home` gave `command_homezero` 60 s. From the SPEC end of travel homing takes
longer (mast03, 2026-10-12: still running at 60 s, at 68058 and 59475). `Timeout` abandons the
wait but not the call, so startup's move to SKY took over the motor and the late-returning call
zeroed the stage mid-move; the next move to SPEC then stopped at the end of travel. MAST_unit#311.

**What:** `HOMING_TIMEOUT_SECONDS = 150.0`, used by `home`.

**Implications:** a stopgap. Startup can now take up to 150 s longer on a stage that never
homes, and an expired homing is still left running behind the next move; not leaving it running
is #311's ask.
## [2026-10-13] The solver names its artifacts from the input's stem, and a caller may discard them

**Why:** `MastrometryDotNet.solve` built the solved FITS and the result text paths by replacing
`".fits"` in the input's name. PHD2 guide frames arrive as `sav*.tmp`, so both artifacts got the
same path, the result text overwrote the solved FITS, and the read-back raised `No SIMPLE card
found`. The scratch folder was removed only by a thread started after a successful read-back, so
each failure also left its folder on the RAM disk (mast04, 2026-10-12: 19 folders, 321 MB, #314).

**What:** both paths are built from `Path(input).stem`: `<stem>,solver=<name>.fits` and
`<stem>,solver=<name>-result.txt`, which leaves a `.fits` input's names unchanged. The cleanup
thread starts in a `finally`, so a solve that raises still removes its scratch. `solve()` takes
`keep_artifacts` (default true): with it, the two artifacts are saved beside the input and moved
to the shared area as before; without it, they are discarded with the scratch. Chosen over a
caller-chosen artifacts folder and over keeping everything: a caller that solves a guide frame
every minute would otherwise ship about 1 GB an hour to the share from PHD2's temp folder, and it
already records each result itself.

**Implications:** acquisition and flux metering keep the default and are unchanged. A caller
that solves guide frames repeatedly (the pointing check and the lock nudge, on
`eli/exclude-region`) passes `keep_artifacts=False`, so such a solve leaves no file behind and a
failed one is diagnosed from the log, not from a kept result text.
## [2026-10-11] `expose` leaves the mount's tracking as it found it

**Why:** `do_expose` started tracking before a run and stopped it afterwards, in both directions
unconditionally. The stop meant two exposures could not share a field: on 2026-09-02 a mirror-in /
mirror-out pair landed on different fields. It also stopped the mount under a frame taken while
guiding. The start was not free either: `Mount.start_tracking` re-issues `mount_tracking_on`,
which resets a non-sidereal rate, and waits at least a second. A first fix added
`start_tracking` / `stop_tracking` query flags. That made every caller learn the side effect, and
it did not nest.

**What:** team decision, 2026-10-11. `expose` reads `mount.is_tracking` and passes it to
`do_expose`. If the mount was tracking, `expose` neither starts nor stops it. Otherwise it starts
tracking for the run and stops it afterwards, also on failure. The read happens before the slew,
because PWI4 engages tracking at the end of an equatorial goto. No query flags. `guiding.py`
already followed this rule.

**Implications:** whoever starts tracking owns stopping it. A caller that turns tracking on and
then goes away leaves the mount tracking until park, shutdown or another operation stops it. The
open-loop tracking grid's `goto_alt_az` -> `expose` sequence is unchanged: `goto_alt_az` stops
tracking, so `expose` finds it off and starts it from the commanded alt/az. The rule composes
only when operations nest. Overlapping operations are not refused yet (#303). Extending the rule
to autofocus, calibration, acquisition and spiral search is #304.

---

## [2026-10-05] `PartlyOpen` means stopped short only once it has held for 1.5 s

**Refines** the 2026-09-22 entry "`Moving` is the only cover state that means motion": its
`_end_motion_stopped_short` acted on a single `PartlyOpen` reading.

**Why:** PWI4 also reports `PartlyOpen` for 0.23-0.70 s at the end of every full travel, just
before `Open` / `Closed` (four travels on mast01, 2026-10-05; mast00's measurement on
`MOVE_TIMEOUT_SECONDS` shows the same). The mast03 probe behind the 2026-09-22 entry never sampled
an end of travel. When the 2 s covers timer landed in that window, a completed travel was logged
as stopped short. On shutdown that meant the `Closed` branch of `ontimer` never ran, so the Covers
outlet stayed on and `_was_shut_down` stayed False. Six of the seven `stopped short` lines on the
share are of this kind (#294).

**What:** `_end_motion_stopped_short` takes the tick's time. It remembers when a motion was first
read `PartlyOpen` (`_partly_open_since`) and ends the motion only once that has held for
`PARTLY_OPEN_SETTLE_SECONDS = 1.5`, about twice the longest window measured. Any other state, or
no motion in progress, clears it.

**Implications:** a cover that really stops is noticed one tick later, about 2 s after it would
have been. The threshold is a time, not a count of ticks, so it stays right whatever the
timer's interval. `Aborting` still ends on any at-rest
reading, `PartlyOpen` included: a blip can only meet an abort at the very end of a travel, where
the covers are about to rest anyway.

---

## [2026-10-05] An autofocus run that fails leaves the unit as one that did not solve

**Why:** `do_start_autofocus` had six exits, and each did its own subset of the cleanup. Only
the normal end returned the focuser, stopped tracking and ended `Autofocusing`. On mast01 the
pre-sweep settle timeout returned with `Autofocusing` still set (#290). With ps3cli down, the
thread died on the bare `Exception` that `PS3CLIClient.connect` raises: both activity flags
stayed set, the focuser stayed mid-sweep, and the traceback reached only stderr (#291).

**What:**

- `do_start_autofocus` starts `Autofocusing` and calls `_run_autofocus`. Its `finally` ends
  both `AutofocusAnalysis` and `Autofocusing` on every exit (`end_activity` is a no-op on an
  inactive one). An exception is logged with its traceback, stored in `unit.errors`, and the
  run is abandoned.
- `_abandon_run` is the one failure cleanup: the focuser back to where the run found it, once
  that is known (it is read after the settle), and tracking off. A settle timeout, an analyser
  that did not start, an exception, and exhausted tries all call it.
- An operator stop is not a failure and is unchanged: it leaves the focuser and tracking as
  they are.
- `analyze_focus_files` turns a failed `connect` into `FocusAnalysisError(phase="start")`, so
  an unreachable ps3cli takes the path built for an analyser that never starts.
  `PlaneWave/ps3cli_client.py` stays as PlaneWave shipped it.

**Implications:** an analyser that does not start now also restores the focuser and stops
tracking, which it did not before. The entry position lives on the `Autofocuser` for the
duration of a run (`_entry_position`), beside `latest_result`.

---

## [2026-10-04] Download the solver test fixture over plain HTTPS, not through `gh`

**Supersedes** the fetch mechanism in the 2026-06-23 entry "Host the solver test fixture as a
GitHub Release asset, not in-repo git-lfs". The fixture stays a release asset; only the way it
is downloaded changes.

**Why:** the `gh` download existed only because the repo was private and the asset could not be
fetched anonymously. The repo is public now. A plain GET of the asset URL returns the frame with
the pinned sha256, and the units reach GitHub over HTTPS. Requiring `gh`, logged in, made the
integration test skip on any machine without it (#286).

**What:** `src/solvers/tests/conftest.py` downloads
`https://github.com/The-MAST-project/MAST_unit.2024-12-12/releases/download/fixtures-v1/full-frame.fits`
with `urllib.request`. It writes `full-frame.partial.fits` first and renames it into the cache
only after the sha256 matches. The lookup order is unchanged: `MAST_TEST_FITS`, then the cache,
then the download.

**Implications:**

- The integration test needs network access to GitHub, or `MAST_TEST_FITS`. It no longer needs
  `gh` or a login.
- An interrupted or corrupted download leaves no cached frame, so the next run downloads again
  rather than failing the sha256 check on a half-written file.
- If the repo goes private again, the download fails with a 404 and the test skips with that
  reason. `MAST_TEST_FITS` still works.
- The 2026-10-04 entry on the pure-math tests gives `gh` as one reason the integration test
  cannot join `tests/`. That reason is gone, and `solve-field` alone still keeps it out.

---

## [2026-10-04] The solver's pure-math tests join the CI suite; its integration test stays by hand

**Why:** CI runs `pytest tests/`, and the solver drift tests lived in `src/solvers/tests/`, so
none of them ever ran there (#282). That left `test_pixel_grid.py` uncovered, even though it is
the primary guard on the binned/full-frame coordinate convention and needs no astrometry.net,
no hardware and no MAST runtime. The solver docs still said the repo had no CI at all.

**What:** `test_pixel_grid.py` moves to `tests/test_pixel_grid.py` and imports
`from solvers import pixel_grid`. `test_equivalence_integration.py` stays in
`src/solvers/tests/` with its own `conftest.py`. The CI command does not change.

**Implications:**

- `pytest tests/` remains the single full-suite command for CI and for local runs. Adding
  `src/solvers/tests/test_pixel_grid.py` to the CI command instead would have left a local
  `pytest tests/` short of what CI runs.
- The integration test cannot join `tests/`. It runs `solve-field` and `gh` as subprocesses,
  which `tests/conftest.py` blocks. On the runner it would also always skip, and CI runs with
  `-ra` so that a skip stands out.
- The two tiers now live in different places. `src/solvers/tests/README.md` names both.

---

## [2026-09-30] A polled read that fails is logged once per outage, not once per poll

**Why:** nothing in the unit polls status on its own, but the GUI does, on a timer, through
the controller. On mast01 on 2026-09-22 the PHD2 connector was down, and every poll logged
four full tracebacks, one per hardware read in `Imager.status()` (#260). A condition that lasts
the whole outage was reported as a fresh crash every few seconds, and it buried the acquisition
and guiding lines the night depended on.

**What:** a read that fails is logged at ERROR the first time, and at INFO the first time it
succeeds again. The failures in between are not logged. `FailureStreaks` (`src/failure_streaks.py`)
does the bookkeeping per key, and the caller does the logging. There are two users:

- `Imager.status()` does not read hardware while its backend is disconnected. It reports the
  local fields and leaves the hardware fields `None`. The disconnection and the reconnection
  each get one line.
- The PHD2 status reads go through `_read(method)`, keyed by RPC method, so the three
  `get_cooler_status` readers share one streak. This covers PHD2 up with its camera unpowered,
  where the connector stays connected and every RPC answers with an error.

**Implications:**

- A failure logs no traceback. These are expected conditions, and the exception text is on the
  one line that is logged.
- `errors` gains one entry per outage, not one per poll.
- The value still reads as `None` on every failed poll, so status stays truthful between log
  lines.

---

## [2026-09-27] The guide camera's USB link is checked once a session and logged, never enforced

**Why:** on mast01 and mast04 the guide camera sits behind two cascaded USB 2.0 hubs and reads a
full frame out in 5.7 s, against 0.87 s on mast02's SuperSpeed hub: 15.7 against 102.4 MiB/s,
through the same driver with the same settings (#264). The camera works and every frame is
correct, so nothing in the log told the slow unit apart, and the campaign spent weeks treating
that readout as a physical floor. The provisioning-time check (MAST_provisioning#221) catches a
unit built wrong, but not one re-cabled during maintenance.

**What:** `Imager.startup()` walks the camera's PnP parent chain with a short PowerShell
query, stopping at the root hub, and classifies it: a `USB2.0 Hub` anywhere in the chain is
`HighSpeed`, because such a hub cannot pass SuperSpeed. Otherwise a `USB3.0 Hub` is `SuperSpeed`,
and anything else, including no camera, a failed query, a non-Windows host or a camera straight
on a root port, is `unknown`. The verdict is **logged, not reported in status**, on one line:

    DEGRADED usb-link=HighSpeed chain="<hop> > <hop> > ..." <what it costs>   WARNING
    usb-link=SuperSpeed chain="<hop> > ..."                                   INFO

- **Log only.** Status fields, a `usb_link` on the PHD2 imager status and a `caveats` list on
  the unit status, were proposed in the same PR and dropped at review. The unit log is the
  surface, and tracking across the fleet comes from scraping it.
- **Every session, not only when degraded.** The latest `usb-link=` line per unit is its
  current state, so a fixed unit shows as fixed rather than as silent.
- **`DEGRADED` is a reusable tag** for any degradation that is not a fault, so a scraper that
  collects `DEGRADED` lines picks up future ones without changes. The line's shape is a contract
  with that scraper and is pinned in `tests/test_usb_link.py`.
- **PnP rather than the SDK's `IsUSB3Host`.** The SDK needs the camera open, and PHD2 holds it.
  The device tree gives the same verdict without touching the camera. Checked against the SDK
  on mast01 and mast02, and against the production query on mast01 and mast03, 2026-09-24.
- **In `Imager.startup()`, not in a backend.** `Component.startup` runs once per observing
  session, which is the right frequency for a wiring check. The walk reads the PnP tree, not the
  camera, so it answers the same whichever backend holds the camera, and it runs before the call
  is delegated to that backend. It was first placed in `PHD2Connector.startup()`. That tied it
  to one backend for no reason, and added work to the method that #111 has to restructure.
- **A warning, not a fault.** A night on a slow link is still usable. Refusing to start would be
  worse than the problem, and the fix is physical anyway (#266).
- **Not done:** a cadence-based backstop, which would compare observed frame intervals with
  exposure plus expected readout. It catches any cause of slow readout but cannot say why, so
  it stays a possible follow-up.

**Implications:** a camera plugged straight into a root port reports `unknown`, because there is
no hub to read. Telling that apart from SuperSpeed needs the port's negotiated speed, which PnP
properties do not expose. `startup()` now starts a PowerShell process, about 1 s, so tests that
call `Imager.startup()` must stub `read_parent_chain`; the conftest process guard enforces this.

---

## [2026-09-22] `ontimer` does not end `UnitActivities.ShuttingDown`; `do_shutdown` does

**Why:** `Unit.ontimer()` ended the flag whenever **no component** reported `ShuttingDown`.
`do_shutdown` shuts the components down one after another, so between one finishing and the next
starting there is a window in which that is trivially true, and a 2 s tick landing in it read the
window as "the unit is down".

Measured on mast03, 2026-09-22, immediately after the [2026-09-22] `do_shutdown` fix was verified:

    15:02:50.524  started <UnitActivities.ShuttingDown>            shutdown-thread
    15:02:50.862  ended   <MountActivities.ShuttingDown>
    15:02:51.275  ended   <UnitActivities.ShuttingDown>  0.75 s    unit-timer-thread   <-- the race
    15:02:51.418  started <CoverActivities.ShuttingDown>
    15:03:18.933  ended   <CoverActivities.ShuttingDown> 27.52 s

The unit declared shutdown complete **27 seconds before it was**, in the 0.55 s gap between the
mount's flag coming down and the covers' going up. `PUT /unit/shutdown`'s declared completion went
clear while the mirror covers were still moving.

The window is not a race in the threading sense that a lock would fix -- the condition was
genuinely true when it was read. The predicate is simply wrong: "no component is shutting down
right now" does not mean "every component has shut down", and during a serial loop it means almost
the opposite.

**What:** the branch is deleted. `do_shutdown` ends the flag itself, after
`_await_components_at_rest()` has confirmed the components really are done. Same principle as the
two entries above it: the thing that raises an activity ends it, and a periodic poll is not a
substitute for knowing when the work finished. `_was_shut_down`, which that branch also set, is
already set by `do_shutdown`.

**Implications.** `UnitActivities.ShuttingDown` now stays raised for the whole shutdown -- on the
measured run that is ~28 s rather than 0.75 s -- which is the truthful reading and what a consumer
polling the declared completion should have been seeing all along. A regression test asserts the
branch has not come back, because it is the kind of code that looks like a helpful tidy-up to
re-add. Nothing else read the flag on the way down; `Unit.powerdown()` waits on it and now waits
the real duration instead of returning early.

---

## [2026-09-22] A shutdown waits for what depends on a timer before cancelling it

**Why:** `Unit.do_shutdown()` raised component activities and then cancelled the timers that
would clear them -- the unit's own, and every component's through `unit_shutdown_event`, whose
`is_set()` is the first line of `ontimer` in `covers.py`, `focuser.py`, `stage.py` and `mount.py`.
An activity a component leaves to its own `ontimer` therefore could never be ended.

Measured on mast03, 2026-09-22, on a single `PUT /unit/shutdown` (#259): the covers held
`["Closing", "ShuttingDown"]` across three sweeps at 25 s, 37 s and 48 s, and after a following
`/unit/startup` -- which does not revive the timers, because `unit_shutdown_event` is never
cleared (#145) -- accumulated `["Opening", "Closing", "StartingUp", "ShuttingDown"]`. Four
activities reported, none in progress. The hardware was correct throughout; PWI4 reported the
covers `Open` at the end, so they really had closed and reopened. Only the reporting was wrong.

The mount came out clean on the same event, because [2026-09-22] made it end its flags inline.
That contrast is what exposed this: one component clean, one stranded, one shutdown.

`UnitActivities.ShuttingDown` had the same fault a level up -- ended only in `Unit.ontimer()`,
which `do_shutdown()` cancels.

**What:** the invariant is one line -- **do not cancel a timer while an activity depends on it.**
`do_shutdown()` now waits for the components to come to rest before it cancels anything, using
`Activities.await_activity_clear`, which already existed for exactly this; ends
`UnitActivities.ShuttingDown` itself rather than leaving it to the timer it is about to cancel;
and only then cancels and sets the event.

A **bounded sweep** backs the wait: at `SHUTDOWN_SETTLE_TIMEOUT_SECONDS` (70, just above the
covers' own 60), whatever is still raised on any component is ended and the component is named in
an error. `await_activity_clear` deliberately leaves a flag set on timeout so the component keeps
reporting it -- the right default everywhere else, the wrong one here, where the timers are about
to stop. The sweep reads the component's own enum rather than matching names against a list, so a
new component is handled without this method knowing about it.

The rejected alternative was making every component end its own flags in `shutdown()`, the way the
mount and focuser do. It is cheaper, but it forces `covers.shutdown()` to either block on its close
or abandon its flags while the mirror is still moving -- and abandoning them is how this class of
bug starts. Waiting also fixes a second, quieter lie in the same method: `do_shutdown()` used to
return while the covers were still physically closing, so the unit declared itself shut down with a
cover mid-travel.

**Implications.** `PUT /unit/shutdown` now takes as long as its slowest component rather than
returning early, up to the 70 s cap; its declared completion is `UnitActivities.ShuttingDown`, which
now actually clears. `Unit.powerdown()`'s `while self.is_shutting_down` loop terminates for the
first time as a side effect -- it is still unbounded, and still uncalled, so it is left alone.
Clearing `unit_shutdown_event` on startup is deliberately **not** done here: that is #145, it is a
separate decision about what `/startup` means after a shutdown, and the zombification is unchanged
by this entry. One concrete case of #253.

---

## [2026-09-22] The mount does not park on the way down, and its shutdown is synchronous

**Why:** `Mount.shutdown()` left `MountActivities.ShuttingDown` raised with no path to clear it.

**What that costs today**, on the reachable path: `PUT /unit/shutdown` -> `do_shutdown()` -> each
component's `shutdown()`. Nothing there waits, so nothing hangs -- but the mount then reports
`ShuttingDown` in `activities_verbal` for the rest of the process lifetime. A component
permanently stuck "shutting down" in every status an operator or `MAST_control` reads.

**What it costs the moment one more caller appears**, which is worse and is why this is worth
removing now: `Mount.powerdown()` waits on that flag with **no deadline at all**, and
`Unit.power_all_off()` walks the components in series with the mount second of six, so it hangs at
the mount and never reaches the imager, covers, focuser or stage. That path is **dormant**:
`power_all_off()` has exactly one caller, `Unit.powerdown()`, which is neither routed nor called
from anywhere in the tree. Dormant is not the same as harmless -- the code is in the tree and one
route away from live -- but it is not something failing in the field, and an earlier draft of this
entry wrongly described it as though it were.

Two independent faults produced the unclearable flag, and fixing either alone would have left the
other standing:

1. `shutdown()` called `disconnect()` before `park()`. `park()`'s own `if self.connected:` was then
   false, so it returned `Ok` having done nothing and `Parking` never started.
2. `ontimer()` returns early on `if not self.connected`, and the block that ends `Parking` **and**
   `ShuttingDown` lives below that guard. So even with `Parking` started, nothing could end it once
   the mount was disconnected -- which shutting down necessarily makes it.

**What was decided:** drop the park from the shutdown flow, and make the flow synchronous.

Dropping it is not a compromise. **MAST has no defined park position.** Disconnecting disables both
axes, the OTA settles on its own balance because the units are well balanced, and `startup()`
re-homes on the way back up -- so the resting position never has to be remembered or reproduced.
Parking on the way down was buying nothing and was the no-op sitting between the disconnect and the
flag that needed clearing. `park()` stays as a deliberate operator route at `PUT /mount/park`.

**`ShuttingDown` stays, and stays declared.** An earlier draft of this fix demoted the completion to
`Completion.IMMEDIATE` on the reasoning that nothing is in flight once the park is gone. That was
wrong, and `Focuser.shutdown()` already shows why: it keeps `completion=FocuserActivities.ShuttingDown`,
raises the flag, does the work, and **ends the flag itself** rather than leaving it for `ontimer`.
That is the house idiom for a disconnect-side shutdown, and the mount now matches it. The flag earns
its place -- `is_shutting_down` is part of the `Component` contract, the sequence is several
round-trips of real hardware work, and a concurrent reader of `/unit/status` should be able to see
which component is going down. The defect was never that the flag existed; it was that no path could
clear it. Deleting a signal to fix an unreachable clearing path would have been the wrong repair.

**And not only that flag.** `ontimer` ends `Moving`, `FindingHome`, `StartingUp`, `Parking`,
`Slewing` and `Aborting` as well as `ShuttingDown`, and every one of those sits below the same
`if not self.connected: return`. So a shutdown that interrupts a slew, a find_home or an abort
stranded *that* flag too, and the mount went on reporting work in progress that had stopped when it
was powered off. Ending `ShuttingDown` alone was a fix for the instance rather than the rule.
`shutdown()` therefore ends **every** activity still raised, by iterating the enum rather than
listing members -- a list would rot the first time one is added, and the invariant is simply that
disconnecting is the last moment any mount flag can come down.

The flags are ended in a `finally`, so a failure part-way down surfaces as an error rather than as a
raised flag nobody can clear. That is what makes it safe for `powerdown()` to drop its wait entirely
instead of merely bounding it. `park()` refuses when disconnected rather than answering `Ok` having
done nothing, which is the same honesty #156 asks of `execute_assignment`.

**Implications.** The declared contract is unchanged, which is the point: a consumer polling
`MountActivities.ShuttingDown` after `PUT /mount/shutdown` keeps reading the same field, and it now
actually clears. Anyone adding a future operation on the disconnect side must end its own flags the
same way; `ontimer`'s guard now carries a comment saying so, because that is the trap that produced
this. `Focuser.powerdown()` still carries the same unbounded `while self.is_shutting_down` this
removes from the mount -- harmless today because its `shutdown()` is synchronous, latent if that ever
changes, and not fixed here. The wider class -- activity flags whose end condition is unreachable at
runtime, which #44's static balance check passes because the `end_activity` call does exist -- is
tracked on #253, with this as one of six concrete cases.

---

## [2026-09-22] `Moving` is the only cover state that means motion

**Why:** `covers.py`'s PWI4 mapping sent `Opening`, `Closing` **and** `PartlyOpen` to
`CoversState.Moving`, with a comment asserting that `PartlyOpen` is "a normal transitional state in
BOTH directions". It is not. PWI4 reports it for covers **stopped** between the two ends, held for
the full 20 s observation window after a close was halted mid-travel on mast02 (#164). The comment
was the bug, written as intent.

**What:** `PartlyOpen` maps to the new `CoversState.PartlyOpen` (MAST_common, same date), and
"at rest" gets one definition -- `_at_rest(state)`, `state is not CoversState.Moving` -- instead of
an inequality repeated per caller. `_end_abort_when_at_rest` now takes the state rather than
re-reading it, so one timer tick acts on one reading of the hardware; `self.state` is an HTTP
round-trip to PWI4, and two reads in a tick can disagree.

**Never map these enums by value.** `CoversState(pwi4_int)` returns a wrong answer rather than
raising, and two of the five values agree by coincidence, so the mistake survives a casual test and
then lies on the states that matter. The measured PWI4 4.1.6 numbering and the full comparison live
in one place, on `CoversState` in MAST_common; `tests/test_abort_holds_until_at_rest.py` pins the
three disagreements so the rule cannot rot quietly.

**Implications:** `Aborting` clears within one 2 s tick of the covers stopping, which is what #80's
invariant always meant. `why_not_operational` reports `state='PartlyOpen'` rather than the untrue
`'Moving'`. `operational`, `startup` and `shutdown` are untouched -- they compare against `Open` /
`Closed` and were already right. The exact-match rule in `ontimer` is untouched and still
load-bearing: `PartlyOpen` contains `Open` as a substring, so an unanchored check reports
completion ~0.8 s early (#134).

**`powerdown()` is fixed here too, and it needed the measurement first.** It burned the full
`MOVE_TIMEOUT_SECONDS` against a cover that stopped short, and that was **not** caused by the
mapping: `ontimer` ended `ShuttingDown` only at `state == Closed`, so a cover halted anywhere else
kept the flag raised whatever `PartlyOpen` mapped to. `_end_motion_stopped_short` ends the motion
activity and its lifecycle activity when the covers report `PartlyOpen`, releasing the waiter.

The condition is `PartlyOpen` specifically rather than the more general "at rest but not at the
commanded end state", and the mast03 trace is why. For ~0.3 s after a command PWI4 still reports
the end state the covers are sitting at -- the first sample of both open phases read `Closed` and
`PartlyOpen` respectively, before `Opening` appeared -- while the covers timer ticks every 2 s. A
general at-rest test would therefore have a real chance of reading "not at the target yet" as
"stopped short" and abandoning a move about to begin. `PartlyOpen` cannot be confused that way: 97
samples taken during travel produced none of it, and covers that have not started moving report an
end state instead. A regression test pins the race.

`_was_shut_down` is deliberately not set and the outlet not powered off on this path: the covers
are not shut, and `powerdown()` owns the power-off.

---

## [2026-09-18] A stacked PR may be red against master, and that is accepted

**Why:** #208's pairing resolves MAST_common by the PR's **head** branch name. A PR stacked on a
paired branch has no counterpart under its own name, so it builds against `master` -- and if its
base needs unlanded MAST_common, it fails at collection. Met on #246, stacked on
`eli/exclude-region`: `cannot import name 'ExcludeRegionMode' from 'common.config.phd2'`.

**What was decided:** accept it. A fix that also tried the base branch was written, verified
against the live remote in all four cases, and **closed unmerged** (#248). Two reasons. The red is
honest -- a change that needs its base's unlanded library is not independently landable, and a
green build would assert something untrue about a library state nobody has merged. And the case is
rare: #246 is the first stacked PR in this repo, and it turned out not to need stacking at all,
its commits applying to `main` cleanly.

The rejected alternative, minting a same-named branch in MAST_common for each stacked PR, fails on
the same ground as the hand-written `ref:` pin #208 removed: manual bookkeeping in a second repo.

**Two shapes, and only one of them should be retargeted.** #246's content turned out not to depend
on the exclusion work, so it moved to `main` and went green -- that is the preferred answer whenever
it is available, since the fix then benefits every branch. But some in-flight work targets the
exclusion region *itself* and cannot exist on `main` at all: it builds on code that is only on the
integration branch. Such a PR is red for a structural reason no retarget can remove, and **merging
it into the integration branch while red is correct**. That branch's validation is the on-sky run,
not CI; a red check there reports "this needs unlanded common", which is already known and is the
premise of the branch.

**Implications.** A red check on a stacked PR is expected rather than diagnostic, which is the cost
-- the reasoning #178 recorded about a permanently-red lint job applies, and is accepted here only
because the condition is rare and named. Because CI is not the gate for the integration branch,
what goes into it has to be tracked deliberately rather than inferred from green checks. Read the `Resolve the paired MAST_common branch` step's
log line before treating such a failure as real: it says which branch it chose and why. The real
signal arrives when the base merges. If stacking becomes common, #248's approach is the fix and is
recoverable from its closed branch.

---

## [2026-09-17] CI builds against the MAST_common branch of the same name

**Why:** #208. The workflow checked out MAST_common at a literal `ref: master`, so a change
spanning both repos could not go green: the unit half was tested against a master that did
not carry the other half yet, and every importing module died at collection. The workaround
was a commit editing `ref:` to name the paired branch, carried on the PR and deleted before
the merge -- paid on #77, again on `eli/exclude-region` on 2026-09-08, and still live on #30
today as a commit whose own message is *"Drop this commit before merging"*. A workaround that
must be remembered three times is a defect in the workflow, not a discipline.

**What was decided:** the `ref` is resolved from the branch under test. If MAST_common has a
branch of the same name, CI builds against it; otherwise against master. Resolution is
`git ls-remote --heads` -- both repos are public, so it needs no token -- in a step whose log
line states which branch it chose, because a build against an unexpected MAST_common is
otherwise invisible.

The pairing convention already existed and was simply not automated: a cross-repo change is
developed on same-named branches (`eli/exclude-region` in each). This makes the convention
load-bearing rather than decorative, which is the trade -- a typo in a branch name now yields
a silent master build rather than an error. The chosen ref is printed for exactly that reason.

**Implications.** A push to main asks for a branch named `main`, which MAST_common does not
have (its trunk is master), so trunk builds are unchanged: still master, still red when a
breaking change lands there without anything in this repo moving. That property was the
original argument for the literal pin and is deliberately preserved.

`26a13b4` on `eli/exclude-region` becomes unnecessary and should be dropped on that branch's
next rebase. The lint job is untouched -- it never checks out MAST_common, since ruff does not
import the code.

---

## [2026-09-15] A retry is a fresh attempt, not a continuation of one marching sweep

**Why:** #233. `do_start_autofocus` computed the sweep's start position **once, before** the
retry loop and thereafter only incremented it, so try N began wherever try N-1 stopped.
Measured on mast01, 2026-09-14/15: try 0 sampled 24975-25175, try 1 ran 25225-25425 and try 2
25475-25675, ending 750 ticks from the last known-good focus. By the third the sweep held no
focus to find, so the retries could not recover what the first try missed -- they could only
make the fit worse, and nothing recorded that the instrument had been left defocused.

The same loop carried two further defects. The exposure series was opened **once for the run**
and closed **per try**, so every try after the first exposed against a series that had already
been ended, and the backend's end hook re-ran once per try. That one is **latent, not live**:
`Imager.start_exposure_series` never calls the backend's *start* hook, so phd2's
`_needs_to_resume_guiding` is never set and all three backends' end hooks are no-ops (#240).
It is worth fixing here anyway, because the hook it depends on is documented behaviour the
wrapper promises -- *"the phd2 backend needs to stop/restart guiding if it was guiding when the
series started"* -- and the day that start hook is connected, a one-start/N-ends loop resumes
guiding after try 0 and sends the retries' frames down `save_image` at the guide profile's
exposure and gain. And the give-up message was keyed on `try_number == max_tries - 1`, which is
equally true of a run that *solved* on its final try -- with `max_tries = 1`, of every run that
solved at all.

**What was decided:** each try re-derives `focuser_position` from `start_position`, drives the
focuser there and waits for it to settle before exposing; each try opens and closes its own
exposure series, in a `try/finally` so a stop or an exception cannot leave one open for the
next consumer of the imager; success is carried by an explicit `solved` flag; and a run that
does not solve returns the focuser to `entry_position`, where it found it.

**The invariant is that what try N does must not depend on what try N-1 did.** That is what
makes a retry worth attempting -- three draws from the same distribution rather than one sweep
walking away from focus -- and it is the property the tests assert directly, by recording the
focuser position at each frame and comparing the first of every try.

**Restoring the entry position rather than `known_as_good_position`.** The entry position is
what this run actually found, and leaving no trace is the weaker, more honest claim: the run
learned nothing, so it changes nothing. It is only safe *because* of the re-centering above --
previously a failed run's end position became the next run's start, so restoring anything at
all would have been papering over a loop that poisoned its successor.

**Implications.** A retry now costs a slew back to the sweep start, which is the intended
trade against a retry that cannot succeed. No configuration changes and no new fields: the
acceptance criterion that rejected good solutions on the same night is #237, deliberately
separate because replacing it touches a required field in `AutofocusConfig`, and the
unconditional `stop_tracking()` on the exit path is #232.
## [2026-10-20] An exposure keeps its frame while guiding, refuses one PHD2 would refuse, and never strands its waiter

**Why:** #225, met on mast01 on 2026-09-08. An exposure requested while PHD2 was guiding never
completed and the frame it did take was lost; one requested while PHD2 was paused never started
at all. Both ended in the same place -- the caller blocked for ever in `wait_for_image_saved`,
so `do_expose`'s `finally` never ran, `UnitActivities.Exposing` stayed raised, and #219's
one-run guard then refused every later frame in the run. One frame that could not start cost
all of them.

Three faults, independent of one another:

- **`save_image` ignores its `path`.** While guiding, PHD2 will not take a separate exposure, so
  `start_exposure` asked for `save_image` instead -- which writes a temp file of its own choosing
  and returns the name in the reply. Nothing on that path emits `SingleFrameComplete`, which is
  the only thing that ever set `image_saved_event`.
- **PHD2 refuses a single-frame capture while its capture loop runs** -- looping, calibrating, or
  a guide session that is paused: *"cannot capture single frame when capture is currently
  active"* (mast01, 2026-10-19). It also refuses `set_limit_frame` whenever a session exists:
  *"Cannot set the frame limit ROI while calibrating or guiding."* The old code caught the
  refusal and fell through without capturing.
- **The wait was unbounded.** Every hang traced that night ended on an event that nothing left
  alive would set.

**What was decided:**

- The `save_image` reply is read rather than discarded: the file PHD2 chose is moved where the
  caller asked for it, `image_was_saved` is set, the waiter released and both imager flags ended
  (`_adopt_saved_image`) -- the guiding branch's equivalent of `SingleFrameComplete`.
- `start_exposure` refuses up front, before `Exposing` is raised, when PHD2's AppState is
  `Looping`, `Calibrating` or `Paused` (`CAPTURE_LOOP_STATES`), with a reason that says to resume
  or stop guiding. The only non-guiding state left is stopped, where `set_limit_frame` is
  accepted, so that path keeps cropping with it as before.
- `wait_for_image_saved` takes a timeout (`IMAGE_SAVE_TIMEOUT`, 300 s), and a capture that never
  started releases its waiter and drops `Exposing`/`Saving` through `_release_unstarted_exposure`
  -- the lesson #212 drew for abort, applied to the verb that starts: **a caught exception that
  strands a waiter is worse than an uncaught one.**

**Considered and dropped:** passing the crop inside `capture_single_frame` instead of
`set_limit_frame`, to make the paused case work. PHD2's `capture_single_frame` takes `subframe`,
not `limit_frame`, so the inline crop was never read and a stopped exposure would have gone
uncropped; and PHD2 refuses the paused capture regardless.

**Implications:** a fault on this path surfaces as an error on one frame instead of a stalled
run, and `do_expose`'s `finally` always gets to run. An exposure while guiding returns the guide
frame (the profile's exposure and gain, not the request's). Observed on sky on 2026-10-12/19:
the guide frame adopted and on the share; the paused and looping refusals. A stopped exposure is
unchanged from before.

---

## [2026-09-08] `status` reports what it could not read, instead of failing whole

**Why:** #222. `Unit.status()` built `FullUnitStatus` from nine live reads inline, so any one
of them raising cost the caller the entire response -- the endpoint wrapper turned the
exception into a canonical error with no value at all. No mount, no covers, no activity flags,
no `errors` list.

That is the wrong failure mode for **this** endpoint specifically. `status` is what a caller
reaches for *because* something is already wrong, so a sick component is the moment the rest of
the picture matters most. Measured on mast01, 2026-09-08: a crossed PHD2 reply (#220) made
`guider_status()` raise a `ValidationError`, and `GET /unit/status` returned nothing usable
while `/mount/status`, `/covers/status` and `/openapi.json` all answered in about 0.6 s. Two
facts with nothing to do with the guider went dark with it -- whether an exposure run was in
flight, and whether the mount was tracking.

**What was decided:** each of the nine reads is attempted independently; a failure yields
`None` for that section (or `False` for the two booleans, which are typed `bool` and need a
usable value), and is **named in the response**. This is `abort`'s `attempt()` shape applied to
the other verb that has to work when things are broken, and for the same reason: one failing
part must not skip the rest.

**Two of the nine are not obvious.** `guider.is_guiding` reaches PHD2 over the RPC and
`autofocuser.is_autofocusing` reads the unit's connection state. They read like attribute
lookups and are live calls, which is exactly how they escaped notice on an all-or-nothing path.

**Reported through `errors`, not a new field.** A per-section health map on `FullUnitStatus`
would be a wire-contract change to a CONTRACT-tier model, and `errors` already means "these
things are wrong right now" -- which is precisely what an unreadable component is. Each entry
names the read and carries the exception text, so `mount.status: unavailable (...)` says both
what is missing and why. The list is **built fresh** (`self.errors + failures`): `self.errors`
is the unit's standing state, and a read that failed on one request has no business being
appended to it permanently.

**What this deliberately does not do:** it does not make a component's `status()` raising
acceptable. That is still a defect wherever it happens, and the traceback is still logged in
full. What changes is who pays for it -- the component's own section, rather than every
consumer of the unit's status.
## [2026-09-08] A PHD2 reply belongs to one caller: a slot per request, not a slot per connection

**Why:** #220. Every request carried `"id": 1`, the reader thread put each reply into one
shared `self.response`, and `call` waited on one `Condition`. Nothing tied a reply to the
request that asked for it, so with two callers in flight the reply went to whichever thread
`notify()` happened to wake. That produced two failures at once, and both were observed on
mast01 on 2026-09-08 while validating #218 and #212:

- **the wrong caller returned someone else's answer** -- `PHD2GuiderStatus.is_settling` given
  `{'temperature': 4.9}`, `cooler_power` given a `bool`; 26 such errors in ten minutes;
- **the rightful caller never returned.** `notify()` wakes one waiter, and `call` re-checked
  under `while not self.response`, so a caller whose reply had already been consumed had
  nothing left to wake it. `GET /unit/status` and `GET /unit/imager/status` stopped answering
  entirely -- three consecutive 60-second timeouts -- while `/mount/status` and
  `/covers/status` answered in 0.6 s. The app was healthy; one path was blocked.

It needs no unusual load. FastAPI serves each request on its own worker thread, so two
overlapping `GET /unit/status` calls are enough; the 2 s `ontimer` and the expose path's
`set_limit_frame` widen the window further. A 1 Hz status poll from one test client was what
surfaced it.

**What was decided:** a monotonic id per request, and a **`queue.SimpleQueue` per request**
that the reader delivers into. `call` registers its slot and its id under one lock, writes,
and waits on its own queue.

The alternative -- keep the `Condition` and change `notify()` to `notify_all()`, with each
waiter checking for its own reply -- also works, and was not chosen. It fixes the lost wake-up
while keeping the shape that caused it: every reply still wakes every caller, and correctness
still rests on each one re-checking a shared structure correctly. A private queue makes the
class of bug unrepresentable rather than handled: there is no shared slot to take from, and
`SimpleQueue.get(timeout=...)` is the wait, the wake-up and the timeout in one primitive.

**Three things came with it.**

- **A timeout.** `call` was unbounded, which is why the failure was a hang rather than an
  error. `DEFAULT_RPC_TIMEOUT` is 30 s, with `set_connected` given 120 s since the equipment
  connect is the one call here that does real work before answering. These are bounds against
  a lost reply, not estimates of PHD2's working time -- every RPC in this file answers once
  PHD2 has accepted the request, and progress arrives on the event stream.
- **A lock around the send**, *inside* `PHD2Connection.write_line`. It loops on `socket.send`,
  so two callers could interleave partial sends -- which does not produce two delayed requests
  but two malformed ones, since PHD2 parses the stream line by line. Same root cause as the
  crossed replies (unsynchronised shared access to one connection), so it belongs in the same
  change. It sits on the connection rather than on `PHD2Connector` because what it protects is
  that socket: a lock held by the caller has to be remembered by every future caller, and one
  held by the object cannot be forgotten. It also keeps the connector at two locks -- its
  pre-existing `self.lock` for connector state, and `_rpc_lock` for the ids and the pending
  map -- rather than three.

  The two are deliberately **not** merged. `_rpc_lock` is taken by the reader thread to deliver
  a reply, and holding it across the send would mean a caller blocked in `send()` -- a full
  socket buffer, a slow PHD2 -- stops the reader delivering *any* reply, and stops it
  dispatching events too, since it is the same thread.
- **The reader releases everyone on the way out.** `_worker` now wraps the read loop and fails
  every pending caller in a `finally`. A connection that goes away is the other way a caller
  waits for nothing, and it was silent before.

An unmatched reply is now **logged and dropped** rather than handed to an arbitrary waiter.
That line is the tell if any of this is ever wrong again.

**Implications:** all 36 call sites are inside `phd2/phd2.py` and none changed. `call` can now
raise `PHD2ConnectorError` where it previously blocked, which is the point -- but it means a
caller that never handled a failing RPC now sees one. The reproduction is cheap on a unit:
poll `GET /unit/status` at 1 Hz from two clients at once.

**Not fixed here, and worth its own issue:** `Unit.status()` lets a guider exception take down
the entire status response, which is why a crossed reply cost the whole unit its `status`
rather than the guider section of it.

---

## [2026-09-08] Aborting an exposure run: a private event, not the activity flag

**Why:** #212, reported from an on-sky run -- `/abort` during an exposure run raised and left
the service unusable. The chain is: `abort_exposure()` ends `ImagerActivities.Exposing` but
never sets `image_saved_event`, so the run thread is never released; `do_expose`'s `finally`
never runs; the exposure series is never closed and the mount never stops tracking; and the
next `/expose` overwrites `current_exposure_series`, so the eventual `end_exposure_series`
raises `ValueError`.

**Where the thread parks depends on the backend, and the issue names only one of the two
places.** With the ASCOM backend it is *not* `wait_for_image_saved()`: `start_exposure` waits
for the save **inline**, so by the time `_expose_repeatedly` reaches `wait_for_image_saved()`
the image is long since saved and that call returns at once. With the PHD2 and ZWO backends
`start_exposure` returns immediately and the wait is where the issue says. A fix aimed at one
of the two would have looked right and changed nothing on half the fleet -- and mast01, where
this was measured, runs the PHD2 backend.

**What was decided.** Two mechanisms, each owned by the component it belongs to, and
deliberately not one shared one:

- **The imager releases its own waiters -- all three of them.** `abort_exposure()` sets
  `image_saved_event` and `image_ready_event` after ending the activity, because no readout
  is coming to set them, and `start_exposure` clears them so a release left unconsumed by one
  frame cannot end the next frame's wait early. On ASCOM the waits also re-check what they
  were waiting for on waking (the existing checks run *before* the wait, which is why they
  cannot release a caller already inside one) and `start_exposure` reports the frame as failed
  rather than returning as though an image had been taken. This is correct however the abort
  arrived, and needs no knowledge of the unit.

  **The requirement now lives on `ImagerInterface`** (`common/interfaces/imager.py`), because
  all three implementations had the identical hole -- stop the sensor, return, leave the caller
  parked on an event nothing will ever set. It was never an ASCOM quirk; it was an unstated
  half of what `abort_exposure` means, and a fourth backend would have rediscovered it.
  `PHD2Connector.endpoint_abort` additionally called `stop_capture()` and nothing else, so the
  route `Unit.abort` actually takes left the imager reporting `Exposing`; it goes through
  `abort_exposure` now.
- **The unit stops its own loop**, through a private `threading.Event`,
  `Unit._expose_cancelled`, read at three sites in `_expose_repeatedly`: before each frame,
  after the wait returns and before the frame is moved to the shared store, and as the
  timeout of the cadence hold, which replaces a bare `time.sleep`.

**The event is not the activity flag, and that is the point.** The house protocol -- stated
in `Unit.abort` and followed by `stop_acquisition_and_guiding` and `stop_autofocus` -- is that
a stop verb clears the activity flag and the long body polls it. Following that here would
have reopened the bug being fixed: clearing `UnitActivities.Exposing` opens `expose`'s
one-run-at-a-time guard **while the old thread is still between its wait and its `finally`**,
so a second run arriving in that window overwrites the series the first is about to close and
hands it the same `ValueError`. Keeping the flag up until `do_expose` has really unwound is
what makes the completion signal mean what #218 published it to mean.

The cost is a second piece of state, and it is held to being **private and small on purpose**:
no enum member, nothing in `status`, nothing on the wire, three read sites all in one function.
It is a stand-in for cancellation the language should provide -- #81's `asyncio.to_thread`
dispatch would replace it with real task cancellation, and a general per-operation handle would
subsume it -- so it is written to be lifted out whole rather than grown into a mode.

**`seconds_between_exposures` is now `cadence_seconds`.** The number was always start-to-start
cadence while the name promised a gap between exposures, which is what produced the reported
`sleeping 54 seconds` after a 6-second exposure at 60. The behavior is the one operators
expect and is kept: an exposure that overruns the period does not shorten the next or skip it,
the run simply falls behind, and that is now stated on the endpoint and logged when it happens.
Only the name and the documentation change. `(end - now).seconds` -- the seconds-of-day
component of a timedelta, which drops the sub-second remainder -- becomes `.total_seconds()`.

The old name survives as a **deprecated parameter that is refused**, because FastAPI ignores a
query parameter it does not recognise: a stale Swagger URL or a saved call would otherwise be
answered `Ok`, run with no pacing at all, and say nothing about why. A rename on a
hand-driven endpoint has to be loud in both places, not just in the schema. It is marked
`deprecated=True` so Swagger strikes it through, and carries an audit date -- **2026-11-08** --
after which the parameter and its refusal are deleted if nothing is still sending it.

**Implications:** `/abort` ends an exposure run at the next frame boundary instead of wedging
it, and the run's frames stop being moved after the point of cancellation. One item of #212
needed nothing: aborting every component independently already landed on `main` with the
`attempt()` helper.

Measured on mast01, 2026-09-08, on the PHD2 backend: `/abort` 9 s into a 20 s frame produced
`SingleFrameComplete(success=False)` 5.7 s later, then `cancelled during exposure #0 (of 3);
no frame to move`, the series closed, `stopped tracking (from do_expose)`, and the flag ended
at 17.12 s. No frame was written for the cancelled exposure, an `/expose` issued straight
afterwards was accepted and completed, and no `Cannot end exposure series` appeared. So PHD2
*does* emit the completion event for a stopped single-frame capture -- which makes the release
above insurance rather than the only thing standing between an abort and a wedged service. It
is kept because the wait is unbounded and that event is the only thing that ever sets it: a
stop that races the capture, or an RPC that never answers (#220), still parks the caller.

---

## [2026-09-08] `/expose` refuses a second run, because one flag bit cannot describe two

**Why:** #218. `PUT /unit/expose` dispatched `expose-thread` and answered `Ok`, which meant
only that a thread had been started -- whether the run was exposing, finished, or had died in
`mount.start_tracking()` was not observable from the API at all. The answer is the completion
signal every operation that outlives its response is supposed to publish (#43, invariant 3):
`UnitActivities.Exposing`, raised by the endpoint and cleared by the thread.

That flag is one bit, and one bit cannot represent two concurrent runs. The first to finish
would clear it while the second was still exposing, publishing a completion that had not
happened -- and a false signal is worse than no signal, because a client waits on it with
nothing looking wrong. So the flag and the refusal are one change rather than two.

**What was decided:** a second `PUT /unit/expose` arriving while a run is in flight is
**refused**, not queued, and refused **ahead of the slew**, so it cannot point the telescope
somewhere else while the run already going is exposing. Queuing was rejected because `expose`
is an operator verb driven by hand: a request silently deferred by an unknown number of
minutes is harder to act on than one that comes straight back saying no.

Two smaller choices belong to the same edit. The flag is raised in the **endpoint**, not in
`do_expose`, because `Thread.start()` returns once the thread has begun bootstrapping and not
once the target body runs -- raising it in the thread leaves a window where the caller holds
`Ok` and the unit reads idle. And it is cleared in `do_expose`'s **outermost** `finally`,
outside the one that closes the exposure series, because `mount.start_tracking()` and
`imager.start_exposure_series()` sit outside that try and either can raise; a flag stranded
there would describe a run that never ends, for the life of the process.

The ROI and offset parameters are now validated **before** the slew. They are pure, they were
checked after it, and a rejected offset list therefore left the telescope somewhere new and
returned an error about a parameter. Validating first also leaves the flag with exactly one
start site and one end site, which is what the static check in
`tests/contract/test_completion_flags.py` can see all of.

**Implications:** `endpoint_execute_assignment` refuses on `not self.is_idle()`, so a
hand-driven exposure now blocks a controller assignment on the same camera. That is the right
reading of "busy" and was not the case before. #212 asked for this same in-flight state for
its own reasons and can now build on it -- `abort` clearing `Exposing`, and the repeat loop
and its `time.sleep` honoring it, are that issue's work and are deliberately not here.

`.github/workflows/ci.yml` carries a **temporary pin** to `MAST_common`'s branch of the same
name for the life of this pair, and is reverted to `master` before merge. Without it the
suite dies at collection on `UnitActivities.Exposing` and reports nothing else; #208 is the
standing fix, and #178 R3 records the previous time this was paid by hand.

---

## [2026-09-06] Live configuration is a per-attribute property, not a per-section one

**Why:** #214. `dece718` converted each component's `conf` to a property over `unit_conf` and
guarded the result, but the guard looked for one shape -- `self.conf = ...` as a plain
assignment -- and the conversion stopped at the same boundary. Two shapes went through it.

`phd2.settle` was copied field by field into `self.settling_settings` in `__init__` and used
for the life of the process, so `PHD2Connector` carried two configuration sections with
opposite reload semantics and nothing at either call site saying which was which. It was
found the hard way: on mast01, night of 2026-09-02/03, the settle criterion was raised from
`pixels: 2` to `pixels: 4` mid-session to give the fold-mirror handover headroom against a
1.8-2.8 px guide error. The edit was confirmed in the database and never reached PHD2. Two
conclusions had to be revised afterwards -- the handover that succeeded had settled against
2 px, not the loosened value, and the run that failed had straddled that same threshold
rather than failing inexplicably. **The cost is not staleness. It is that an operator changes
a value, observes no effect, and reasons from a run that used the previous one.**

`ASCOMImager` held a whole snapshotted section, `self.conf: ImagerConfig = ...`, which the
guard walked past because an annotated assignment is `ast.AnnAssign` and it only visited
`ast.Assign`. Six sites in all: `settling_settings`, `profile_binning` / `profile_bpp`,
`ASCOMImager.conf` and its `temp_check_interval`, `Focuser.known_as_good_position`, and
`Stage.presets`.

**What was decided:** the unit of liveness is the **attribute**, not the section. Each of the
six becomes a property deriving from `self.conf`, and the guard was widened to the whole
shape -- annotated and tuple targets included, and with taint tracking through locals, since
`settle` reached its attribute via a local and a check reading only `self.conf` cannot see
that. What stays a one-time read is now **explicit and small**: a `CONSTRUCTION_TIME`
allowlist of five bindings that cannot change without reconstructing the component (two
ASCOM COM objects, two driver identities, one `RepeatTimer` period), each with its reason,
each keyed on the attribute rather than a line, and every one of them asserted to still
match a real site, so the list cannot quietly come to describe code that is no longer there.

Three sites were **not** made live, deliberately. `phd2.validation_interval` fixes a
`RepeatTimer`'s period and decides whether the timer exists at all, so an edit reaches
guiding validation at the next restart however the code is written; it is now a local, which
says so. `Stage`'s `stage_model` and `device_info` were only ever built to be logged on the
next line, and are locals for the same reason. A property in any of the three would advertise
a liveness it cannot deliver.

`Focuser.known_as_good_position` changes behavior slightly and on purpose. `autofocusing.py`
used to set the in-memory attribute, move the focuser, and then persist through
`Config().update_unit()`; the in-memory write is gone, because `set_unit` re-reads the
`units` collection before returning and the writer therefore sees its own write. The
consequence is that a **failed** save no longer leaves the attribute disagreeing with the
database: the focuser sits at the new position, the reported known-good position is the one
that would be restored at startup, and the failure is logged rather than papered over.

**Implications:** editing any of these on a running unit now takes effect at the next call,
which is what the configuration UI has implied since MAST_common #95/#96. Two guards were
checked by reintroducing the pattern and confirming they fail -- the derived form through a
local, and the annotated section assignment. `SettleModel` and `PHD2Configuration`, unit-local
duplicates of `common.config.phd2`'s models, are retired: the property returns what the
configuration holds, so a second declaration of the same three fields had nothing left to do.

The same class of bug is untouched elsewhere in the org and belongs to those repos: MAST_spec
has 24 such sites and calls `Config().start_watching()` nowhere, MAST_common snapshots the
power-switch configuration in a factory-cached `DliPowerSwitch` (so it is in this unit's
runtime path), and MAST_control has three, though its own refresh timer may already cover
them.

Settle progress also now logs the criterion in force alongside the distance. The distances
were logged and the threshold they were being judged against was not, which is the reason
none of this was visible on the night.

---

## [2026-08-31] A failed component has no HTTP surface, and that is the reported behaviour

**Why:** `#83` had argued since 2026-08-04 that a component whose `__init__` fails should keep
its routes: a PHD2 connect failure removes the imager and guider entirely, so
`GET /unit/imager/start_exposure` answers 404 with no client-side override able to reach it,
and the live schema carried 50 paths with no `imager`, `guider` or `covers` route on it. That
was `epic:unit-lifecycle`'s leading invariant -- *every component route is registered
regardless of hardware state*.

The premise had never been checked, and it does not hold. `MAST_control` and the GUI tree
contain no `/unit/{mount,covers,focuser,stage,imager}/...` call anywhere; the shared plan
client's entire unit vocabulary is `status` (GET), `abort` (GET) and `execute_assignment`
(PUT), all three on the unit router, which `mount_routers` mounts unconditionally. So the
component routes are operator and debug surface, and the diagnosis they would carry is
already on the unit path: `Unit.why_not_operational` returns the init errors and `status()`
reports `mount=None` / `covers=None` per component.

What settled it is the one route that already survives a component failure.
`/unit/start_acquisition_and_guiding` registers whether or not the guider exists, because
`Acquirer.__init__` only assigns attributes -- so with the guider unbuilt it accepted the
call, returned `Ok`, and died on `assert self.unit.guider is not None` in a worker thread,
after `unit.errors` had been cleared one line above. **Route survival moved the failure rather
than reporting it.** Four ways of preserving the component surface were priced against that,
including a refusing placeholder satisfying the `Component` ABC; each bought a fixed schema at
the cost of a mechanism, and none bought a report anyone reads.

**What:** the invariant is dropped. A component that failed to build has no routes, and
`#83` was repurposed to the work its own evidence justifies -- making the failure legible
where it is actually read.

`Unit.why_not_operational` no longer returns `self._init_errors` and stops. An init error is
one reason among the others, and truncating there meant a unit with a failed component, a
disconnected mount and a stage off its preset reported the component failure alone -- one
restart per reason. `operational`'s early return stays, because `all()` over a component set
missing its failed members answers `True` for a unit that failed to build half of itself;
that asymmetry now carries a comment, being the kind a later reader would otherwise "fix".

`Acquirer` checks `REQUIRED_COMPONENTS` at the endpoint, before it touches PWI4, and returns
an envelope naming every missing component in one answer rather than the first. No thread is
spawned, so nothing can answer `Ok` for work that will not run -- and `Unit.execute_assignment`
gets the refusal too, which is the plan client's path. `do_acquire` keeps a guard for callers
that did not check and records on `unit.errors`, which is what `/unit/status` publishes.

**Implications:** two units on the same commit still expose different endpoint sets depending
on what enumerated at boot, and that is now accepted rather than tracked. Any future client
that wants to address a component directly must read `/unit/status` first; the OpenAPI schema
is not a contract about which components exist. The remaining reporting defects are upstream of
this and unchanged -- `#84` and `#91` manufacture the wrong message inside a component's own
constructor, so what this makes sure gets *reported* may still be *wrong*.

`assert` is not a precondition. Six of them guarded the acquisition path against a state that
occurs whenever PHD2 fails to connect; they stated the state could not happen, reached only the
log when it did, and vanish entirely under `-O`. A source-inspection test keeps them out.

---

## [2026-08-30] The lint gate enforces a named rule set, not ruff's moving defaults

**Why:** the `lint` job had been red on every run since CI landed on 2026-08-09 -- 20
consecutive failures while the Windows test job passed throughout. A signal that is always
red cannot report a regression: a change introducing a genuine finding lands into an
already-failing job, and no reviewer can separate it from the standing count without
diffing raw job output. #172 registered the state; MAST_common#88 and MAST_common#89 worked
the same problem first and are the precedent this follows.

The 75 findings were two debts, and only one had been opted into. `ruff.toml` declared ten
rule families under `extend-select`, which *adds* to ruff's own defaults rather than
replacing them -- and 0.16's defaults enable ASYNC, TRY, S, PYI, RUF, LOG, PLR, C4 and TC on
top of the historical E4/E7/E9/F. So 53 of the 75 came from tryceratops, pylint-refactor, RUF
and flake8-bandit, families nothing in this repo had adopted. They arrived with the version
pin in `53e5de3`, not with any code change, and the effective rule set would have moved again
at the next bump.

**What:** three moves, mirroring MAST_common#89.

`select` replaces `extend-select`, fixing the rule set to the ten families the file's own
comment documents. `[lint.mccabe] max-complexity = 17` is a ratchet at today's worst function
(`solvers/astrometry_dot_net.py: parse_solver_output`); the two others over the default 10 are
`phd2/phd2.py: start_exposure` and `imaging/stage_geometry.py: find_spec_stage_position`, both
at 11, and #172 carries the list. There is no `ignore` line: MAST_common needs `N999`
suppressed because its repo root *is* the `common` package, so the module path walks up into
CI's `MAST_common` checkout directory, but this repo has no root `__init__.py` and the chain
stops at `src/` -- verified under a CI-named directory.

The 22 remaining findings resolved three ways. Nine are mechanical -- seven E501 (a log
f-string, a commented-out expression, and five rows of the two PHD2 event-protocol reference
tables), a trailing-whitespace pair inside a dead string literal, and `QualityState` becoming a
`StrEnum`. Eight sat in two files their own successors already name as superseded -- `coma.py`
(`optical_center.py` describes it as the sketch "whose least-squares solve and return were left
commented out", which is exactly its `A`/`C` findings: the linear system is built and never
solved) and `find_vertical_obstruction.py` (`mirror_shadow.py`'s column-sums predecessor).
Nothing imported either; both are deleted. The last one is not lint and is not fixed here.

**Rejected:** *adopting the wider default set on purpose.* Defensible, and it surfaced real
material -- 22 TRY002 sites raising bare `Exception`, six consecutive `exit(0)` calls in
`imagers/ascom.py` with copy-pasted unreachable code between them. But adopting nine rule
families is a fleet decision taken once, in MAST_common, not repo by repo, and taking it inside
a burndown would have bundled a standards change with a cleanup.

*Refactoring the three C901 functions to keep the default 10.* Tighter, and it was considered:
two are one branch over. `parse_solver_output` at 17 is a real refactor of the astrometry.net
output parser, and a refactor of the acquisition path does not belong in a lint pass.

*Clearing `dec_avg_rad` as the `F841` it is reported as.* It is the orphan of a `cos(dec)`
correction that was commented out when the RA wrap-around fix replaced the expression, so
`delta_ra_arcsec` is now an RA-coordinate difference. That is correct for the PWI4 offset,
whose `ra` axis is documented as the target RA coordinate -- but the same un-scaled number is
also compared against `ToleranceConfig.ra_arcsec`, persisted as `Correction.ra_delta`, and used
to pick the gradual-approach rate. Deleting the variable would erase the only trace of the
question. It keeps its line under `# noqa: F841` naming #191.

**Unsettled:** `max-complexity = 17` leaves headroom that the default 10 denied -- fourteen
functions sit at exactly 10 today and could grow to 17 unremarked. The ratchet only guarantees
the tree gets no worse than its worst point, which is a weaker promise than it looks. Whether
the 22 TRY002 sites should become domain exceptions is a fleet question MAST_common#88 raises
and neither repo has answered.

**Implications:** a red `lint` job now means a regression in this PR, which is the whole point
of it blocking. Anything raising a function past complexity 17, or landing a finding in the ten
families, fails the build rather than joining a standing count. `ruff check .` locally reports
only what the contributor introduced.

---

## [2026-08-19] The API root redirects to `/docs`, and ReDoc is off for real

**Why:** the unit served nothing at `/`. `create_app()` registered `/favicon.ico`, the unit
router and the component routers, and no root route -- so `http://<unit>:8000/` answered
`404 {"detail": "Not Found"}`. That is the address an operator types by hand, the one a
bookmark holds, and the one the unit's `MAST Unit (FastAPI)` desktop shortcut pointed at
(MAST_provisioning#54). Until #39 there was nothing better to offer: the seven tags in the
live schema were subsystem names, redundant with the path prefix. With the tier tags applied
across the surface, `/docs` became a page worth landing on -- the umbrella (#42) is trialing
it as the API's canonical live contract location -- so the root now sends callers there.

**What:** `read_root` in `src/app.py`, a `@app.get("/", include_in_schema=False)` returning
`RedirectResponse(url="/docs")`. Registered next to `read_favicon`, in the factory rather
than in the `__main__` block, so an imported `app` carries it (#114). It is out of the schema
deliberately: every documented route carries exactly one tier tag, and `/` is navigation, not
an operation a consumer calls.

The same change corrects `redocs_url=None` to `redoc_url=None`. `FastAPI.__init__` absorbs an
unknown keyword into `**extra` and raises nothing, so the misspelled parameter had been inert
for as long as it stood and **ReDoc was serving at `/redoc`** -- confirmed by the new test,
which returned 200 against the pre-fix app. The intent recorded in the line was evidently a
single docs surface; that is now what runs.

**Rejected:** *a landing page at the root* -- a small HTML index of the unit's tools. It
duplicates what Swagger already renders, and it would be a second surface to keep in step
with the tiers the moment one changed. *Repointing only the desktop shortcut* (which
MAST_provisioning#54 does anyway) -- it fixes one caller and leaves the 404 for every other
way the root is reached. *Leaving ReDoc up as a second view* -- ReDoc does not render the tag
groups as the contract tiers the epic is establishing, so it would present a flatter,
competing account of the same API.

**Unsettled:** `create_app()` still passes `debug=True`, which was outside this change and is
not a docs-surface question. `read_favicon` still redirects to `/static/favicon.ico`, which
nothing mounts -- so the favicon 404s one hop later; it was left alone rather than folded in.
Whether `/docs` should be reachable at all on a production unit (it is an interactive client
against live hardware) has not been asked; the epic's premise is that it should.

**Implications:** the provisioning shortcut, the vault's contract records, and anything else
citing a unit's HTTP entry point can name `/docs` and have the bare root agree. #170 carries
the two fixes.

---

## [2026-08-11] Contract checks assert set equality against a known-violations list

**Why:** The endpoint contract's static invariants had no enforcement, and three of them
regressed or were found inert *because nothing checked them*: invariant 9 broke within hours
of being written down (#102's `run_acquisition`), MAST_common#45's twelve undeclared abstract
signatures went uncounted until somebody thought to ask, and MAST_common#46's exposure-series
guard had never executed once since it was written. All three are questions about the shape
of the source, answerable statically, needing no hardware and no app fixture — so they could
have been checked at any point in the last two years.

**What:** `tests/contract/` — four AST checks (invariants 3, 4, 9, and the interface half of
10), each with a `KNOWN_*` dict of today's violations keyed to the issue that owns fixing
them. Three decisions inside that are worth recording:

- **Set equality, not `xfail` per item.** #52's design says xfail-keyed, and for the
  app-dependent rows that is right. For these it is not: an `xfail` catches a new violation
  but not a *stale* marker — an item fixed elsewhere leaves an `xpass` that is easy to
  configure into silence, and the list then encodes whatever was true the day it was written.
  That is precisely the failure mode MAST_common#45 warns about for hand-kept lists. Checking
  both directions means an issue landing must remove its entry, and a list that drifts from
  the tree is red.
- **Every detector is exercised over a synthetic source with a known answer.** Each real
  assertion is "no unexpected findings", which a *broken* detector satisfies as perfectly as
  a clean tree does. Without the synthetic case these checks would be unfalsifiable, which is
  the same defect as having no check. This was not hypothetical: the first run of the common
  scans passed over zero files, because the exclusion of `common` (correct for the unit tree,
  where an untracked sibling clone sits inside `src/`) was matched against absolute path parts
  and so also excluded everything under `COMMON_ROOT`.
- **Known lists key on (module, subject), never on a line number.** #81's inventory recorded
  `zwo.py:148` and `imagers/ascom.py:806`; both had drifted to 151 and 812 by the time the
  check was written, with nothing about the dispatch sites having changed.

**Implications:** the checks find more than the tickets recorded. The flag-balance check finds
**seven** unbalanced activity flags where #44 listed four — `StageActivities.Aborting`,
`ImagerActivities.StartingUp` and `UnitActivities.PreGuiding` were in no inventory. Two
scoping rules were needed to get there and both are load-bearing: only unit-owned activity
enums are judged (`common/activities.py` declares the whole fleet's, so scanning the unit tree
against MAST_spec's and MAST_control's reports 60-odd findings that are all false), and
zero-valued `Idle = 0` sentinels are not flags.

The checks live in this repo rather than in MAST_common even though two of them scan `common`:
#52 hosts the contract checks, the unit's CI already checks out `common` as a sibling, and the
dead-precondition check *must* see both trees — `require_open_exposure_series` is defined in
`common` and its callers would be the unit's backends, so a MAST_common-only check would start
reporting a false positive the moment the unit wired it up.

---

## [2026-08-10] `app.py` is a factory, not a module with side effects

**Why:** The HTTP surface was unreachable from anything but `python app.py`, which made
the endpoint contract (#42) unenforceable — you cannot assert a route table you cannot
construct. Three separate couplings did it:

- All six `app.include_router(...)` calls sat inside `if __name__ == "__main__"`, so an
  imported `app` had one route (`/favicon.ico`) while the tree registered 74 operations.
- Module scope started PWI4, PWShutter and ps3cli and blocked up to 30 s connecting to
  PWI4. On a unit machine that drives the real telescope, so `tests/conftest.py` blocks
  process launches wholesale — a tripwire whose own docstring names this file as the
  reason and asks for this fix.
- `lifespan` called `Unit()` while `Unit` was imported only inside the `__main__` block.
  Under `python app.py` the global happened to be bound in time; under any other entry
  point the call raised `NameError` into a bare `except Exception`, and the unit's
  lifespan hooks were skipped silently. (`Unit` is a singleton with an `_initialized`
  guard, so the second construction was a no-op rather than a duplicate instance — what
  was broken was the dependency on a global another code path happened to bind.)

**What:** `create_app(unit=None)` builds the app and mounts the routers;
`start_supporting_processes()` holds the spawns; `main()` sequences configuration
validation, `Unit()`, both of those, and uvicorn. `lifespan` closes over the unit the
factory was given. `python app.py` performs the same steps in the same order as before —
the spawns still run ahead of the configuration check, because that is the order module
import used to impose.

`create_app`'s `unit` parameter is deliberately unannotated: annotating it `Unit` would
require a module-scope `from unit import Unit`, which drags in the Windows / driver /
Mongo chain the factory exists to keep out of app construction.

Router mounting also became a loop over `COMPONENT_ATTRIBUTES` rather than six
`if unit.<component>:` branches. Same semantics, same order, and it gives #52's manifest
a single place to read the component list from.

**Implications:** `TestClient(create_app(unit))` reaches the real routes, which unblocks
#52's Phases 1-4. There is no module-level `app` object any more, so `uvicorn app:app`
is no longer a usable entry point — nothing used it, and it was one of the paths where
the silent `lifespan` failure above would have bitten.

One discovery worth carrying into #52: on FastAPI 0.139 `include_router()` does **not**
flatten into `app.routes`. It appends a single `_IncludedRouter` wrapper whose entire
interface is private, so mounted paths are not enumerable there. The public reading is
`app.openapi()["paths"]`, which is what `tests/test_app_factory.py` uses and what the
anchor test will have to use — with the caveat that a route registered
`include_in_schema=False` is invisible in it (nothing in the unit sets it today).

---

## [2026-08-06] Retire the `src/common` submodule; MAST_common is a sibling clone

**Why:** Two mechanisms were resolving the same package, and only one of them was
real. At runtime the service starts with `AppDirectory = <ProjectDir>\src` and no
`PYTHONPATH`; `import common` was satisfied by the venv's `mast.pth`, which puts the
flat top folder (`<top>/`) on `sys.path`, so it resolved to the **sibling clone**
`<top>/common/` — never to `src/common`. The submodule was carrying a gitlink that
nothing consumed, pinned at `07cee90` and by 2026-08-06 several merges stale.

Worse than redundant: an *uninitialised* `src/common` is an empty directory, which
Python can treat as a namespace-package portion named `common`. A real package with
`__init__.py` still wins, so nothing broke — but the same emptiness did make ruff's
first-party classification machine-dependent (see `ruff.toml`), and it is a
shadowing hazard that only ever resolves correctly by luck of precedence.

**What:**
- `git rm` of the `src/common` gitlink and of `.gitmodules` (it held nothing else).
- `CLAUDE.md` imports `@../common/CLAUDE.md` instead of `@src/common/CLAUDE.md`.
- `ruff.toml` drops `extend-exclude = ["src/common"]` — there is nothing inside this
  repo to exclude. `known-first-party = ["common"]` stays, and matters *more* now:
  the package is outside the repo, so ruff's path-based resolver cannot classify it
  at all.
- `tests/conftest.py`, `README.md`, `.vscode/launch.json` updated to the sibling path.

**Consequence:** a clone of this repo alone is not runnable. It needs the flat layout
(`<top>/common/` beside `<top>/unit/`) and the `mast.pth` that MAST_provisioning
writes into the venv. `git submodule update --remote` is no longer how this repo gets
its `common`; a `git pull` in the sibling clone is. The fleet-wide `MAST_common/CLAUDE.md`
still documents the submodule layout for the other consumers and now disagrees with
this repo — it should be reconciled when they follow.

---

## [2026-08-02] The endpoint-contract change does not reach `main` without hardware verification


**Why:** The contract remediation (#42) is verified by ruff, by pytest suites, and by a smoke
harness on labcomp2 -- and all three share one blind spot. Every component under test is built
with `object.__new__` and handed a recording stand-in for the PWI4 client or the camera, because
the real ones need a telescope. That setup answers *did the handler refuse*, *did it delegate*,
and *what shape went on the wire*. It cannot answer whether the mount still slews, whether the
focuser still reaches its target, or whether `/unit/status` still parses downstream. The two
defects most likely to escape are precisely the ones a stand-in cannot see: a move that silently
no-ops, and a status field consumers read positionally.

The units make the gap easy to underestimate. `mast-unit` has been **stopped on all four since
2026-07-08**, and they track `main` by `git pull`, so a merge looks inert -- right up until the
next pull takes the entire set at once, on the first service start in weeks.

**What:** Merging `eli/endpoint-contract` into `main` requires a hardware pass on one unit
first, item by item, with evidence recorded on the integration PR (#77). Held as a **draft** so
the requirement is mechanical rather than a note someone has to remember; leaving draft is the
signal that the checklist is complete. The gate sits at that boundary only -- the tranche PRs
merge *into* the integration branch on code review alone, which is what the branch is for.

The checklist lives on #77 rather than here, since it is per-tranche and changes as tranches
land. Two limits are worth recording as durable facts rather than checklist items:

- **The imager verbs cannot be hardware-tested while `imager_type` is `phd2`.**
  `units.common.imager.imager_type` is `phd2` fleet-wide with no unit overriding it, so the
  ASCOM and ZWO code paths are never imported. Pointing a unit at `ascom:...` first requires the
  stale-import fix (#71/#72) -- on `main` that backend does not import at all.
- **The ZWO paths are out of reach entirely** until some unit is configured for that backend.
  They stay stand-in-verified, and that should be stated rather than glossed.

**Implications:** "Tests pass" is not a merge argument for this change, and neither is "it is
only an API shape". Anything that cannot be exercised on hardware ships explicitly labelled as
unverified, or does not ship. The same reasoning applies to the sibling epics when the contract
extends to `MAST_control` and `MAST_spec`.

---

## [2026-08-02] /mount/goto delegates to the maintained slew; alt/az deferred to its own endpoint

**Why:** `mount.goto()` was a second implementation of the slew. It called
`pw.mount_goto_ra_dec_j2000` directly and skipped `start_activity(MountActivities.Slewing)` and
`self.target`, which the maintained `goto_ra_dec_j2000` sets. So a slew commanded through the
API was invisible to `wait_until_settled(SettleMode.SLEW)` and to mount status -- the mount
looked idle while it moved. This is invariant 2 of the endpoint contract (#42), and this fork is
the example that motivated the whole review.

**What:** `endpoint_goto` is a thin handler over the maintained method: check `connected`,
delegate to `goto_ra_dec_j2000`. `mount.goto()` is gone, and so is `goto_ra_dec_apparent` --
unrouted, zero callers, and it carried the same missing-envelope defect.

**Alt/az is deliberately *not* part of this endpoint** (decision revised 2026-08-02, reversing
the 2026-07-20 contract note's "`goto` gains alt/az"). Horizontal pointing is not the same
operation with different numbers:

- **Tracking has to be stopped for it to mean anything.** With tracking on, the mount
  immediately starts drifting off the commanded alt/az -- the pointing the caller asked for
  does not hold. So the operation is "stop tracking, then slew", which is a different contract
  and a different abort/settle story, not an extra pair of query parameters.
- **The input validation differs.** Alt/az is decimal degrees; RA/Dec is conventionally
  sexagesimal (and `unit.expose` accepts both forms for RA/Dec). Folding them into one handler
  means one endpoint with two validation regimes selected by which parameters arrived.
- Its `target` bookkeeping also differs, since `status()` renders a tuple as RA/Dec and would
  mislabel a horizontal target.

Removing it also removes the argument plumbing it forced: with one coordinate system,
`ra_j2000_hours` / `dec_j2000_degs` are simply **required**, and FastAPI rejects a missing or
half pair with a 422 before the handler runs. The hand-rolled "exactly one complete pair"
validation (mixed pairs, half a pair, no coordinates) is gone with it.

Two decisions that stand:

- **Decimal only, for now.** `/mount/goto` previously typed its coordinates `float | str`,
  which was a lie: PWI4's client does `float(value)`, so a sexagesimal string raised inside the
  client and surfaced as a 500. Typing them `float` makes that a clean 422 instead. Sexagesimal
  RA/Dec is a reasonable future addition here (`common.parsers` already has the two parsers);
  it was the *azimuth* that had no usable parser, and that concern leaves with alt/az.
- **`GET` -> `PUT` applied here, not deferred to #48.** Invariant 5, and safe to take now: the
  only live cross-repo calls into the unit are `status`, `execute_assignment` and `abort`, and
  `/mount/goto` has no automated caller. #48's risk lives in `abort` (called as `GET` from
  `common`), not here. A slew is also the least defensible route to leave on `GET`, where a
  caching proxy or a Swagger "try it out" can fire it.

**Implications:** `/mount/goto` is behavior-preserving from a caller's perspective except the
verb and the parameter names, both safe because nothing automated calls it; what changes is
that a slew commanded through it is now tracked like any other. The alt/az endpoint is future
work (its own issue), and the contract note's goto row needs the same correction.

Two adjacent fixes came out of this and are in the same change, since both are in the status
field an operator reads immediately after issuing a goto:

- **`target_verbal` was rendering declination as arcseconds.** `Angle(self.target[1],
  unit='arcsec')` on a value that is degrees: a target at Dec +30.5 displayed as `0:00:30.500`
  instead of `30:30:00.000` -- off by 3600. Display-only, but the display an operator uses to
  confirm where the telescope is going.
- **The rendering moved out of `status()` into `Mount.target_verbal()`**, which is what makes it
  testable without a live mount (`status()` needs `pw.status()`, the ASCOM dispatcher and the
  power switch), and thins the status handler in the direction invariant 6 wants.

---

## [2026-08-02] Response-envelope remediation, part 3: the envelope belongs to the endpoint, not to status()


**Why:** `/unit/status` returned a `CanonicalResponse` while every component `/status` returned a
bare typed model (`MountStatus`, `FocuserStatus`, `CoverStatus`, `StageStatus`, `ImagerStatus`),
so a consumer could not write one status parser. The real cost is in `MAST_common`'s client:
`BaseApi._common_get_put` unwraps a `1.0` envelope and hoists remote `errors` into the caller's
error list, but a bare model takes the "NON canonical response" branch -- a warning on every
poll, and **no error channel at all**, since a typed model has nowhere to put `errors`. Control's
own idiom (`if not canonical_response.succeeded: ... abort()`, `common/models/plans.py`) is
therefore dead code when pointed at a component `/status`: a powered-off or faulted component
answers with a status model and the client scores it a success. That is a poor foundation for
invariant 3 (#43), which makes `/status` the completion-detection surface.

**What:** The wrapper moved to the endpoint boundary. All six routed `endpoint_status` handlers
return `CanonicalResponse(value=self.status())`; every `status()` keeps returning its bare typed
model. `Unit.status()` -- which wrapped *internally* -- now returns `FullUnitStatus`, and
`Unit.endpoint_status()` does the wrapping (keeping the `serialize_ip_addresses` call at the
boundary, where it always ran).

**Why not the other two options:** #47 framed this as "components wrap up to match the unit, or
the unit unwraps down to match the components." Both are wrong.

- *Unwrapping down* standardizes on the broken half: it makes the warning branch the official
  path for status, permanently forecloses an error channel on the completion surface, and needs
  an explicit carve-out in invariant 4.
- *Wrapping `status()` itself* cannot work. `FullUnitStatus`'s fields are **typed as** the
  component status models and `Unit.status()` populates them by calling each component's
  `status()` directly, so a `CanonicalResponse` cannot go in a field typed `MountStatus`. Forcing
  it through would nest envelopes inside the payload, turning `mount.tracking` into
  `mount.value.tracking` -- a field-path change in disguise, and every consumer of it fails
  *silently*: `MAST_control`'s `status_from_dict` catches the validation failure and falls back to
  `BaseStatus(detected=False, operational=False)` (so a healthy fleet reads as dead in the
  dashboard, with only a log line), `MAST_gui` does `FullUnitStatus(**value)`, and the GUI's SSE
  handler walks cache paths by field-name string and warns-and-continues on a miss. There are
  also live internal typed consumers -- `acquisition.py` and `acquirer.py` read
  `mount.status().ra_j2000_hours` as attributes.

`status()` has two callers with different needs -- the route wants an envelope, internal
composition and logic want the typed model. Serving both is not a compromise; it is invariant 6,
and every component already had the `endpoint_status` / `status` split to hang it on.

**Implications:** `FullUnitStatus` is untouched -- no field renamed, nothing nested -- so the
GUI, control's cache and the SSE walk are unaffected. `/unit/status`, the only live cross-repo
status consumer, keeps its wire shape byte-for-byte; only *where* the wrapping happens moved. The
five component `/status` routes do change on the wire (they gain the envelope, which is the
point) and have no automated consumers -- they are operator and Swagger surface. Consequently
this tranche needs **no `MAST_common` or `MAST_gui` change and no coordinated deployment**: the
bump-common-then-deploy-everything lockstep that #47 was expected to require does not apply. It
still applies to #48 and to any future change to the envelope itself.

---

## [2026-08-02] Response-envelope remediation, part 2: imager backends agree, annotations enforce it

**Why:** The imager verbs were the least consistent surface on the unit. `ASCOMImager` returned
proper envelopes with `errors=["not connected"]` / `["not exposing"]`; `ZWOImager` returned
`None` from the same verbs and did not import `CanonicalResponse` at all. Because
`Imager` is a pure delegating wrapper, the backend a unit happens to run decided what a caller
saw -- the same `PUT /unit/imager/stop_exposure` was an envelope on an ASCOM unit and `null` on
a ZWO one. `Imager` also advertised the defect in its own signatures as
`-> CanonicalResponse | None`; the `| None` *was* invariant 4's breach, written down.

**What:** ZWO's `abort` / `stop_exposure` / `abort_exposure` / `start_exposure` return envelopes,
using ASCOM's existing error strings verbatim so the two backends are indistinguishable to a
caller. `Imager`'s annotations for `abort`, `endpoint_abort`, `start_exposure`, `stop_exposure`
and `abort_exposure` drop `| None`, which makes a type checker reject a future backend that
returns nothing.

Two offenders outside the #47 audit list came out of the alignment and are fixed here, since
"the two backends agree" is false without them:

- **`ASCOMImager.abort_exposure` had its own `None` path** -- it appended `"not connected"` to
  `self.errors` and then bare-`return`ed, so the reference implementation was not actually clean.
- **`ZWOImager.start_exposure` returned `None`** while swallowing every exception into
  `self.errors`, so a failed exposure start reported success. It now ends the way ASCOM's does.
- **`PHD2Connector.abort` was `pass`** and `endpoint_abort` returned `stop_capture()`'s `None`.
  Both return `Ok`. Behavior is unchanged deliberately -- whether a PHD2 `abort` should do more
  than nothing is a question for #43, not an envelope fix.

**Implications:** Three decisions worth recording as *not* taken.

1. **The annotations were tightened only where the claim is now true.** `startup` / `shutdown`
   keep `| None`: `PHD2Connector.startup` is `pass`, `ASCOMImager.shutdown` falls off the end,
   and `ZWOImager` delegates to `super().startup()`. Dropping `| None` there would assert
   something false. That chain is the remaining #47 work on the imager, tracked in the issue
   rather than folded in silently. `connect` / `disconnect` keep `| None` for the part-1 reason:
   #42 deletes them.
2. **The backend contract already exists, in `MAST_common`.** The #47 plan assumed no backend
   ABC and proposed adding a Protocol under `src/imagers/`; that was wrong.
   `common/interfaces/imager.py` defines `ImagerInterface(Component, ABC)` with
   `@abstractmethod stop_exposure` / `abort_exposure`, and all four implementers
   (`ZWOImager`, `ASCOMImager`, `Imager`, `PHD2Connector`) derive from it. No new abstraction
   was introduced.
3. **The ABC's own return annotations are deliberately left for a separate change.** Declaring
   `-> CanonicalResponse` on `ImagerInterface` is the single-source-of-truth fix and is what
   would bind *future* backends, but it edits `MAST_common`, which means a submodule PR, a
   gitlink bump here, and re-syncing the other three `common/` checkouts. `ImagerInterface` is
   implemented only in MAST_unit (verified across control, spec and gui), so that change is
   safe whenever it happens and nothing waits on it. It is a cross-repo step, not an oversight.

---

## [2026-08-02] Response-envelope remediation, part 1: refusals are returned, not dropped

**Why:** Invariant 4 of the endpoint contract (#42) says every routed handler returns a
`CanonicalResponse`, with failures as `errors=[...]` -- never an implicit `None`, never an
exception across the HTTP boundary. #47 audited the violations. The consumer-visible harm is
not the missing envelope itself but what it hides: a handler that falls off the end sends a
`null` body, and `covers.open` / `close` used a bare `return` on the not-connected path, which
over HTTP is a success-shaped empty response. A caller cannot distinguish "I refused" from
"it worked."

**What:** The offenders in this tranche now return an envelope --
`mount.goto_ra_dec_j2000`, `unit.abort`, `focuser.shutdown`, `covers.open` / `close` /
`shutdown`, `focuser.endpoint_move_in` / `_out` (were discarding `move()`'s response), and the
`/focuser/position` getter (was a raw `int`).

Two of these needed more than a `return` statement:

- **`focuser.endpoint_set_position` returned `Ok` even when nothing moved.** The refusal
  decision (not-powered / not-connected) lives in the `position` property setter, and a Python
  setter cannot return anything -- assignment discards it. Extracted `Focuser.goto_position()`,
  which owns the decision and returns a `CanonicalResponse`; the setter delegates to it and
  drops the result, so the existing `self.position = x` call sites (autofocusing, `move`,
  `goto_known_as_good_position`) keep working unchanged. The endpoint calls `goto_position`
  directly. Re-checking the preconditions inside the handler was the alternative and was
  rejected: it duplicates the decision and puts logic in a handler, violating invariant 6.
- **`covers.shutdown` on the not-connected path returns `Ok`, not an error.** Powering off
  *is* the shutdown for a disconnected cover -- it succeeded. Only `open` / `close` genuinely
  could not act, so only those two report `errors=["not connected"]`.

`Imager.connect` / `disconnect` also return `None` and were deliberately left alone: #42 slates
them for deletion (not ABC-enforced, unused, Arie OK'd), so fixing them is work that gets
deleted.

**Implications:** Six component endpoints change what they put on the wire, all in the
refusal direction -- a caller that previously got `null` or an empty body now gets
`{"api_version": "1.0", "errors": [...]}`. Nothing live consumes them: the only cross-repo
calls into the unit are `GET /unit/status`, `PUT /unit/execute_assignment` and
`GET /unit/abort`, and of those only `unit.abort` is touched here (it gained an envelope where
it sent `null`). No `MAST_common` or `MAST_gui` change, so no submodule-bump lockstep.

Behavioral verification cannot happen on a development Mac: `focuser.py`, `mount.py` and
`covers.py` all import `win32com` at module scope, so the three files changed here are
un-importable off Windows and the pytest suite skips (as README already documents). This
tranche was verified by ruff (no new findings against `origin/main`) and byte-compilation; the
refusal paths need an HTTP smoke pass on a unit, and permanent coverage belongs to the #52
contract suite rather than to hand-written per-site tests that could only ever run on the
units.

---

## [2026-07-23] Fixed limit frame sent verbatim; per-call endpoint override dropped

**Why (verbatim):** The `fixed` arm routed the DB rectangle through `ImagerRoi`,
whose `model_post_init` conditioning shifts and shrinks it (−1 center bias, mod-16 /
mod-4 trim for the max supported binning — see MAST_common#17). That conditioning is
unnecessary for the limit frame: PHD2 applies the camera alignment constraints
itself (upstream PRs #1374–#1376, present in the deployed MAST build), and
`set_limit_frame` takes unbinned full-sensor coordinates. A deliberately placed
frame must not move.

**What (verbatim):** The `fixed` arm now builds the ROI with
`ImagerRoi.verbatim(...)` (MAST_common, same day) — the configured rectangle IS the
wire value. The interim configured-vs-applied WARNING is removed (nothing mutates
anymore). Tests pin verbatim pass-through, including a rect conditioning would
demonstrably have mutated and one with camera-illegal odd dimensions.

**Why (dropped):** A per-call override — `limit_frame_mode` (+ rect) parameters on
`endpoint_start_acquisition_and_guiding`, threaded through `Acquisition` into
`start_guiding()` — was considered as an alternative to DB updates. Dropped because
of forgotten-on-restart: `validate_guiding()` stops and restarts guiding internally
via a bare `self.start_guiding()`, so a pass-through override would silently revert
to the DB mode mid-session; stashing the override on the connector would fix that
but reintroduces exactly the sticky hidden state (PHD2's registry-persisted limit
frame) this feature exists to escape.

**Implications:** The DB `phd2.limit_frame` document remains the single source of
truth for the guiding-phase limit frame; per-call experimentation means editing the
DB doc. If the endpoint override is ever revisited, the internal-restart path must
carry the override explicitly (e.g. on `Acquisition`) before it is trustworthy. The
existing `use_set_limit_frame` endpoint parameter is unaffected — it governs only
the acquisition-phase (sky/spec) exposures.

---

## [2026-07-23] Limit-frame config selects by `mode`; `start_guiding()` dispatches on it

**Why:** Companion to MAST_common's same-day rename of `phd2.limit_frame` from an
enabled-flag to a `mode` discriminator (`derived | full_frame | fixed`) — the flag
read backwards (`enabled: false` was the state operators actually want) and an
incomplete rectangle degraded silently to the derived ROI. Renamed before any
merge/deploy, so no migration.

**What:** `start_guiding()` replaces the boolean + `has_roi` conditionals with a
three-arm `match` on `LimitFrameMode`: `full_frame` → `use_set_limit_frame=False`
(reset to full frame), `derived` → the fiber/margin-derived guiding ROI as before,
`fixed` → the configured rectangle through `ImagerRoi` (the conditioning WARNING
from the 2026-07-22 entry below stays on the `fixed` arm). Tests updated to the
mode vocabulary; the no-DB-section safe-to-land invariant is unchanged.

**Implications:** Deploy-time DB docs use `{ mode: "full_frame" }` for hand-patch
parity, `{ mode: "fixed", x, y, width, height }` for an explicit band. A rectangle
under a non-`fixed` mode now fails config parse loudly instead of being ignored.

---

## [2026-07-22] Establish a pytest `tests/` harness; first suite guards the limit-frame RPC contract

**Why:** The `phd2.limit_frame` work (#29, issue #51) was validated by one-off
bench scripts on labcomp2 (2026-07-07); those runs proved the behavior once but
protect nothing against regressions. The repo had no test harness at all.

**What:** `tests/` with a pytest suite that drives the **real**
`PHD2Connector` methods with mocked collaborators — no PHD2 process, no
hardware, no Mongo — asserting on the exact RPC stream
(`set_limit_frame` / `guide` / `capture_single_frame`):

- The four `phd2.limit_frame` states: disabled -> `roi: None` (full frame);
  enabled + rectangle -> applied after `ImagerRoi` conditioning (mod-8 width /
  mod-2 height at all binnings, optical-axis centering — caught by the first
  Windows run: (3031, 2692, 2000, 400) reaches the wire as (3038, 2693, 1984,
  396)); enabled without rectangle -> the derived guiding ROI; **no DB section
  -> identical to deployed behavior** (the safe-to-land invariant).
- Ordering: the limit frame is set before the `guide` RPC.
- Scope pin: acquisition-time `start_exposure()` keys off
  `ImagerSettings.use_set_limit_frame` alone — the config section must play
  no role there.

Connectors are built via `object.__new__` (bypassing the heavy `__init__`)
with a real `PHD2Config` — the pattern proven on the 2026-07-07 bench.
`tests/conftest.py` bootstraps `sys.path` to `src/` and shims `Filer` on
Darwin (unsupported there). The import chain is Windows-only today
(`stage.py` uses pyximc names at module level), so the suite runs in the unit
venv and skips cleanly elsewhere. `requirements-dev.txt` declares pytest.

**Implications:** Guiding/config changes should extend this suite rather than
add bench one-offs; the labcomp2 bench remains for what needs a live PHD2 or a
real camera. This executes the unit-side half of the 2026-07-07 bench's
TEST-MIGRATION plan; the common-side half lives in `src/common/tests/`.

---

## [2026-07-02] Guiding limit frame comes from `phd2.limit_frame` config, not code toggles

**Why:** Two things about the PHD2 limit frame (the sub-frame PHD2 confines
guide-star selection to) were hard-wired: whether it is applied at all was a code
path Oren hand-toggled on the production machine (the `# oren` branches in
`src/phd2/phd2.py`), and the rectangle itself was derived at guiding time by
`Guider.make_guiding_settings()` from the fiber position/margins in
`guiding.rois`. Both need to be operator-tunable without editing deployed code.

**What:** `PHD2Connector.start_guiding()` still calls `make_guiding_settings()`
for exposure/gain/binning (and as the ROI fallback), but the limit frame is now
governed by the DB-persisted `phd2.limit_frame` section (see `LimitFrameConfig`
in MAST_common, bumped here):

- `enabled: false` → `guide()` resets the limit frame (`set_limit_frame(None)`,
  full-frame star selection) — the behavior Oren previously got by editing code.
- `enabled: true` with a configured rectangle → that rectangle (unbinned camera
  pixels, conditioned through `ImagerRoi`) is the limit frame.
- `enabled: true` without a rectangle (section absent, or width/height 0) → the
  fiber/margin-derived guiding ROI is used, exactly as before.

The `# oren` hand-toggle markers were removed: the "reset the limit frame"
branch is now a legitimate, configuration-selected path. Acquisition-time limit
frame control (`use_set_limit_frame` on the acquisition API and the fcu_v2
override in `acquirer.py`) is untouched — this change only re-sources the
guiding-time decision.

To set the frame for all units (Mongo on `mast-ns-control`, db `mast`):

```js
db.units.updateOne(
  { name: "common" },
  { $set: { "phd2.limit_frame": { enabled: true, x: 3031, y: 2692, width: 2000, height: 400 } } }
)
```

(or per-unit by matching its name; values above are an example). The unit
service reads its configuration snapshot at startup, so restart the unit
service after changing it.

**Implications:** With no DB change, behavior is identical to the pre-change
default (`use_set_limit_frame=True`, derived ROI). Operators flip/tune guiding
limit-frame behavior in the configuration DB (GUI-exposable via the fields' UI
metadata) instead of patching `phd2.py` on the machine.

---

## [2026-06-23] Host the solver test fixture as a GitHub Release asset, not in-repo git-lfs

**Why:** The previous day's commit bundled the ~90 MB `full-frame.fits` integration
fixture in-repo via git-lfs. Even via LFS this bloats the unit: every clone pays the
LFS download for a file only the astrometry.net integration test (skipped on most
machines) ever needs, and it consumes the repo's LFS storage/bandwidth quota. The unit
must stay lean.

**What:** Removed the file from history (the LFS pointer was excised from the four
commits that carried it and `main` was force-pushed) and republished the frame as a
GitHub Release asset on `The-MAST-project/MAST_unit.2024-12-12`, tag `fixtures-v1`.
`src/solvers/tests/conftest.py` now resolves the fixture lazily: it uses `MAST_TEST_FITS`
if set, else a git-ignored local cache at `tests/fixtures/full-frame.fits`, else it
fetches the release asset on first use and verifies its sha256 (`fd8618de…e526`). Because
the repo is private the asset is not anonymously downloadable, so the fetch shells out to
the authenticated `gh` CLI (`gh release download fixtures-v1`); absent `gh`, the test
skips with a message pointing at `MAST_TEST_FITS`. The pure-math tests never trigger a
download; only a machine that already has solve-field + indexes (i.e. actually running the
integration test) fetches it.
The scoped `fixtures/.gitattributes` LFS rule and the `fixtures/.gitignore` re-include
were removed; the repo-wide `*.fits` ignore now keeps the cached frame untracked.

**Implications:** Fresh clones no longer carry the fixture. Collaborators who pulled
`main` on/after 2026-06-22 must re-sync the rewritten history (`git fetch` then reset their
`main`). The orphaned 90 MB LFS object remains in GitHub's LFS store until a repo admin
prunes it (history rewriting alone does not reclaim server-side LFS storage). Supersedes
the "bundled via git-lfs" mechanism noted in the 2026-06-22 entry below.

---

## [2026-06-22] Keep MASTrometry's numpy pre-downsample/ROI-crop surface; fix its bugs rather than switch to bare astrometry.net

**Why:** MASTrometry pre-downsamples (2x2) and optionally ROI-crops the image in numpy
before calling astrometry.net, so the returned WCS lives in the binned/cropped grid, not
the original full frame. Relating it back requires a coordinate transform, and that
transform had produced silent sub-arcsecond bugs. A bare `solve-field --downsample` on the
full frame would avoid the surface entirely (its WCS is already in full-frame pixels) and
would satisfy the science requirement -- full-frame solving in full-frame pixel
coordinates -- for free. We chose to KEEP the surface anyway, so ROI cropping stays
implementable in-house without reopening the solver decision. The surface is the price of
that flexibility; it is fenced and tested, not removed. Background study:
`C:\MAST\mastrometry-equivalence` (`compare_solves.py`, `FINDINGS.md`).

**What:**

`src/solvers/pixel_grid.py` (new)
- Single source of truth for the binned<->full-frame transform, with the validated
  pixel-center convention `g = (o + (f-1)/2) / f`. Pure module, no heavy imports, so its
  unit tests run with no astrometry.net / MAST runtime.

`src/solvers/mastrometry.py`
- ROI `refpix` now uses `pixel_grid.roi_center_to_crpix` (fractional) instead of integer
  `(center - start) // factor`. The old code biased `--crpix-x/--crpix-y` by ~0.4", a
  constant pointing offset on the spec/fiber path.
- Dropped `--no-tweak` so SIP is fit, matching the reference solver (AstrometryDotNet) and
  the equivalence study, which found `--no-tweak` over-constrains the WCS and causes up to
  ~7" disagreement. This is the one runtime/perf-affecting change; reversible (documented
  inline).

`src/solvers/CLAUDE.md`, `src/solvers/COORDINATE_SURFACE.md` (new): warning signs for the
fragile surface.

`src/solvers/tests/` (new): `test_pixel_grid.py` (pure math, runs anywhere -- the primary
drift canary) and `test_equivalence_integration.py` (skipped unless astrometry.net +
indexes + fixture present). Sample frame fetched on demand from a GitHub Release asset
(see the 2026-06-23 entry above; originally bundled via git-lfs).

**Implications:** All original<->binned and ROI-refpix coordinate math must go through
`pixel_grid.py` -- do not reintroduce `orig/factor` or `(center - start) // factor` inline;
those are the exact bugs. `--crpix-x/--crpix-y` are FITS 1-based. After any change to that
module, the mastrometry downsample/crop/refpix logic, or the solve-field flags, run
`src/solvers/tests/` (the pure-math tests catch convention drift with no astrometry.net; the
integration test needs `git lfs pull` plus a solver + indexes). Keep tweak on unless solve
latency becomes binding. If the ROI path is ever permanently abandoned, the surface and
`pixel_grid.py` can go with it.

---

## [2026-06-21] Unit fails startup loudly on invalid configuration

**Why:** With the bootstrap configuration moving to a per-machine TOML file (see the
MAST_common decision of the same date), an absent, malformed, or drifted config must
not let the unit limp along with bad values. It should refuse to start and say
exactly why.

**What:**

`src/app.py`
- The `__main__` entrypoint constructs `Config()` inside `try/except ConfigError`
  *before* anything else (and before `uvicorn.run()`). On failure it logs the detailed
  reason, calls `app_quit()` (which also tears down the PWI4 child it spawned earlier),
  and `sys.exit(1)`. The server never starts.
- `ConfigError` covers: missing `MAST_PROJECT`, missing/malformed `C:\WIS\unit.toml`
  (or `$MAST_CONFIG`), schema/validation errors, and the local config disagreeing with
  the DB `sites` document (`site`/`project`/`controller_host`/`location`).
- Requires the unit's `src/common` submodule to point at the MAST_common commit that
  introduces `config/local.py` (`ConfigError`, `load_local_config`).

---

## [2026-06-10] ps3cli runs as a persistent --server; locate by largest exe (supersedes 2026-05-14)

**Why:** The 2026-05-14 entry ("ps3cli is a one-shot tool, not a persistent process")
was based on the older on-demand `ps3cli.exe`, which exited immediately and could not
serve repeated requests. We have since obtained a specially built `ps3cli.exe`
(2024-09-10) that supports `--server` mode: it loads its catalogs once and stays
resident, making repeat plate-solves fast. That makes the persistent-process model
correct again -- the exact case the 2026-05-14 entry anticipated ("if a future change
makes ps3cli persistent again, restore the `ensure_process_is_running` call").

**What:**

`src/app.py`
- Launches `ps3cli.exe --server --port=8998` via `ensure_process_is_running(...)`;
  the one-shot `check_ps3cli()` probe was removed.
- `_locate_ps3cli_dir()` searches recursively under known roots (`$PS3CLI_DIR`,
  `~/Documents/PlaneWave/ps3cli`, the Program Files path) and returns the directory of
  the **largest** `ps3cli.exe`. The special build unpacks into a dated folder
  (`ps3cli-2024-09-10\`) and an older build may linger beside it; picking the largest
  selects the special `--server` build regardless of folder name.

**Implications:**
- Supersedes the 2026-05-14 "one-shot" decision; that entry stays for history but the
  design has reverted to persistent `--server`.
- Resolution logic is kept in sync with `verify-planewave.ps1` in MAST_provisioning,
  which selects the largest `ps3cli.exe` the same way. The install itself is provisioned
  by the `planewave` provider; see the matching 2026-06-10 entry in
  MAST_provisioning/DECISIONS.md.

---

## [2026-05-16] Unit service must not crash on missing hardware or config

**Why:** The unit service was crashing at startup (or failing to serve any response) whenever
a component could not be initialised -- most commonly because the MongoDB config was
unreachable or a hardware device hostname could not be resolved. This made provisioning
tests fragile: a single missing dependency would leave the service dead with no diagnostic
output, instead of running and reporting what was wrong.

The guiding principle is that the HTTP server must always start and the `/status` endpoint
must always respond -- even when every piece of hardware is absent and config is degraded.
Failures are surfaced as `CanonicalResponse.errors`, not as startup crashes or 500s.

**What:**

`src/app.py`
- Removed the module-level `Config().get_unit()` call that ran before FastAPI initialised;
  a failure there killed the import. `log_level` is now hardcoded to `WARNING` at module
  level (was the only thing the call produced).
- `lifespan()`: wrapped `Unit()` construction in try/except so a Unit init failure lets the
  app continue rather than propagating out of the context manager.
- `__main__` block: same try/except around `Unit()`; `unit = None` on failure so the
  `if unit:` guard prevents router registration on a broken object.

`src/unit.py`
- `__init__`: moved `self._init_errors: list[str] = []` to the top of the method (before
  any config or component work) so errors can be accumulated from the first line.
- Config loading: replaced bare `Config().get_unit()` (which could raise) with a
  try/except that appends to `_init_errors` on failure; added a second check for the case
  where config returns None without raising. If config is unavailable, numeric fields that
  would have come from it (`min_ra_correction_arcsec`, `min_dec_correction_arcsec`,
  `autofocus_max_tolerance`) are defaulted to `0.0` so the rest of `__init__` can proceed.
- `connected` setter: added `if self.<component>:` guards on all five component
  assignments (mount, imager, covers, stage, focuser) -- any of these may be None if
  `_try_init` caught a failure.
- `do_shutdown`, `abort`: added `if self.guider:` guards before calling
  `self.guider.abort()`.
- `ontimer` StartingUp / ShuttingDown completion checks: each component activity test is
  now wrapped in `(self.<component> and self.<component>.is_active(...))` so a None
  component is treated as not-active rather than raising AttributeError.
- `operational` / `why_not_operational`: removed `assert self.unit_conf is not None`;
  both properties short-circuit to the `_init_errors` list when init errors exist, and
  handle `self.unit_conf is None` gracefully when building the component set.

**Implications:** Any `Unit.__init__` failure path must append a human-readable message to
`self._init_errors` rather than raising. The existing pipeline (`_init_errors` ->
`self.errors` -> `status()` -> `CanonicalResponse.errors`) ensures those messages reach
callers. Code that adds new component initialisations must follow the same `_try_init`
pattern and must not assume the result is non-None.

---

## [2026-05-16] Submodule bumps for hostname canonicalization

**Why:** Windows returns `socket.gethostname()` in uppercase (`MAST-WIS-01`), but MongoDB
`unit_ids` and the configuration lookup keys are stored in lowercase. Also, the canonical
unit-hostname format was being extended from the old `mast-<site>-<role>` scheme to
`mast-<site>-NN` for numbered units, which required regex updates in `common`. Both
changes live in `MAST_common`; the unit repo just needs its submodule pointer advanced.

**What:**

`src/common` submodule
- Bumped to `c05fc82` (mast-<site>-NN format + lowercase hostname in `Config.__init__` and
  `get_unit()`; new `canonic_unit_name()` branch).
- Bumped to `3e648b8` (lowercase normalisation in `site_name_from_unit_name` and
  `_verify_unit_site_membership`).

**Implications:** Unit code can assume `Config` works correctly regardless of host OS
casing. No changes required in the unit itself beyond carrying the new submodule SHA.

---

## [2026-05-14] FastAPI Query parameter: `regex=` -> `pattern=`; ImagerStatus import path

**Why:** FastAPI removed the deprecated `regex=` keyword on `Query()` (and `Path()`,
`Body()`) in favour of `pattern=`. Endpoints using `regex=` were failing schema validation
on the newer FastAPI in the provisioning VM environment. Separately, `ImagerStatus` had
been moved from `common.interfaces.imager` to `common.models.statuses` in MAST_common
(part of the earlier statuses refactor), but `src/imagers/__init__.py` was still importing
the old path and crashing at import time.

**What:**

- `src/acquirer.py`, `src/autofocusing.py`, `src/unit.py`: replaced `Query(regex=...)`
  with `Query(pattern=...)` on all `ra_j2000_hours` / `dec_j2000_degs` parameters.
- `src/imagers/__init__.py`: split the `common.interfaces.imager` import to keep
  `ImagerExposureSeries`, `ImagerInterface`, `ImagerSettings`, `ImagerTypes` there but
  pull `ImagerStatus` from `common.models.statuses`.

**Implications:** Any new endpoint adding a regex-constrained query parameter must use
`pattern=`. Any new code touching imager statuses must import `ImagerStatus` from
`common.models.statuses`, not `common.interfaces.imager`.

---

## [2026-05-14] ps3cli is a one-shot tool, not a persistent process

**Why:** `src/app.py` was using `ensure_process_is_running(...)` to keep `ps3cli.exe`
alive in `--server` mode, but ps3cli does not actually run as a persistent server in our
deployment -- each solve is a fresh short-lived invocation. The persistent-process wrapper
would spin forever waiting for a process that exited milliseconds after starting, blocking
the rest of unit startup behind the wait loop in `ensure_process_is_running`.

**What:**

`src/app.py`
- Removed the `ensure_process_is_running("ps3cli.exe", ...)` call.
- Added `check_ps3cli()`: verifies the exe exists at the expected path, runs it with no
  arguments under `CREATE_NO_WINDOW`, and treats exit codes 0 or 1 (1 = "no args supplied",
  which proves the binary loaded) as success. Failures are logged but do not abort startup.
- Also corrected the ps3cli path (was pointing at the wrong directory).

**Implications:** ps3cli health is a startup-time probe, not a supervised process. If
ps3cli becomes unreachable mid-run, solving calls will fail at solve time -- we do not
detect or restart it. If a future change makes ps3cli persistent again, restore the
`ensure_process_is_running` call rather than extending `check_ps3cli`.

---

## [2026-05-14] Submodule pinned to fork on `eli/vm-provisioning`; ximc path anchored to file

**Why:** Provisioning work in `MAST_common` lives on `eli/vm-provisioning` in a personal
fork (`elibrody-weizmann/MAST_common`) so it can be iterated without touching the upstream
`The-MAST-project` repo. The unit submodule must point at the fork on that branch, not at
upstream `main`. Separately, `src/stage.py` was resolving the Standa ximc DLL path from
`Path().cwd()`, which only worked when the unit was launched from `src/`. Running the
service from any other directory (a Windows service wrapper, a different shell) silently
broke stage initialisation.

**What:**

- `.gitmodules`: `url` switched to `https://github.com/elibrody-weizmann/MAST_common.git`;
  `branch = eli/vm-provisioning` added so `git submodule update --remote` tracks it.
- `src/stage.py`: `ximc_top_dir` derived from `Path(__file__).parent / "Standa" / ...`
  instead of `Path().cwd() / ...`.

**Implications:** Anyone cloning the unit repo on this branch must use
`git submodule update --init` (not a bare clone) to pick up the fork. The ximc DLL search
path is now CWD-independent; do not reintroduce `Path().cwd()` for resource lookup
anywhere else in the codebase for the same reason.

---

## [2026-05-14] requirements.txt: add `rich` + `astroplan`, normalise to UTF-8

**Why:** The file was UTF-16 LE with BOM (PowerShell `Out-File` default), which `pip
install -r` on some platforms parses incorrectly or rejects outright. Two missing
dependencies (`rich` for console output, `astroplan` for observability calculations) were
being installed manually on each VM, which is exactly the kind of drift provisioning is
meant to eliminate.

**What:** `requirements.txt` rewritten in plain UTF-8 (no BOM) with `rich` and `astroplan`
added.

**Implications:** When editing `requirements.txt` from PowerShell, pass `-Encoding utf8`
to `Out-File` / `Set-Content` -- the default will silently revert to UTF-16 and break
`pip` again.
