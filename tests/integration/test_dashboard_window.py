"""The home dashboard must use one exact window for every metric."""

import sqlite3
from types import SimpleNamespace

import pytest

from src.malla.services import dashboard_service as service

NOW = 1_700_000_000.0


@pytest.fixture
def window_packets(app, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: clock[0]))
    service._snapshot.cache_clear()
    with sqlite3.connect(app.config["DATABASE_FILE"]) as db:
        db.execute("DELETE FROM packet_history")
        rows = [
            (
                NOW - age,
                "test",
                100 + i,
                999,
                f"gw-{i}",
                f"TYPE_{i}",
                -70 - i * 5,
                float(i),
                3,
                3 - i % 4,
                i % 2,
            )
            for i, age in enumerate((60, 1200, 7200, 36000, 172800, 864000, 3456000))
        ]
        db.executemany(
            """INSERT INTO packet_history
            (timestamp, topic, from_node_id, to_node_id, gateway_id, portnum_name,
             rssi, snr, hop_start, hop_limit, processed_successfully)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    yield clock
    service._snapshot.cache_clear()


@pytest.mark.parametrize(
    "period,count",
    [
        ("15m", 1),
        ("1h", 2),
        ("6h", 3),
        ("24h", 4),
        ("7d", 5),
        ("30d", 6),
        ("all", 7),
    ],
)
def test_every_panel_uses_selected_window(client, window_packets, period, count):
    response = client.get(f"/api/v1/stats/dashboard?range={period}")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json["data"]
    totals = data["totals"]
    assert totals["total_packets"] == count
    assert totals["active_nodes"] == count
    assert totals["total_nodes"] == count + 1  # includes the addressed recipient
    assert totals["gateways"] == count
    assert totals["avg_rssi"] == pytest.approx(-70 - (count - 1) * 2.5)
    assert totals["avg_snr"] == pytest.approx((count - 1) / 2)
    assert totals["success_rate"] == round(100 * (count // 2) / count, 1)
    assert sum(row["total_packets"] for row in data["activity"]["buckets"]) == count
    assert sum(row["count"] for row in data["transport_types"]) == count
    assert sum(row["total_packets"] for row in data["gateways"]) == count
    assert sum(row["count"] for row in data["hop_distribution"]) == count
    assert sum(row["packet_count"] for row in data["top_nodes"]) == count
    assert data["node_activity"]["activity_distribution"]["lightly_active"] == count
    assert data["node_activity"]["activity_distribution"]["inactive"] == 1
    assert (
        sum(row["count"] for row in data["signal_quality"]["rssi_histogram"]["bins"])
        == count
    )


def test_custom_window_includes_start_excludes_end(client, window_packets):
    response = client.get(
        f"/api/v1/stats/dashboard?range=custom&since={NOW - 7200}&until={NOW - 60}"
    )
    assert response.status_code == 200
    data = response.json["data"]
    assert data["totals"]["total_packets"] == 2
    assert {row["node_id"] for row in data["top_nodes"]} == {101, 102}
    assert data["totals"]["recent_packets"] == 1
    assert sum(b["total_packets"] for b in data["activity"]["buckets"]) == 2


def test_empty_window_clears_all_values(client, window_packets):
    data = client.get(
        f"/api/v1/stats/dashboard?range=custom&since={NOW - 30}&until={NOW}"
    ).json["data"]
    assert data["totals"]["total_packets"] == 0
    assert data["totals"]["avg_snr"] is None
    assert data["totals"]["avg_rssi"] is None
    assert data["top_nodes"] == data["gateways"] == data["hop_distribution"] == []
    assert data["activity"]["buckets"] == []


def test_cache_expires_and_new_signal_values_are_returned(client, app, window_packets):
    first = client.get("/api/v1/stats/dashboard?range=15m").json["data"]
    with sqlite3.connect(app.config["DATABASE_FILE"]) as db:
        db.execute(
            "INSERT INTO packet_history (timestamp, topic, from_node_id, rssi, snr) VALUES (?, 'test', 555, -110, 0)",
            (NOW - 1,),
        )
    assert client.get("/api/v1/stats/dashboard?range=15m").json["data"] == first
    window_packets[0] += 31
    second = client.get("/api/v1/stats/dashboard?range=15m").json["data"]
    assert second["totals"]["total_packets"] == 2
    assert second["totals"]["avg_rssi"] == -90
    assert second["totals"]["avg_snr"] == 0  # valid zero is not missing


@pytest.mark.parametrize(
    "query",
    [
        "range=custom",
        "range=nope",
        "range=custom&since=nan",
        "range=custom&since=200&until=100",
        "range=7d&since=100",
    ],
)
def test_invalid_window_rejected(client, query):
    assert client.get("/api/v1/stats/dashboard?" + query).status_code == 400


def test_counts_are_not_limited_to_first_5000_packets(client, app, window_packets):
    with sqlite3.connect(app.config["DATABASE_FILE"]) as db:
        db.executemany(
            "INSERT INTO packet_history (timestamp, topic, from_node_id, hop_start, hop_limit, rssi, snr) VALUES (?, 'test', 555, 3, 0, 0, -32)",
            [(NOW - 1,)] * 6000,
        )
    data = client.get("/api/v1/stats/dashboard?range=15m").json["data"]
    assert data["totals"]["total_packets"] == 6001
    assert data["top_nodes"][0]["packet_count"] == 6000
    assert sum(row["count"] for row in data["hop_distribution"]) == 6001
    assert data["totals"]["avg_rssi"] == -70  # invalid/sentinel signal excluded
    assert data["totals"]["avg_snr"] == 0


def test_retention_and_custom_end_are_applied_together(client, app, window_packets):
    app.config["APP_CONFIG"].data_retention_hours = 1
    data = client.get("/api/v1/stats/dashboard?range=all").json["data"]
    assert data["totals"]["total_packets"] == 2
    data = client.get(f"/api/v1/stats/dashboard?range=custom&until={NOW - 7200}").json[
        "data"
    ]
    assert data["totals"]["total_packets"] == 0


def test_timezone_buckets_preserve_exact_total(client, window_packets):
    for offset in (-720, -210, 345, 840):
        data = client.get(f"/api/v1/stats/dashboard?range=all&tz_offset={offset}").json[
            "data"
        ]
        assert sum(b["total_packets"] for b in data["activity"]["buckets"]) == 7
