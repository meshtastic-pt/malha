"""End-to-end coverage for the active-node ranking."""

import pytest
from playwright.sync_api import Page, expect


@pytest.mark.e2e
def test_top_nodes_are_presented_as_a_responsive_ranking(
    page: Page, test_server_url: str
):
    """Render active nodes as ranking cards instead of a nested table."""
    page.goto(test_server_url)
    page.wait_for_selector("#topNodesLoading", state="hidden", timeout=20000)

    ranking = page.locator("#topNodesRanking")
    items = ranking.locator(".top-node-item")

    expect(ranking).to_be_visible()
    expect(items.first).to_be_visible()
    expect(ranking.locator("table")).to_have_count(0)
    expect(items.first.locator(".top-node-rank .bi-trophy-fill")).to_be_visible()
    expect(items.first.locator(".top-node-activity-bar")).to_be_visible()

    page.set_viewport_size({"width": 390, "height": 844})
    first_box = items.nth(0).bounding_box()
    second_box = items.nth(1).bounding_box()

    assert first_box is not None
    assert second_box is not None
    assert abs(first_box["x"] - second_box["x"]) < 1
    assert second_box["y"] > first_box["y"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.e2e
def test_local_home_survives_refresh_range_and_theme_changes(
    page: Page, test_server_url: str
):
    """Keep the Portuguese home and ranking working with the upstream v1 API."""
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{test_server_url}/?range=7d")
    page.wait_for_selector("#topNodesRanking .top-node-item", timeout=20000)
    expect(page.locator(".network-overview")).to_contain_text("Estado geral da malha")
    expect(page.locator("html")).to_have_attribute("lang", "pt-PT")

    # Consent remains opt-in after the new app shell is integrated.
    expect(page.locator("#cookie-consent")).to_be_visible()
    page.locator("#cookie-consent-reject").click()
    expect(page.locator("#rybbit-analytics")).to_have_count(0)

    page.locator("#refresh-toggle").click()
    for theme in ("light", "dark"):
        page.evaluate(
            "theme => { document.documentElement.setAttribute('data-bs-theme', theme); "
            "window.dispatchEvent(new CustomEvent('themeChanged', {detail: {theme}})); }",
            theme,
        )
        page.wait_for_function("chartInstances.timeSeriesChart?.data.labels.length > 0")
        assert (
            page.evaluate(
                "getComputedStyle(document.documentElement)"
                ".getPropertyValue('--bs-primary-rgb').trim()"
            )
            == "62, 197, 126"
        )
        expected_background = (
            "rgb(33, 37, 41)" if theme == "dark" else "rgb(250, 251, 252)"
        )
        assert page.evaluate("getComputedStyle(document.body).backgroundColor") == (
            expected_background
        )

    with page.expect_response("**/api/v1/stats/summary?range=24h&*"):
        page.locator('#timelineRangeButtons [data-range="24h"]').click()
    expect(page.locator("#timelinePeriodLabel")).to_have_text("Últimas 24 horas")
    page.wait_for_function("timelineData?.granularity === 'hour'")
    for _ in range(2):
        page.locator("#refresh-now").click()
        expect(page.locator("#refresh-now")).to_be_enabled(timeout=20000)
    expect(page.locator("#topNodesRanking .top-node-item").first).to_be_visible()
    assert not errors, errors


@pytest.mark.e2e
def test_home_hop_chart_counts_valid_v1_packet_hops(page: Page, test_server_url: str):
    """Routing shows packet hop counts, including gaps and direct receptions."""
    page.route(
        "**/api/v1/packets?**",
        lambda route: route.fulfill(
            json={
                "data": [{"hop_count": h} for h in (0, 0, 1, 3, None, -1, 8)],
                "meta": {"pagination": {"has_next": False}},
            }
        ),
    )
    page.goto(test_server_url)
    page.wait_for_function("!!chartInstances.hopDistributionChart", timeout=20000)
    data = page.evaluate("chartInstances.hopDistributionChart.data.datasets[0].data")
    assert data == [2, 1, 0, 1]
    expect(page.locator("#hopDistributionCaption")).to_contain_text("direto 50.0%")
