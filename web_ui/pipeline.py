"""Retrieve Nike Run Club activity JSON and prepare TCX files for Strava."""

import bisect
import json
import math
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Sequence


NIKE_API = "https://api.nike.com"
MAX_ACTIVITY_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_ACTIVITIES = 5000
TCX_NAMESPACE = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
ACTIVITY_NAMESPACE = "http://www.garmin.com/xmlschemas/ActivityExtension/v2"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
Progress = Callable[[str], None]

ET.register_namespace("", TCX_NAMESPACE)
ET.register_namespace("ae", ACTIVITY_NAMESPACE)


class PipelineError(ValueError):
    """A failure with a safe, user-facing message."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _nike_json(path: str, token: str) -> dict:
    request = urllib.request.Request(
        NIKE_API + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=30) as response:
            payload = response.read(MAX_ACTIVITY_BYTES + 1)
    except urllib.error.HTTPError as error:
        if error.code in {401, 403}:
            raise PipelineError("Nike rejected the access token. Enter a valid token and try again.") from None
        if error.code == 429:
            raise PipelineError("Nike is limiting requests. Wait a few minutes before trying again.") from None
        raise PipelineError(f"Nike returned HTTP {error.code}. Try again later.") from None
    except (OSError, urllib.error.URLError):
        raise PipelineError("Could not reach Nike. Check your connection and try again.") from None
    if len(payload) > MAX_ACTIVITY_BYTES:
        raise PipelineError("Nike returned a response larger than this app can open.")
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        raise PipelineError("Nike returned a response this app could not read.") from None
    if not isinstance(data, dict):
        raise PipelineError("Nike returned an unexpected activity response.")
    return data


def fetch_nike(token: str, output_dir: Path, progress: Progress) -> dict:
    """Save a complete snapshot of the account's run and jogging activities."""
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token or len(token) > 16384 or not all(33 <= ord(char) <= 126 for char in token):
        raise PipelineError("Enter a valid Nike access token.")

    progress("Reading your run history from Nike…")
    query = urllib.parse.urlencode({"limit": 30, "types": "run,jogging", "include_deleted": "false"})
    cursor = "*"
    seen_cursors = {cursor}
    activity_ids = []
    seen_ids = set()
    while True:
        path = f"/plus/v3/activities/before_id/v3/{urllib.parse.quote(cursor, safe='*')}?{query}"
        page = _nike_json(path, token)
        entries = page.get("activities")
        if not isinstance(entries, list):
            raise PipelineError("Nike returned an unexpected activity list.")
        for item in entries:
            activity_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(activity_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", activity_id):
                raise PipelineError("Nike returned an invalid activity identifier.")
            if activity_id not in seen_ids:
                activity_ids.append(activity_id)
                seen_ids.add(activity_id)
        paging = page.get("paging") or {}
        if not isinstance(paging, dict):
            raise PipelineError("Nike returned unexpected paging information.")
        cursor = paging.get("before_id")
        if not cursor:
            break
        if not isinstance(cursor, str) or len(cursor) > 256 or cursor in seen_cursors or len(seen_cursors) >= 1000:
            raise PipelineError("Nike returned invalid or repeated paging information.")
        seen_cursors.add(cursor)
        progress(f"Found {len(activity_ids)} runs so far…")

    output_dir.mkdir(parents=True, exist_ok=True)
    filenames = []
    total = len(activity_ids)
    for index, activity_id in enumerate(activity_ids, start=1):
        activity = _nike_json(f"/sport/v3/me/activity/{activity_id}?metrics=ALL", token)
        if activity.get("id") != activity_id:
            raise PipelineError("Nike returned details for an unexpected activity.")
        filename = f"activity-{activity_id}.json"
        _atomic_write(output_dir / filename, json.dumps(activity, ensure_ascii=False).encode("utf-8"))
        filenames.append(filename)
        if index == 1 or index % 10 == 0 or index == total:
            progress(f"Downloaded {index} of {total} runs…")
    return {"fetched": total, "filenames": filenames}


def _atomic_write(path: Path, contents: bytes) -> None:
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(contents)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _documents(path: Path) -> Iterator[tuple]:
    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = [
                member for member in archive.infolist()
                if not member.is_dir() and Path(member.filename).suffix.lower() in {".json", ".tcx"}
                and "__MACOSX" not in Path(member.filename).parts
                and not Path(member.filename).name.startswith("._")
            ]
            if not members:
                raise PipelineError("The ZIP contains no JSON activities or TCX files.")
            if len(members) > MAX_ARCHIVE_ACTIVITIES or sum(member.file_size for member in members) > MAX_ARCHIVE_BYTES:
                raise PipelineError("The ZIP contains too much activity data. Split it into smaller files.")
            for member in members:
                name = Path(member.filename.replace("\\", "/")).name
                if member.file_size > MAX_ACTIVITY_BYTES:
                    yield name, None
                    continue
                try:
                    with archive.open(member) as source:
                        data = source.read(MAX_ACTIVITY_BYTES + 1)
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
                    yield name, None
                    continue
                yield name, data if len(data) <= MAX_ACTIVITY_BYTES else None
    elif suffix in {".json", ".tcx"}:
        with path.open("rb") as source:
            data = source.read(MAX_ACTIVITY_BYTES + 1)
        yield path.name, data if len(data) <= MAX_ACTIVITY_BYTES else None
    else:
        raise PipelineError("Choose Nike activity JSON files, TCX files, or a ZIP containing them.")


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _metric_type(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _summary(activity: dict, key: str):
    summaries = activity.get("summaries")
    if not isinstance(summaries, list):
        return None
    for entry in summaries:
        if isinstance(entry, dict) and _metric_type(entry.get("metric")) == key:
            value = _number(entry.get("value"))
            if value is not None and value >= 0:
                return value
    return None


def _series(activity: dict) -> dict:
    series = {}
    metrics = activity.get("metrics")
    if not isinstance(metrics, list):
        return series
    for metric in metrics:
        if not isinstance(metric, dict) or not isinstance(metric.get("values"), list):
            continue
        kind = _metric_type(metric.get("type"))
        points = series.setdefault(kind, {})
        for entry in metric["values"]:
            if not isinstance(entry, dict):
                continue
            timestamp = _number(entry.get("start_epoch_ms"))
            value = _number(entry.get("value"))
            if timestamp is not None and 0 <= timestamp < 253402300800000 and value is not None:
                points[int(timestamp)] = value
    return series


def _nearest_time(times: list, timestamp: int, tolerance: int = 2500):
    position = bisect.bisect_left(times, timestamp)
    candidates = times[max(position - 1, 0):position + 1]
    if not candidates:
        return None
    nearest = min(candidates, key=lambda time: abs(time - timestamp))
    return nearest if abs(nearest - timestamp) <= tolerance else None


def _closest(series: dict, times: list, timestamp: int):
    nearest = _nearest_time(times, timestamp)
    return series.get(nearest)


def _timestamp(epoch_ms):
    return EPOCH + timedelta(milliseconds=epoch_ms)


def _iso(timestamp: datetime) -> str:
    return timestamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _node(parent, name: str, value=None, namespace: str = TCX_NAMESPACE, **attributes):
    node = ET.SubElement(parent, f"{{{namespace}}}{name}", attributes)
    if value is not None:
        node.text = str(value)
    return node


def _decimal(value: float) -> str:
    return format(value, ".8f").rstrip("0").rstrip(".") or "0"


def _safe_stem(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:140] or "activity"


def _create_tcx(activity: dict, source_stem: str) -> tuple:
    start_ms = _number(activity.get("start_epoch_ms"))
    if start_ms is None or not 0 <= start_ms < 253402300800000:
        raise PipelineError("An activity is missing a valid start time.")
    start = _timestamp(start_ms)
    duration = _number(activity.get("active_duration_ms"))
    metrics = _series(activity)
    latitudes, longitudes = metrics.get("latitude", {}), metrics.get("longitude", {})
    longitude_times = sorted(longitudes)
    coordinates = {}
    for timestamp, latitude in latitudes.items():
        longitude = _closest(longitudes, longitude_times, timestamp)
        if longitude is not None and abs(latitude) <= 90 and abs(longitude) <= 180:
            coordinates[timestamp] = (latitude, longitude)
    if not coordinates:
        raise PipelineError("An activity has no recorded GPS route.")

    coordinate_times = sorted(coordinates)
    distance = {}
    for timestamp, increment in metrics.get("distance", {}).items():
        match = _nearest_time(coordinate_times, timestamp)
        aligned_time = timestamp if match is None else match
        distance[aligned_time] = distance.get(aligned_time, 0) + max(increment, 0) * 1000
    distance_times = sorted(distance)
    running_distances = {}
    running_total = 0.0
    for timestamp in distance_times:
        running_total += distance[timestamp]
        if not math.isfinite(running_total):
            raise PipelineError("An activity contains an invalid distance.")
        running_distances[timestamp] = running_total
    total_km = _summary(activity, "distance")
    total_meters = running_total if total_km is None else total_km * 1000
    if not math.isfinite(total_meters):
        raise PipelineError("An activity contains an invalid distance.")
    calories = _summary(activity, "calories") or 0

    track_times = sorted(coordinates.keys() | distance.keys())
    if duration is None:
        duration = max(0, track_times[-1] - start_ms)

    root = ET.Element(f"{{{TCX_NAMESPACE}}}TrainingCenterDatabase")
    activities = _node(root, "Activities")
    run = _node(activities, "Activity", Sport="Running")
    _node(run, "Id", _iso(start))
    lap = _node(run, "Lap", StartTime=_iso(start))
    _node(lap, "TotalTimeSeconds", _decimal(max(duration, 0) / 1000))
    _node(lap, "DistanceMeters", _decimal(total_meters))
    _node(lap, "Calories", min(round(calories), 65535))
    _node(lap, "Intensity", "Active")
    _node(lap, "TriggerMethod", "Manual")
    if track_times:
        track = _node(lap, "Track")
        altitude = metrics.get("altitude") or metrics.get("elevation", {})
        heart_rate = metrics.get("heartrate") or metrics.get("hr", {})
        cadence = metrics.get("cadence", {})
        auxiliary = [(series, sorted(series)) for series in (altitude, heart_rate, cadence)]
        for timestamp in track_times:
            point = _node(track, "Trackpoint")
            _node(point, "Time", _iso(_timestamp(timestamp)))
            if timestamp in coordinates:
                position = _node(point, "Position")
                latitude, longitude = coordinates[timestamp]
                _node(position, "LatitudeDegrees", _decimal(latitude))
                _node(position, "LongitudeDegrees", _decimal(longitude))
            altitude_value, heart_rate_value, cadence_value = (
                _closest(series, times, timestamp) for series, times in auxiliary
            )
            if altitude_value is not None:
                _node(point, "AltitudeMeters", _decimal(altitude_value))
            distance_index = bisect.bisect_right(distance_times, timestamp) - 1
            if distance_index >= 0:
                meters = running_distances[distance_times[distance_index]]
                _node(point, "DistanceMeters", _decimal(meters))
            if heart_rate_value is not None and 1 <= round(heart_rate_value) <= 255:
                bpm = _node(point, "HeartRateBpm")
                _node(bpm, "Value", round(heart_rate_value))
            if cadence_value is not None and 1 <= round(cadence_value) <= 254:
                extensions = _node(point, "Extensions")
                tpx = _node(extensions, "TPX", namespace=ACTIVITY_NAMESPACE)
                _node(tpx, "RunCadence", round(cadence_value), namespace=ACTIVITY_NAMESPACE)

    activity_id = _safe_stem(str(activity.get("id") or source_stem))
    filename = f"NikePlus_{start:%Y-%m-%d_%H-%M-%S}_{activity_id}.tcx"
    return filename, ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _preexisting_tcx(name: str, data: bytes) -> tuple:
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", data.replace(b"\x00", b""), flags=re.IGNORECASE):
        raise PipelineError("A TCX file contains an unsupported document declaration.")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError):
        raise PipelineError("A TCX file could not be read.") from None
    valid = root.tag in {f"{{{TCX_NAMESPACE}}}TrainingCenterDatabase", "TrainingCenterDatabase"}
    if not valid or root.find("{*}Activities/{*}Activity") is None:
        raise PipelineError("A TCX file contains no activities.")
    return f"{_safe_stem(Path(name).stem)}.tcx", data


def _save_tcx(output_dir: Path, name: str, data: bytes):
    destination = output_dir / name
    index = 2
    while destination.exists():
        if destination.read_bytes() == data:
            return None
        destination = output_dir / f"{Path(name).stem}-{index}.tcx"
        index += 1
    _atomic_write(destination, data)
    return destination.name


def convert_inputs(paths: Sequence[Path], output_dir: Path, progress: Progress) -> dict:
    """Write Strava-ready TCX for each Nike JSON activity or existing TCX file."""
    if not paths:
        raise PipelineError("Choose at least one activity file.")
    output_dir.mkdir(parents=True, exist_ok=True)
    filenames = []
    reasons = Counter()
    processed = 0
    progress("Reading activity files…")
    for path in paths:
        try:
            for name, data in _documents(path):
                processed += 1
                if processed % 25 == 0:
                    progress(f"Processed {processed} files…")
                if data is None:
                    reasons["An activity file could not be opened or was larger than 32 MB."] += 1
                    continue
                try:
                    if Path(name).suffix.lower() == ".tcx":
                        tcx_name, tcx_data = _preexisting_tcx(name, data)
                    else:
                        activity = json.loads(data)
                        if not isinstance(activity, dict):
                            raise PipelineError("A JSON file does not contain a Nike activity object.")
                        tcx_name, tcx_data = _create_tcx(activity, Path(name).stem)
                    filename = _save_tcx(output_dir, tcx_name, tcx_data)
                    if filename is None:
                        reasons["An identical TCX file was already prepared."] += 1
                    else:
                        filenames.append(filename)
                except PipelineError as error:
                    reasons[str(error)] += 1
                except (ValueError, UnicodeError, OverflowError, RecursionError):
                    reasons["A JSON activity file could not be read."] += 1
        except PipelineError as error:
            reasons[str(error)] += 1
        except (zipfile.BadZipFile, OSError):
            reasons["An input file could not be opened."] += 1

    return {
        "converted": len(filenames),
        "skipped": sum(reasons.values()),
        "filenames": filenames,
        "warnings": [message if count == 1 else f"{count} files: {message}" for message, count in reasons.items()],
    }
