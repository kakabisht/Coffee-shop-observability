#!/usr/bin/env python3
"""Record one real run of the local stack as fixtures.json for the static Daily Grind page.

"Record once, replay": the public page never talks to this stack. It replays what this
script captures from a local `docker compose up`:

  * orders   - status history with millisecond offsets, per scenario
  * traces   - the Jaeger span tree for each order's trace
  * logs     - OpenSearch log records correlated by traceId
  * metrics  - a filtered snapshot of the collector's Prometheus endpoint

Only allow-listed fields are kept, so host names, container IDs, IPs and process
details do not end up in a file that gets published.

Standard library only. Usage:

    docker compose up -d --build
    python3 scripts/record_fixtures.py --out fixtures.json
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from validate_e2e import BASE, JAEGER, SEARCH, eventually, request, require, trace_for  # noqa: E402

METRICS_URL = os.getenv("METRICS_URL", "http://localhost:9464/metrics")
EXPECTED = ["received", "checking_inventory", "ingredients_reserved", "preparing", "ready"]

SPAN_ATTR_PREFIXES = ("coffee.", "http.request.method", "http.response.status_code", "http.route",
                      "http.method", "http.status_code", "url.path", "db.system", "db.operation",
                      "db.sql.table", "db.statement", "db.query.text", "error.type")
LOG_ATTR_KEYS = {"order_id", "drink", "size", "scenario", "price", "status", "outcome"}
# Labels the collector adds that identify the machine rather than the demo.
DROP_LABELS = {"instance", "service_instance_id", "host_name", "host_arch", "os_type",
               "os_description", "process_pid", "process_executable_path", "process_command",
               "process_command_args", "process_owner", "container_id", "telemetry_sdk_version",
               "process_runtime_description"}


def parse_time(value):
    """Parse ISO timestamps or epoch nanoseconds into an aware datetime."""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        return datetime.fromtimestamp(int(value) / 1e9, timezone.utc)
    text = value.replace("Z", "+00:00")
    match = re.match(r"^(.*\.\d{6})\d*(.*)$", text)  # fromisoformat only takes microseconds
    if match:
        text = match.group(1) + match.group(2)
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def offset_ms(start, value):
    return round((parse_time(value) - start).total_seconds() * 1000)


def attr_value(value):
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value:
            return value[key]
    return None


def place_order(scenario, drink, size):
    created = request(BASE + "/orders", {"drink": drink, "size": size, "scenario": scenario})
    order_id = created["order_id"]

    def ready():
        order = request(BASE + "/orders/" + str(order_id))
        require(order["status"] != "failed", "Order failed: " + json.dumps(order))
        return order if order["status"] == "ready" else None

    order = eventually(ready, "{} order {} reached ready".format(scenario, order_id))
    statuses = [h["status"] for h in order["history"]]
    require(statuses == EXPECTED, "Unexpected lifecycle for order {}: {}".format(order_id, statuses))
    start = parse_time(order["history"][0]["created_at"])
    return {
        "scenario": scenario,
        "orderId": order_id,
        "drink": order["drink"],
        "size": order["size"],
        "price": order["price"],
        "history": [{"status": h["status"], "message": h["message"],
                     "atMs": offset_ms(start, h["created_at"])} for h in order["history"]],
        "_start": start,
    }


def fetch_trace(trace_id, start):
    body = request(JAEGER + "/api/v3/traces/" + trace_id, raw=True)
    spans = []
    for line in body.splitlines():
        if not line.strip():
            continue
        envelope = json.loads(line)
        if "error" in envelope:
            raise RuntimeError("Jaeger error: " + str(envelope["error"]))
        for resource in envelope.get("result", {}).get("resourceSpans", []):
            attrs = resource.get("resource", {}).get("attributes", [])
            service = next((attr_value(a["value"]) for a in attrs if a["key"] == "service.name"), None)
            for scope in resource.get("scopeSpans", []):
                for span in scope.get("spans", []):
                    begin, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
                    spans.append({
                        "spanId": span["spanId"],
                        "parentSpanId": span.get("parentSpanId") or None,
                        "service": service,
                        "name": span["name"],
                        "kind": span.get("kind"),
                        "startMs": offset_ms(start, begin),
                        "durationMs": round((end - begin) / 1e6, 2),
                        "status": span.get("status", {}).get("code", "STATUS_CODE_UNSET"),
                        "attributes": {a["key"]: attr_value(a["value"]) for a in span.get("attributes", [])
                                       if a["key"].startswith(SPAN_ATTR_PREFIXES)},
                    })
    spans.sort(key=lambda s: (s["startMs"], s["name"]))
    return spans


def flatten(source, prefix=""):
    for key, value in source.items():
        path = prefix + key
        if isinstance(value, dict):
            for item in flatten(value, path + "."):
                yield item
        else:
            yield path, value


def fetch_logs(trace_id, start):
    query = {"size": 100, "query": {"match": {"traceId": trace_id}}}
    hits = request(SEARCH + "/coffee-shop-logs-*/_search", query)["hits"]["hits"]
    logs = []
    for hit in hits:
        src = hit["_source"]
        fields = dict(flatten(src))
        stamp = src.get("time") or src.get("@timestamp") or src.get("observedTime")
        service = src.get("serviceName") or next(
            (v for k, v in fields.items() if k.endswith(("service.name", "service@name"))), None)
        attributes = {}
        for key, value in fields.items():
            leaf = re.split(r"[.@]", key)[-1]
            if leaf in LOG_ATTR_KEYS and "resource" not in key:
                attributes[leaf] = value
        logs.append({
            "atMs": offset_ms(start, stamp) if stamp else None,
            "severity": src.get("severityText"),
            "service": service,
            "body": src.get("body"),
            "spanId": src.get("spanId"),
            "attributes": attributes,
        })
    logs.sort(key=lambda entry: entry["atMs"] if entry["atMs"] is not None else 0)
    return logs


FINAL_LOGS = {"Coffee prepared", "Order ready for pickup"}


def settled_logs(trace_id, start):
    """Return logs once the order's final records are indexed; batches can land minutes apart."""
    logs = fetch_logs(trace_id, start)
    return logs if FINAL_LOGS <= {entry["body"] for entry in logs} else None


def snapshot_metrics():
    text = request(METRICS_URL, raw=True)
    label = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)",?')
    kept = []
    for line in text.splitlines():
        name = line.split()[2] if line.startswith("#") and len(line.split()) > 2 else line.split("{")[0].split(" ")[0]
        if not name.startswith("coffee_"):
            continue
        if not line.startswith("#") and "{" in line:
            head, rest = line.split("{", 1)
            labels, tail = rest.rsplit("}", 1)
            pairs = ['{}="{}"'.format(k, v) for k, v in label.findall(labels) if k not in DROP_LABELS]
            line = "{}{{{}}}{}".format(head, ",".join(pairs), tail)
        kept.append(line)
    return "\n".join(kept) + "\n" if kept else None  # None makes eventually() retry


def repo_commit():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                       cwd=os.path.dirname(os.path.abspath(__file__)),
                                       stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", default="fixtures.json", help="output path (default: fixtures.json)")
    parser.add_argument("--scenarios", default="normal,slow_io,slow_cpu",
                        help="comma-separated scenarios; the page uses normal, slow_io and slow_cpu")
    parser.add_argument("--runs", type=int, default=3, help="orders per scenario; timelines use the median")
    parser.add_argument("--drink", default="cappuccino")
    parser.add_argument("--size", default="medium")
    parser.add_argument("--export-wait", type=int, default=15,
                        help="seconds to wait for batched telemetry export before querying")
    args = parser.parse_args()

    eventually(lambda: request(BASE + "/healthz").get("status") == "ok", "Order API ready")
    require(request(BASE + "/config")["demo_scenarios_enabled"],
            "Set ENABLE_DEMO_SCENARIOS=true for the local stack before recording")

    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    orders = [place_order(s, args.drink, args.size) for s in scenarios for _ in range(args.runs)]

    print("Waiting {}s for telemetry export...".format(args.export_wait), flush=True)
    time.sleep(args.export_wait)

    for order in orders:
        start = order.pop("_start")
        order["traceId"] = eventually(lambda: trace_for(order["orderId"]),
                                      "trace for order {}".format(order["orderId"]))
        order["trace"] = eventually(lambda: fetch_trace(order["traceId"], start),
                                    "span tree for order {}".format(order["orderId"]))
        order["logs"] = eventually(lambda: settled_logs(order["traceId"], start),
                                   "logs for order {}".format(order["orderId"]))

    timelines = {}
    for scenario in scenarios:
        runs = [o for o in orders if o["scenario"] == scenario]
        timelines[scenario] = {
            status: round(statistics.median(next(h["atMs"] for h in o["history"] if h["status"] == status)
                                            for o in runs))
            for status in EXPECTED[1:]
        }

    fixtures = {
        "recordedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "source": {"repo": "https://github.com/kakabisht/Coffee-shop-observability",
                   "commit": repo_commit(), "runsPerScenario": args.runs},
        "timelines": timelines,
        "orders": orders,
        "metrics": {"scrapedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "text": eventually(snapshot_metrics, "metrics snapshot")},
    }
    with open(args.out, "w") as handle:
        json.dump(fixtures, handle, indent=2)
        handle.write("\n")
    print("Wrote {} ({} orders, {:.1f} KB)".format(args.out, len(orders), os.path.getsize(args.out) / 1024))
    for scenario, timeline in timelines.items():
        print("  {:<9} ready after {} ms".format(scenario, timeline["ready"]))


if __name__ == "__main__":
    main()
