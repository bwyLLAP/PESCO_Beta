"""Save the current Flow Power week-ahead forecast issue (run daily by GitHub Actions).

Flow Power publishes only the latest forecast, so each issue must be kept when
it is current. No Flow Power login or API key is needed.

Usage: python scripts/archive_flowpower.py <archive_dir> [REGION ...]
Writes <archive_dir>/<REGION>/flowpower_<REGION>_<YYYYMMDD_HHMM>.csv once per issue
and keeps <archive_dir>/<REGION>/index.csv, which the app reads.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from burrier_llm_planner.services.flowpower_week_ahead import (  # noqa: E402
    FlowPowerForecastService, write_archive_index,
)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    root = Path(sys.argv[1])
    regions = sys.argv[2:] or ["NSW"]
    for region in regions:
        folder = root / region
        before = set(folder.glob("*.csv")) if folder.exists() else set()
        forecast = FlowPowerForecastService(archive_dir=folder).fetch(region=region)
        write_archive_index(folder)
        new = set(folder.glob("flowpower_*.csv")) - before
        status = f"saved {next(iter(new)).name}" if new else "already archived"
        print(f"{forecast.source_name}: {len(forecast.frame)} half-hours, "
              f"{forecast.frame['DateTime'].min():%d %b %H:%M} to {forecast.frame['DateTime'].max():%d %b %H:%M} · {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
