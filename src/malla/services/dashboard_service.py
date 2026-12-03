"""Consistent dashboard aggregates over one explicit, half-open time window.

Read from packet history, including the current hour and exact custom bounds.
Completed-hour rollups cannot answer these windows without losing recent data.
Cache complete snapshots for at most 30 seconds; never mix independently aged
list endpoints or truncate distributions to the first pages of packets/nodes.
"""

from __future__ import annotations

import math
import time
from contextlib import closing
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from ..config import get_config
from ..database.connection import get_db_connection
from ..utils.signal_quality import rssi_valid_sql, snr_valid_sql

RANGES = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
    "7d": 604800,
    "30d": 2592000,
    "all": None,
    "custom": None,
}
CACHE_SECONDS = 30


def get_dashboard_summary(
    range_key: str,
    since: float | None = None,
    until: float | None = None,
    tz_offset: int = 0,
) -> dict[str, Any]:
    cfg = get_config()
    return _snapshot(
        str(cfg.database_file),
        range_key,
        since,
        until,
        cfg.data_retention_hours,
        tz_offset,
        int(time.time() // CACHE_SECONDS),
    )


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _filled_bins(rows: list[dict[str, Any]], width: int) -> list[dict[str, int]]:
    if not rows:
        return []
    counts = {row["start"]: row["count"] for row in rows}
    return [
        {"start": start, "count": counts.get(start, 0)}
        for start in range(min(counts), max(counts) + width, width)
    ]


@lru_cache(maxsize=32)
def _snapshot(
    database: str,
    range_key: str,
    since: float | None,
    until: float | None,
    retention_hours: int,
    tz_offset: int,
    cache_slot: int,
) -> dict[str, Any]:
    # Database and cache slot are part of the key, including in multi-app tests.
    del database, cache_slot
    now = time.time()
    end = min(until, now) if until is not None else now
    duration = RANGES[range_key]
    start = end - duration if duration is not None else (since or 0)
    if retention_hours > 0:
        start = max(start, now - retention_hours * 3600)
    start = max(0, start)
    where = "timestamp >= ? AND timestamp < ?"
    bounds = (start, end)
    rssi = rssi_valid_sql()
    snr = snr_valid_sql()
    direct = "hop_start BETWEEN 0 AND 7 AND hop_start = hop_limit"
    valid_hops = "hop_start BETWEEN 0 AND 7 AND hop_limit BETWEEN 0 AND hop_start"

    with closing(get_db_connection()) as conn:
        # Every chart and metric observes the same database snapshot.
        conn.execute("BEGIN")
        totals = dict(
            conn.execute(
                f"""
            SELECT COUNT(*) AS total_packets,
                   COUNT(CASE WHEN timestamp >= ? THEN 1 END) AS recent_packets,
                   COALESCE(ROUND(100.0 * SUM(processed_successfully = 1) / NULLIF(COUNT(*), 0), 1), 0) AS success_rate,
                   AVG(CASE WHEN {rssi} THEN rssi END) AS avg_rssi,
                   AVG(CASE WHEN {snr} THEN snr END) AS avg_snr,
                   AVG(CASE WHEN {rssi} AND {snr} THEN snr END) AS rf_avg_snr,
                   MIN(timestamp) AS first_packet
            FROM packet_history WHERE {where}
        """,
                (max(start, end - 3600), *bounds),
            ).fetchone()
        )

        nodes = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT from_node_id AS node_id, COUNT(*) AS packet_count,
                   MAX(timestamp) AS last_seen,
                   AVG(CASE WHEN {direct} AND {rssi} THEN rssi END) AS avg_rssi,
                   AVG(CASE WHEN {direct} AND {snr} THEN snr END) AS avg_snr
            FROM packet_history WHERE {where} AND from_node_id IS NOT NULL
            GROUP BY from_node_id ORDER BY packet_count DESC, from_node_id
        """,
                bounds,
            )
        ]
        # Observed nodes include senders and addressed recipients, not broadcast.
        observed = conn.execute(
            f"""
            SELECT COUNT(*) FROM (
                SELECT from_node_id AS id FROM packet_history WHERE {where}
                UNION SELECT to_node_id AS id FROM packet_history WHERE {where}
            ) WHERE id IS NOT NULL AND id != 4294967295
        """,
            (*bounds, *bounds),
        ).fetchone()[0]
        totals.update(total_nodes=observed, active_nodes=len(nodes))
        top_nodes = nodes[:10]
        if top_nodes:
            marks = ",".join("?" for _ in top_nodes)
            names = {
                row["node_id"]: dict(row)
                for row in conn.execute(
                    f"SELECT node_id, long_name, short_name, hw_model FROM node_info WHERE node_id IN ({marks})",
                    [row["node_id"] for row in top_nodes],
                )
            }
            for node in top_nodes:
                info = names.get(node["node_id"], {})
                node.update(
                    display_name=info.get("long_name")
                    or info.get("short_name")
                    or f"!{node['node_id']:08x}",
                    hw_model=info.get("hw_model"),
                )
                node["last_seen"] = _iso(node["last_seen"])
        activity_distribution = {
            "very_active": sum(n["packet_count"] > 100 for n in nodes),
            "moderately_active": sum(10 < n["packet_count"] <= 100 for n in nodes),
            "lightly_active": sum(0 < n["packet_count"] <= 10 for n in nodes),
            "inactive": max(0, observed - len(nodes)),
        }
        gateways = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT gateway_id, COUNT(*) AS total_packets FROM packet_history
            WHERE {where} AND gateway_id IS NOT NULL
            GROUP BY gateway_id ORDER BY total_packets DESC, gateway_id
        """,
                bounds,
            )
        ]
        totals["gateways"] = len(gateways)
        protocols = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT COALESCE(portnum_name, 'UNKNOWN') AS portnum_name, COUNT(*) AS count
            FROM packet_history WHERE {where}
            GROUP BY portnum_name ORDER BY count DESC, portnum_name
        """,
                bounds,
            )
        ]
        hops = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT hop_start - hop_limit AS hops, COUNT(*) AS count
            FROM packet_history WHERE {where} AND {valid_hops}
            GROUP BY hops ORDER BY hops
        """,
                bounds,
            )
        ]
        rssi_bins = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT MIN(MAX(CAST((rssi + 150) / 5 AS INTEGER), 3), 18) * 5 - 150 AS start,
                   COUNT(*) AS count FROM packet_history WHERE {where} AND {rssi}
            GROUP BY start ORDER BY start
        """,
                bounds,
            )
        ]
        snr_bins = [
            dict(row)
            for row in conn.execute(
                f"""
            SELECT CAST((snr + 30.0) / 2 AS INTEGER) * 2 - 30 AS start, COUNT(*) AS count
            FROM packet_history WHERE {where} AND {snr} AND {rssi}
            GROUP BY start ORDER BY start
        """,
                bounds,
            )
        ]
        # Limit chart density even for years of history, while summing every row.
        first_packet = totals.pop("first_packet")
        chart_start = (
            max(start, first_packet or start)
            if range_key == "all" or not since and duration is None
            else start
        )
        span = max(0, end - chart_start)
        if span <= 3600:
            step = 60
        elif span <= 21600:
            step = 900
        elif span <= 172800:
            step = 3600
        else:
            step = max(86400, math.ceil(span / (120 * 86400)) * 86400)
        offset = tz_offset * 60
        buckets = {
            row["epoch"]: row["total_packets"]
            for row in conn.execute(
                f"""
            SELECT CAST((timestamp + ?) / ? AS INTEGER) * ? - ? AS epoch,
                   COUNT(*) AS total_packets FROM packet_history WHERE {where}
            GROUP BY epoch ORDER BY epoch
        """,
                (offset, step, step, offset, *bounds),
            )
        }
        first = math.floor((chart_start + offset) / step) * step - offset
        count = (
            max(0, min(122, math.ceil((end - first) / step)))
            if totals["total_packets"]
            else 0
        )
        timeline = [
            {
                "bucket": _iso(first + i * step),
                "total_packets": buckets.get(first + i * step, 0),
            }
            for i in range(count)
        ]

    return {
        "range": range_key,
        "window": {"since": _iso(start), "until": _iso(end)},
        "generated_at": _iso(now),
        "totals": totals,
        "activity": {
            "granularity": "day"
            if step >= 86400
            else "hour"
            if step >= 3600
            else "minute",
            "buckets": timeline,
            "pending": False,
        },
        "top_nodes": top_nodes,
        "node_activity": {"activity_distribution": activity_distribution},
        "gateways": gateways[:10],
        "hop_distribution": hops,
        "transport_types": protocols,
        "signal_quality": {
            "avg_rssi": totals["avg_rssi"],
            "avg_snr": totals["avg_snr"],
            "rssi_histogram": {
                "bin_width": 5,
                "bins": _filled_bins(rssi_bins, 5),
                "overflow_start": -60,
                "underflow_end": -130,
            },
            "snr_histogram": {
                "bin_width": 2,
                "bins": _filled_bins(snr_bins, 2),
                "rf_avg_snr": totals["rf_avg_snr"],
            },
        },
    }
