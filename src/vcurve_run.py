"""Which run a V-curve came from, printed on the plot itself.

``vcurve.png`` is passed around without its folder, so the image has to name its unit, its
time and how it was taken. Both plotters print the same caption: ``plotting.plot_autofocus_analysis``
(ps3cli) and ``calibration.phases.artifacts.plot_vcurve`` (HFD).
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from common.mast_logging import get_logger

if TYPE_CHECKING:
    from unit import Unit  # type: ignore[import-untyped]

logger = get_logger(__name__)

SHORT_COMMIT_LENGTH = 8
#: A run folder from its observing night down, as `common.paths.PathMaker` lays it out.
FROM_THE_NIGHT = re.compile(r"(?:^|/)(\d{4}-\d{2}-\d{2}/.+)$")


def checked_out_commit(repo: Path) -> str | None:
    """The short commit ``repo`` has checked out, or None when it is not a git checkout.

    Read from git's own files: the service starts no process for it. Uncommitted changes do not show.
    """
    git_dir = repo / ".git"
    try:
        if git_dir.is_file():  # a worktree's points at its folder inside the clone
            git_dir = (repo / git_dir.read_text().removeprefix("gitdir:").strip()).resolve()
        head = (git_dir / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head[:SHORT_COMMIT_LENGTH]
        ref = head.removeprefix("ref:").strip()
        commondir = git_dir / "commondir"
        refs_dir = git_dir / commondir.read_text().strip() if commondir.exists() else git_dir
        loose = refs_dir / ref
        if loose.exists():
            return loose.read_text().strip()[:SHORT_COMMIT_LENGTH]
        for line in (refs_dir / "packed-refs").read_text().splitlines():
            commit, _, name = line.partition(" ")
            if name == ref:
                return commit[:SHORT_COMMIT_LENGTH]
    except OSError:
        return None
    return None


#: Read at import, so it is the code this process runs and not a later checkout.
RUNNING_COMMIT = checked_out_commit(Path(__file__).resolve().parents[1])


@dataclass(frozen=True)
class VCurveRun:
    """One sweep: the unit, when it started, and how its frames were taken."""

    unit: str
    started: datetime.datetime
    exposure: float
    binning: int
    try_number: int  # from 1
    max_tries: int
    altitude_degs: float | None = None
    azimuth_degs: float | None = None
    commit: str | None = None

    @classmethod
    def starting(cls, unit: Unit, *, exposure: float, binning: int, try_number: int, max_tries: int) -> VCurveRun:
        """The sweep about to start on ``unit``, pointing where the mount is now."""
        altitude = azimuth = None
        if unit.pw is not None:
            try:
                mount = unit.pw.status().mount
                altitude, azimuth = mount.altitude_degs, mount.azimuth_degs
            except Exception as ex:  # noqa: BLE001 -- a label on a plot is never worth failing a focus run over
                logger.warning(f"no pointing for the V-curve's caption: {ex}")
        return cls(
            unit=unit.hostname,
            started=datetime.datetime.now(datetime.UTC),
            exposure=exposure,
            binning=binning,
            try_number=try_number,
            max_tries=max_tries,
            altitude_degs=altitude,
            azimuth_degs=azimuth,
            commit=RUNNING_COMMIT,
        )

    def caption(self, fit_r2: float | None, folder: str | None) -> str:
        """Two lines for the plot's title; what is not known is left out.

        ``folder`` is where the frames are. It is printed from the observing night down, which is
        not always the sweep's UT date.
        """
        heading = [self.unit, f"{self.started:%Y-%m-%d %H:%M:%S} UT"]
        if folder is not None and (filed := FROM_THE_NIGHT.search(folder.replace("\\", "/"))):
            heading.append(filed[1])
        heading.append(f"try {self.try_number} of {self.max_tries}")
        details = [f"{self.exposure:g} s", f"binning {self.binning}"]
        if self.altitude_degs is not None and self.azimuth_degs is not None:
            details.append(f"alt {self.altitude_degs:.1f}\N{DEGREE SIGN} az {self.azimuth_degs:.1f}\N{DEGREE SIGN}")
        if fit_r2 is not None:
            details.append(f"fit R\N{SUPERSCRIPT TWO} {fit_r2:.3f}")
        if self.commit is not None:
            details.append(f"code {self.commit}")
        return ", ".join(heading) + "\n" + ", ".join(details)
