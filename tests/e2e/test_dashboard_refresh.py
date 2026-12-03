"""One home snapshot drives every panel, including automatic refresh and empty windows."""

import pytest
from playwright.sync_api import expect


@pytest.fixture
def dashboard_snapshot():
    def make(value=2):
        return {
            "range": "7d",
            "generated_at": f"2026-01-01T12:00:{value:02d}Z",
            "totals": {
                "total_nodes": value + 1,
                "active_nodes": value,
                "total_packets": value,
                "recent_packets": value,
                "gateways": value,
                "avg_rssi": -70 - value,
                "avg_snr": 0,
                "success_rate": 100,
            },
            "activity": {
                "granularity": "hour",
                "buckets": [{"bucket": "2026-01-01T12:00:00Z", "total_packets": value}],
            },
            "top_nodes": [
                {"node_id": 123, "display_name": f"Node {value}", "packet_count": value}
            ],
            "node_activity": {
                "activity_distribution": {"lightly_active": value, "inactive": 1}
            },
            "gateways": [{"gateway_id": "Gateway", "total_packets": value}],
            "hop_distribution": [{"hops": 0, "count": value}],
            "transport_types": [{"portnum_name": "TEXT_MESSAGE_APP", "count": value}],
            "signal_quality": {
                "avg_rssi": -70 - value,
                "avg_snr": 0,
                "rssi_histogram": {
                    "bin_width": 5,
                    "bins": [{"start": -80, "count": value}],
                },
                "snr_histogram": {
                    "bin_width": 2,
                    "rf_avg_snr": 0,
                    "bins": [{"start": 0, "count": value}],
                },
            },
        }

    return make


def _ready(page):
    expect(page.locator(".malha-home")).to_have_attribute("aria-busy", "false")
    page.evaluate("document.querySelector('#cookie-consent-reject')?.click()")


def _assert_panels(page, value):
    expect(page.locator('[data-metric="total_packets"]').first).to_have_text(str(value))
    expect(page.locator('[data-metric="avg_rssi"]')).to_have_text(f"{-70 - value} dBm")
    expect(page.locator('[data-metric="avg_snr"]')).to_have_text("0 dB")
    expect(page.locator(".top-node-name")).to_have_text(f"Node {value}")
    values = page.evaluate("""() => Object.fromEntries([
        'timeSeriesChart', 'gatewayActivityChart', 'nodeActivityChart',
        'hopDistributionChart', 'packetTypesChart', 'rssiHistogramChart', 'snrHistogramChart'
    ].map(k => [k, chartInstances[k].data.datasets[0].data]))""")
    for key, counts in values.items():
        assert value in counts, (key, counts)


def test_global_range_refreshes_every_panel_and_empty_data_clears_charts(
    page, test_server_url, dashboard_snapshot
):
    snapshot = dashboard_snapshot(2)
    urls = []

    def respond(route):
        urls.append(route.request.url)
        route.fulfill(json={"data": snapshot, "meta": {}})

    page.route("**/api/v1/stats/dashboard?**", respond)
    page.goto(test_server_url)
    _ready(page)
    _assert_panels(page, 2)
    snapshot = dashboard_snapshot(9)
    page.locator("#globalRangeButton").click()
    page.get_by_role("button", name="Última hora", exact=True).click()
    _assert_panels(page, 9)
    assert "range=1h" in urls[-1]
    expect(page.locator("#timelinePeriodLabel")).to_have_text("Última hora")
    snapshot = dashboard_snapshot(0)
    snapshot["totals"].update(
        avg_rssi=None, avg_snr=None, total_nodes=0, success_rate=0
    )
    for key in ("top_nodes", "gateways", "hop_distribution", "transport_types"):
        snapshot[key] = []
    snapshot["activity"]["buckets"] = []
    snapshot["node_activity"]["activity_distribution"] = {}
    snapshot["signal_quality"]["rssi_histogram"]["bins"] = []
    snapshot["signal_quality"]["snr_histogram"]["bins"] = []
    page.evaluate(
        "MallaRange.set('custom', {sinceEpoch: 1700000000, untilEpoch: 1700003600})"
    )
    expect(page.locator('[data-metric="total_packets"]').first).to_have_text("0")
    expect(page.locator('[data-metric="avg_rssi"]')).to_have_text("—")
    expect(page.locator("#topNodesEmpty")).to_be_visible()
    expect(page.locator("#hopDistributionCaption")).to_have_text("Sem dados no período")
    assert "range=custom" in urls[-1] and "since=" in urls[-1] and "until=" in urls[-1]
    assert page.evaluate(
        "Object.values(chartInstances).every(c => c.data.datasets.every(d => d.data.every(n => n === 0)))"
    )
    # Returning from an empty window must recreate charts, too.
    snapshot = dashboard_snapshot(4)
    page.locator('#timelineRangeButtons [data-range="24h"]').click()
    _assert_panels(page, 4)


def test_automatic_manual_pause_and_visibility_refresh(
    page, test_server_url, dashboard_snapshot
):
    page.clock.install()
    value = 2
    calls = []

    def respond(route):
        calls.append(route.request.url)
        route.fulfill(json={"data": dashboard_snapshot(value), "meta": {}})

    page.route("**/api/v1/stats/dashboard?**", respond)
    page.goto(test_server_url)
    _ready(page)
    _assert_panels(page, 2)
    value = 3
    page.clock.run_for(31000)
    _assert_panels(page, 3)
    page.locator("#refresh-toggle").click()
    paused_calls = len(calls)
    page.clock.run_for(61000)
    assert len(calls) == paused_calls
    value = 4
    page.locator("#refresh-now").click()
    _assert_panels(page, 4)
    expect(page.locator("#refresh-state")).to_contain_text("Em pausa")
    value = 5
    page.locator("#refresh-toggle").click()
    _assert_panels(page, 5)
    page.evaluate(
        "Object.defineProperty(document, 'hidden', {configurable: true, value: true}); document.dispatchEvent(new Event('visibilitychange'))"
    )
    hidden_calls = len(calls)
    page.clock.run_for(61000)
    assert len(calls) == hidden_calls
    value = 6
    page.evaluate(
        "Object.defineProperty(document, 'hidden', {configurable: true, value: false}); document.dispatchEvent(new Event('visibilitychange'))"
    )
    _assert_panels(page, 6)


def test_late_response_cannot_overwrite_newer_range(
    page, test_server_url, dashboard_snapshot
):
    page.route(
        "**/api/v1/stats/dashboard?**",
        lambda r: r.fulfill(json={"data": dashboard_snapshot(2), "meta": {}}),
    )
    page.goto(test_server_url)
    _ready(page)
    page.evaluate("""() => {
        window.pendingDashboard = {};
        window.MallaAPI.get = url => new Promise(resolve => {
            pendingDashboard[new URL(url, location).searchParams.get('range')] = resolve;
        });
        MallaRange.set('1h'); MallaRange.set('6h');
    }""")
    page.evaluate("data => pendingDashboard['6h'](data)", dashboard_snapshot(6))
    _assert_panels(page, 6)
    page.evaluate("data => pendingDashboard['1h'](data)", dashboard_snapshot(1))
    _assert_panels(page, 6)
    expect(page.locator("#timelinePeriodLabel")).to_have_text("Últimas 6 horas")


def test_failed_refresh_does_not_claim_success(
    page, test_server_url, dashboard_snapshot
):
    fail = False

    def respond(route):
        if fail:
            route.fulfill(status=500, json={"error": {"message": "Failure"}})
        else:
            route.fulfill(json={"data": dashboard_snapshot(2), "meta": {}})

    page.route("**/api/v1/stats/dashboard?**", respond)
    page.goto(test_server_url)
    _ready(page)
    previous_stamp = page.locator(".refresh-time").inner_text()
    fail = True
    page.locator("#refresh-now").click()
    expect(page.locator("#refresh-state")).to_contain_text("Falha")
    expect(page.locator("#activityTimelinePanelsError")).to_be_visible()
    assert page.locator(".refresh-time").inner_text() == previous_stamp
    fail = False
    page.locator("#refresh-now").click()
    expect(page.locator("#activityTimelinePanelsError")).to_be_hidden()
