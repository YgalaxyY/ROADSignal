"""Compare two bounded DataLens observations without retaining response rows."""

import argparse
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


ENDPOINT = "https://api.datalens.tech/rpc/getDatasetData"
MAX_BYTES = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def fetch(request_body, org_id, token):
    request = Request(
        ENDPOINT,
        data=json.dumps(request_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "x-dl-org-id": org_id,
            "x-dl-api-version": "3",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            body = response.read(MAX_BYTES + 1)
    except HTTPError as error:
        raise ValueError(f"DataLens returned HTTP {error.code}; probe stopped") from None
    except (OSError, URLError):
        raise ValueError("DataLens connection failed; probe stopped") from None
    if len(body) > MAX_BYTES:
        raise ValueError("DataLens response exceeded the probe size limit")
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "response": json.loads(body),
    }


def read_json(path):
    with path.open(encoding="utf-8-sig") as file:
        return json.load(file)


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None


def parse_point(latitude, longitude):
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        return None
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def extract_point(row, positions, args):
    if not args.point_field:
        return parse_point(row[positions[args.lat_field]], row[positions[args.lon_field]])
    pair = row[positions[args.point_field]]
    if isinstance(pair, str):
        try:
            pair = json.loads(pair)
        except ValueError:
            return None
    return parse_point(*pair) if isinstance(pair, list) and len(pair) == 2 else None


def selected_fields(args):
    coordinates = [args.point_field] if args.point_field else [args.lat_field, args.lon_field]
    fields = [args.id_field, args.time_field, *coordinates]
    if args.published_field:
        fields.append(args.published_field)
    return fields


def summarize(observation, args):
    response = observation["response"]
    observed_at = parse_time(observation["observed_at"])
    if observed_at is None:
        raise ValueError("observed_at must be an ISO 8601 timestamp with timezone")
    schema, rows = response["schema"], response["rows"]
    positions = {field["guid"]: index for index, field in enumerate(schema)}
    if any(field not in positions for field in selected_fields(args)):
        raise ValueError("response schema is missing a selected GUID")
    west, south, east, north = args.bbox
    records = {}
    timestamps = []
    outside = missing_point = missing_id = duplicate_rows = invalid_timestamp = 0
    inside = 0

    for row in rows:
        if not isinstance(row, list) or len(row) != len(schema):
            raise ValueError("DataLens row does not match schema")
        point = extract_point(row, positions, args)
        if point is None:
            missing_point += 1
            continue
        lat, lon = point
        if not (south <= lat <= north and west <= lon <= east):
            outside += 1
            continue
        inside += 1
        event_time = parse_time(row[positions[args.time_field]])
        if event_time is None:
            invalid_timestamp += 1
        else:
            timestamps.append(event_time)
        event_id = row[positions[args.id_field]]
        if isinstance(event_id, bool) or not isinstance(event_id, (str, int)) or not str(event_id).strip():
            missing_id += 1
            continue
        if event_id in records:
            duplicate_rows += 1
            continue
        published = parse_time(row[positions[args.published_field]]) if args.published_field else None
        records[event_id] = published

    result = {
        "observed_at": observed_at.isoformat(),
        "returned_rows": len(rows),
        "inside_bbox": inside,
        "outside_bbox": outside,
        "missing_or_invalid_point": missing_point,
        "inside_missing_id": missing_id,
        "inside_repeated_id_rows": duplicate_rows,
        "inside_unusable_time": invalid_timestamp,
        "inside_distinct_ids": len(records),
        "inside_latest_selected_time": max(timestamps).isoformat() if timestamps else None,
    }
    return result, records, observed_at


def compare(first, second, args, limit):
    first_summary, first_ids, first_seen = summarize(first, args)
    second_summary, second_ids, second_seen = summarize(second, args)
    if second_seen <= first_seen:
        raise ValueError("second observation must be later than first")
    new_in_sample = second_ids.keys() - first_ids.keys()
    ages = [
        (second_seen - second_ids[event_id]).total_seconds()
        for event_id in new_in_sample
        if second_ids[event_id] is not None
    ]
    return {
        "first": first_summary,
        "second": second_summary,
        "seconds_between_observations": (second_seen - first_seen).total_seconds(),
        "ids_added_to_sample": len(new_in_sample),
        "ids_missing_from_second_sample": len(first_ids.keys() - second_ids.keys()),
        "later_only_ids_with_published_time": len(ages),
        "later_only_publication_to_observation_seconds_range": [min(ages), max(ages)] if ages else None,
        "either_response_at_request_limit": (
            max(first_summary["returned_rows"], second_summary["returned_rows"]) >= limit
            if limit is not None else None
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", nargs=2, type=Path, metavar=("FIRST", "SECOND"))
    mode.add_argument("--live-request", type=Path, metavar="REQUEST")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--bbox", nargs=4, type=float, required=True, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--id-field", required=True)
    parser.add_argument("--lat-field")
    parser.add_argument("--lon-field")
    parser.add_argument("--point-field")
    parser.add_argument("--time-field", required=True)
    parser.add_argument("--published-field")
    args = parser.parse_args()
    west, south, east, north = args.bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        parser.error("bbox needs increasing WGS84 longitude and latitude limits")
    if args.point_field and (args.lat_field or args.lon_field):
        parser.error("use either --point-field or both --lat-field and --lon-field")
    if not args.point_field and not (args.lat_field and args.lon_field):
        parser.error("latitude and longitude fields are required without --point-field")
    fields = selected_fields(args)
    if len(set(fields)) != len(fields):
        parser.error("each selected GUID must identify a distinct field")

    try:
        limit = None
        if args.offline:
            first, second = (read_json(path) for path in args.offline)
        else:
            if not 15 <= args.interval <= 300:
                parser.error("live interval must be between 15 and 300 seconds")
            body = read_json(args.live_request)
            if not isinstance(body, dict) or not isinstance(body.get("datasetId"), str) or not body["datasetId"].strip():
                parser.error("live request requires a datasetId in a JSON object")
            limit = body.get("limit")
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
                parser.error("live request requires an explicit row limit from 1 to 100")
            sorts = body.get("sort")
            filters = body.get("filters")
            if body.get("offset", 0) != 0 or not isinstance(sorts, list) or not isinstance(filters, list) or not filters:
                parser.error("live request requires offset zero, explicit filters and stable sort")
            if len(sorts) < 2 or not all(isinstance(item, dict) for item in sorts):
                parser.error("live request requires explicit time and ID sort fields")
            first_sort_guid = sorts[0].get("guid")
            valid_time_sort = first_sort_guid and first_sort_guid in {args.time_field, args.published_field}
            if not valid_time_sort or sorts[0].get("direction") != "desc":
                parser.error("live request must sort by the selected event or publication time descending")
            if sorts[-1].get("guid") != args.id_field:
                parser.error("live request must end its sort with the event ID as a tie breaker")
            if not isinstance(body.get("columns"), list) or not body["columns"]:
                parser.error("live request requires explicit columns")
            if set(body["columns"]) != set(fields):
                parser.error("live columns must match the selected minimal fields exactly")
            token = os.environ.get("DATALENS_IAM_TOKEN")
            org_id = os.environ.get("DATALENS_ORG_ID")
            if not token or not org_id:
                parser.error("DATALENS_IAM_TOKEN and DATALENS_ORG_ID must be set locally")
            first = fetch(body, org_id, token)
            time.sleep(args.interval)
            second = fetch(body, org_id, token)
        print(json.dumps(compare(first, second, args, limit), indent=2))
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.exit(1, f"Probe stopped: {error}\n")


if __name__ == "__main__":
    main()
