"""Flow Power week-ahead price forecast from the kWatch "Market forecast" report.

The kWatch portal embeds a public Power BI report. Its "Forecast Price" chart
reads ``ModelPreds.PREDICTED_MIDRANGE_RRP`` by ``INTERVAL_DATETIME``. The public
report endpoints need only the report's resource key, so no portal sign-in is
required. If Flow Power replaces the report, paste the new embed link into
``FLOWPOWER_REPORT_URL`` (or the ``BURRIER_FLOWPOWER_REPORT_URL`` environment
variable) without changing the code.
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

ZONE = "Australia/Sydney"
FLOWPOWER_REPORT_URL = (
    "https://app.powerbi.com/view?r=eyJrIjoiMzY4MDEyZjgtMjUwMS00YTk0LTliMmQtODYwYTM1ODNiZTY3"
    "IiwidCI6ImI5Yjc0NWExLTgxMDAtNDYwNy05YzYyLTZkMTkwMDJjMTk2MyJ9"
)
FLOWPOWER_API_HOST = "https://wabi-australia-southeast-b-primary-api.analysis.windows.net"
FLOWPOWER_SOURCE = "Flow Power week-ahead"


class FlowPowerForecastError(RuntimeError):
    """Raised when the Flow Power week-ahead forecast cannot be read safely."""


@dataclass(frozen=True)
class FlowPowerForecast:
    frame: pd.DataFrame  # DateTime (Sydney, interval start), Price
    issued_at: pd.Timestamp | None
    region: str

    @property
    def source_name(self) -> str:
        issued = f" issued {self.issued_at:%a %d %b %H:%M}" if self.issued_at is not None else ""
        return f"Flow Power week-ahead forecast ({self.region}){issued}"


def resource_key(report_url: str) -> str:
    token = parse_qs(urlparse(report_url).query).get("r", [""])[0]
    try:
        key = json.loads(base64.b64decode(token + "=" * (-len(token) % 4)))["k"]
    except Exception as exc:
        raise FlowPowerForecastError("The Flow Power report link does not contain a valid key.") from exc
    return str(key)


def _decode_rows(dataset: dict, columns: list[str]) -> list[list]:
    """Expand Power BI's compressed data-shape rows (R = repeat, Ø = null masks)."""
    rows = dataset["PH"][0]["DM0"]
    if not rows:
        return []
    value_dicts = dataset.get("ValueDicts", {})
    schema = rows[0]["S"]
    previous: list = [None] * len(columns)
    output = []
    for row in rows:
        values = iter(row.get("C", []))
        repeat, null = row.get("R", 0), row.get("Ø", 0)
        current = []
        for i in range(len(columns)):
            if repeat >> i & 1:
                value = previous[i]
            elif null >> i & 1:
                value = None
            else:
                value = next(values)
                dictionary = schema[i].get("DN")
                if dictionary and isinstance(value, int):
                    value = value_dicts[dictionary][value]
            current.append(value)
        previous = current
        output.append(current)
    return output


class FlowPowerForecastService:
    def __init__(self, *, report_url: str | None = None, api_host: str | None = None,
                 session=None, timeout_seconds: float = 45.0, archive_dir: Path | None = None) -> None:
        self.report_url = report_url or os.getenv("BURRIER_FLOWPOWER_REPORT_URL") or FLOWPOWER_REPORT_URL
        self.api_host = (api_host or os.getenv("BURRIER_FLOWPOWER_API_HOST") or FLOWPOWER_API_HOST).rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.archive_dir = Path(archive_dir) if archive_dir else None
        if session is None:
            import requests
            session = requests.Session()
        self.session = session

    def _post_or_get(self, method: str, path: str, key: str, payload=None) -> dict:
        url = f"{self.api_host}/public/reports/{path}"
        headers = {"X-PowerBI-ResourceKey": key, "Content-Type": "application/json"}
        try:
            response = (self.session.get(url, headers=headers, timeout=self.timeout_seconds) if method == "GET"
                        else self.session.post(url, headers=headers, json=payload, timeout=self.timeout_seconds))
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            raise FlowPowerForecastError(f"Flow Power forecast request failed ({path.split('?')[0]}).") from exc

    def fetch(self, *, region: str = "NSW") -> FlowPowerForecast:
        key = resource_key(self.report_url)
        models = self._post_or_get("GET", f"{key}/modelsAndExploration?preferReadOnlySession=true", key)
        try:
            model_id = models["models"][0]["id"]
        except (KeyError, IndexError) as exc:
            raise FlowPowerForecastError("The Flow Power report has no data model.") from exc
        columns = ["INTERVAL_DATETIME", "PREDICTED_MIDRANGE_RRP", "Insert Date"]
        column = lambda name: {"Column": {"Expression": {"SourceRef": {"Source": "m"}}, "Property": name}}
        query = {
            "Version": 2, "From": [{"Name": "m", "Entity": "ModelPreds", "Type": 0}],
            "Select": [dict(column(name), Name=name) for name in columns],
            "Where": [{"Condition": {"In": {"Expressions": [column("Region")],
                                            "Values": [[{"Literal": {"Value": f"'{region}'"}}]]}}}],
            "OrderBy": [{"Direction": 1, "Expression": column("INTERVAL_DATETIME")}],
        }
        body = {"version": "1.0.0", "modelId": model_id, "queries": [{"Query": {"Commands": [{
            "SemanticQueryDataShapeCommand": {
                "Query": query,
                "Binding": {"Primary": {"Groupings": [{"Projections": [0, 1, 2]}]},
                            "DataReduction": {"DataVolume": 4, "Primary": {"Window": {"Count": 30000}}},
                            "Version": 1}}}]}}]}
        result = self._post_or_get("POST", "querydata?synchronous=true", key, body)
        try:
            dataset = result["results"][0]["result"]["data"]["dsr"]["DS"][0]
            rows = _decode_rows(dataset, columns)
        except Exception as exc:
            raise FlowPowerForecastError("The Flow Power forecast response could not be read.") from exc
        if not rows:
            raise FlowPowerForecastError(f"The Flow Power forecast has no {region} prices.")
        raw = pd.DataFrame(rows, columns=columns).dropna(subset=["INTERVAL_DATETIME", "PREDICTED_MIDRANGE_RRP"])
        # Report times are Sydney wall-clock interval starts, returned as epoch milliseconds.
        times = pd.to_datetime(raw["INTERVAL_DATETIME"], unit="ms").dt.tz_localize(
            ZONE, ambiguous="NaT", nonexistent="NaT")
        frame = pd.DataFrame({"DateTime": times, "Price": pd.to_numeric(raw["PREDICTED_MIDRANGE_RRP"])})
        frame = frame.dropna().drop_duplicates("DateTime").sort_values("DateTime").reset_index(drop=True)
        if frame.empty or not np.isfinite(frame["Price"].to_numpy(float)).all():
            raise FlowPowerForecastError("The Flow Power forecast contains invalid prices.")
        steps = frame["DateTime"].diff().dropna()
        if not steps.eq(pd.Timedelta(minutes=30)).all():
            raise FlowPowerForecastError("The Flow Power forecast is not a continuous 30-minute series.")
        issued = pd.to_datetime(raw["Insert Date"], unit="ms", errors="coerce").max()
        issued = issued.tz_localize(ZONE) if pd.notna(issued) else None
        forecast = FlowPowerForecast(frame=frame, issued_at=issued, region=region)
        self._archive(forecast)
        return forecast

    def _archive(self, forecast: FlowPowerForecast) -> None:
        """Keep one CSV per issue so forecasts can be reviewed later."""
        if self.archive_dir is None or forecast.issued_at is None:
            return
        try:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            path = self.archive_dir / f"flowpower_{forecast.region}_{forecast.issued_at:%Y%m%d_%H%M}.csv"
            if not path.exists():
                forecast.frame.to_csv(path, index=False)
        except OSError:
            pass
