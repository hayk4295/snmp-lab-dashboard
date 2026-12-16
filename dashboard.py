"""Render traffic and counter-health summaries from a local CSV export."""
import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from html import escape
import json
import re
import sys

FIELDS = (
    "timestamp", "device", "interface", "speed_bps", "counter_bits",
    "uptime_ticks", "discontinuity_ticks", "in_octets", "out_octets",
)
TICK_LIMIT = 2**32 - 1
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)")


@dataclass(frozen=True)
class Reading:
    time: datetime
    device: str
    interface: str
    speed: int
    bits: int
    uptime: int | None
    discontinuity: int | None
    received: int | None
    sent: int | None


def timestamp(value):
    if not STAMP.fullmatch(value):
        raise ValueError("timestamp must be ISO 8601 with a UTC offset")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def number(row, field, limit, optional=False):
    value = row[field]
    if optional and not value:
        return None
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError(f"{field} must be an unsigned integer")
    result = int(value)
    if result > limit:
        raise ValueError(f"{field} exceeds {limit}")
    return result


def label(row, key):
    value = row[key].strip()
    if not value or len(value) > 120 or not value.isprintable():
        raise ValueError(f"{key} must be 1–120 printable characters")
    return value


def readings(stream):
    reader = csv.DictReader(stream, strict=True)
    if reader.fieldnames is None or sorted(reader.fieldnames) != sorted(FIELDS):
        raise ValueError("CSV header must contain exactly: " + ", ".join(FIELDS))
    seen = set()
    data = {}
    for row in reader:
        try:
            if None in row or None in row.values():
                raise ValueError("wrong number of columns")
            bits = number(row, "counter_bits", 64)
            speed = number(row, "speed_bps", 10**15)
            if bits not in (32, 64) or speed <= 0:
                raise ValueError("counter_bits must be 32 or 64 and speed_bps positive")
            limit = 2**bits - 1
            r = Reading(
                timestamp(row["timestamp"]), label(row, "device"), label(row, "interface"),
                speed, bits, number(row, "uptime_ticks", TICK_LIMIT, True),
                number(row, "discontinuity_ticks", TICK_LIMIT, True),
                number(row, "in_octets", limit, True), number(row, "out_octets", limit, True),
            )
            pair = (r.device, r.interface)
            key = (*pair, r.time)
            if key in seen:
                raise ValueError("duplicate timestamp for interface (after UTC normalization)")
            seen.add(key)
            data.setdefault(pair, []).append(r)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"CSV row ending at line {reader.line_num}: {exc}") from exc
    if not data:
        raise ValueError("CSV has no readings")
    return {key: sorted(rows, key=lambda r: r.time) for key, rows in data.items()}


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def unavailable(status):
    return {"status": status, "rate_bps": None, "utilization_pct": None, "above_threshold": None}


def counter(previous, current, modulus, speed, elapsed, warn):
    if previous is None or current is None:
        return unavailable("missing_counter")
    capacity = speed * elapsed / 8
    if capacity >= modulus:
        return unavailable("rollover_ambiguous")
    delta = (current - previous) % modulus
    if delta > capacity:
        return unavailable("exceeds_link_speed")
    rate = delta * 8 / elapsed
    utilization = rate * 100 / speed
    return {
        "status": "wrap_estimate" if current < previous else "ok",
        "rate_bps": round(float(rate), 2),
        "utilization_pct": round(float(utilization), 2),
        "above_threshold": utilization >= warn,
    }


def snapshot(previous, current, max_gap, warn):
    result = {"timestamp": iso(current.time), "seconds": None, "speed_bps": current.speed}
    reason = "baseline"
    if previous is not None:
        us = (current.time - previous.time) // timedelta(microseconds=1)
        elapsed = Fraction(us, 1_000_000)
        result["seconds"] = float(elapsed)
        if elapsed > max_gap:
            reason = "gap"
        elif current.speed != previous.speed or current.bits != previous.bits:
            reason = "configuration_changed"
        elif None in (current.uptime, previous.uptime, current.discontinuity, previous.discontinuity):
            reason = "missing_continuity"
        elif current.uptime < previous.uptime:
            reason = "uptime_decreased"
        elif current.discontinuity != previous.discontinuity:
            reason = "counter_discontinuity"
        else:
            reason = None
    for name, attr in (("in", "received"), ("out", "sent")):
        result[name] = (
            unavailable(reason) if reason else
            counter(getattr(previous, attr), getattr(current, attr), 2**current.bits,
                    current.speed, elapsed, warn)
        )
    return result


def build_report(data, max_gap, warn):
    interfaces = []
    for (device, interface), rows in sorted(data.items()):
        pairs = zip([None, *rows[:-1]], rows)
        history = [snapshot(previous, current, max_gap, warn) for previous, current in pairs]
        interfaces.append({
            "device": device, "interface": interface,
            "latest": history[-1], "history": history,
        })
    return {
        "warn_pct": float(warn), "max_gap_seconds": max_gap,
        "interfaces": interfaces,
    }


def display_metric(metric):
    if metric["rate_bps"] is None:
        return f"n/a ({metric['status']})"
    text = f"{metric['rate_bps']:,.2f} bps ({metric['utilization_pct']:.2f}%)"
    if metric["status"] == "wrap_estimate":
        text += " [wrap estimate]"
    if metric["above_threshold"]:
        text += " [HIGH]"
    return text


def render_text(report):
    lines = [
        "SNMP Lab Dashboard (local CSV)",
        f"High utilization threshold: {report['warn_pct']:g}%; max gap: {report['max_gap_seconds']} s",
        "Latest observation per interface:",
    ]
    for item in report["interfaces"]:
        latest = item["latest"]
        lines.append(f"{item['device']} / {item['interface']} @ {latest['timestamp']}")
        lines.append("  IN  " + display_metric(latest["in"]))
        lines.append("  OUT " + display_metric(latest["out"]))
    return "\n".join(lines)


def render_html(report):
    sections = []
    for item in report["interfaces"]:
        heading = escape(f"{item['device']} / {item['interface']}")
        rows = []
        for index, entry in enumerate(reversed(item["history"])):
            cells = [escape(entry["timestamp"])]
            for direction in ("in", "out"):
                metric = entry[direction]
                cls = (
                    "high" if metric["above_threshold"] else
                    "missing" if metric["rate_bps"] is None else "normal"
                )
                cells.append(f'<span class="{cls}">{escape(display_metric(metric))}</span>')
            cells[0] += " (latest)" if not index else ""
            rows.append("<tr><td>" + "</td><td>".join(cells) + "</td></tr>")
        sections.append(
            f"<section><h2>{heading}</h2><table><thead><tr><th>UTC observation</th>"
            "<th>Inbound</th><th>Outbound</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table></section>"
        )
    notice = (
        f"High utilization threshold: {report['warn_pct']:g}%. "
        f"Do not bridge gaps beyond {report['max_gap_seconds']} seconds. "
        "This report reflects only observations in the input file."
    )
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>SNMP Lab Dashboard</title><style>"
        "body{font:1rem system-ui,sans-serif;margin:2rem auto;padding:0 1rem;color:#0b2740;"
        "background:#f4f8fb;max-width:65rem}section{background:white;padding:1rem;margin:1rem 0;"
        "border:1px solid #bfd4e0;border-radius:.4rem;overflow:auto}"
        "h2{margin-top:0}table{border-collapse:collapse;width:100%}"
        "th,td{text-align:left;padding:.6rem;border-bottom:1px solid #d8e4ec}"
        ".high{color:#8b2b0b;font-weight:bold}.missing{color:#4f6273}</style>"
        f"<main><h1>SNMP Lab Dashboard</h1><p>{notice}</p>"
        + "".join(sections) + "</main></html>"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", help="local CSV containing counter exports")
    parser.add_argument("--format", choices=("text", "json", "html"), default="text")
    parser.add_argument("--max-gap", type=int, default=180, help="maximum interval in seconds")
    parser.add_argument("--warn-pct", default="80", help="utilization percentage threshold")
    args = parser.parse_args(argv)
    try:
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,6})?", args.warn_pct):
            raise ValueError("--warn-pct must be a decimal percentage")
        warn = Fraction(args.warn_pct)
        if not 0 < warn <= 100 or args.max_gap <= 0:
            raise ValueError("--warn-pct must be in (0, 100] and --max-gap positive")
        with open(args.csv_file, encoding="utf-8-sig", newline="") as stream:
            report = build_report(readings(stream), args.max_gap, warn)
    except (OSError, ValueError, ZeroDivisionError, csv.Error) as exc:
        parser.exit(2, f"Error: {exc}\n")
    if args.format == "json":
        report = json.dumps(report, indent=2)
    elif args.format == "html":
        report = render_html(report)
    else:
        report = render_text(report)
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
