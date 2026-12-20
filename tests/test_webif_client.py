"""Regression tests for the WebIF 0.2.0 package using synthetic HTTP only."""

import asyncio
from pathlib import Path

from httpx import AsyncClient, MockTransport, Request, Response
import pytest
from weishaupt_webif_api import WebifConnection, WeishauptWebifError
from weishaupt_webif_api.exceptions import CooldownActiveError

from custom_components.weishaupt_modbus.webif.wsb import WsbWebifConnection


def client(tmp_path: Path) -> WebifConnection:
    """Skip discovery to exercise normalized category reads in isolation."""
    api = WebifConnection(
        "example.invalid",
        "fixture",
        "fixture",
        normalized=True,
        request_delay=0,
        cooldown_delay=0,
        wait_on_cooldown=False,
        storage_path=tmp_path,
    )
    api._initialized = True
    api._token = "fixture"
    api._stack_codes = {"Waermepumpe": "01"}
    return api


async def test_normalized_webif_and_empty_response(tmp_path: Path) -> None:
    """A previous heat-pump page must not leak into an incomplete cycle."""
    api = client(tmp_path)
    pages = iter(
        [
            '<div class="col-3"></div>' * 2
            + '<div class="col-3"><div class="nav-link browseobj">'
            + "<h5>Vorlauftemperatur</h5>37</div></div>",
            "<html>header only</html>",
        ]
    )

    def serve(_request: Request) -> Response:
        return Response(200, text=next(pages))

    async with AsyncClient(
        base_url="http://example.invalid", transport=MockTransport(serve)
    ) as http:
        api._client = http
        result = await api.update_all(["heat_pump"])
        assert result["heat_pump"]["flow_temperature"] == "37"
        assert api.requests_sent == 1
        with pytest.raises(WeishauptWebifError):
            await api.update_all(["heat_pump"])
        assert api.get_value("heat_pump", "flow_temperature") is None


@pytest.mark.parametrize("direct", [True, False])
async def test_seven_redirects_each_poll(tmp_path: Path, direct: bool) -> None:
    """Both the WSB direct path and the generic path stop before send eight."""
    sent = []

    def redirect(request: Request) -> Response:
        sent.append(request.method)
        return Response(302, headers={"Location": "/again"})

    api = (
        WsbWebifConnection(
            "example.invalid",
            "fixture",
            "fixture",
            normalized=True,
            request_delay=0,
            cooldown_delay=0,
            wait_on_cooldown=False,
            storage_path=tmp_path,
        )
        if direct
        else client(tmp_path)
    )
    for poll in (1, 2):
        async with AsyncClient(
            base_url="http://example.invalid",
            transport=MockTransport(redirect),
            follow_redirects=True,
        ) as http:
            api._client = http
            if isinstance(api, WsbWebifConnection):
                api.begin_poll()
                with pytest.raises(WeishauptWebifError):
                    await api._request("GET", "/settings_export.html")
            else:
                with pytest.raises(WeishauptWebifError):
                    await api.update_all(["heat_pump"])
        assert len(sent) == 7 * poll
        assert api.requests_sent == 7


async def test_cooldown_does_not_wait_under_controller_lock(tmp_path: Path) -> None:
    """A client cooldown should immediately yield the controller to Modbus."""
    api = client(tmp_path)
    api._cooldown_until = float("inf")
    async with asyncio.timeout(1):
        with pytest.raises(CooldownActiveError):
            await api._request("GET", "/settings_export.html")
    assert api.requests_sent == 0
