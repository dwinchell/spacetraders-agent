import httpx
import pytest
import respx

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.client import HttpTransport
from spacetraders_agent.api.errors import TransportError
from spacetraders_agent.sched.task import Priority


@respx.mock
async def test_sends_auth_and_body_to_the_right_url():
    route = respx.post("https://api.spacetraders.io/v2/my/ships/AGENT-1/navigate").mock(
        return_value=httpx.Response(200, json={"data": {"nav": {}, "fuel": {}}})
    )
    transport = HttpTransport("tok")
    resp = await transport.send(endpoints.navigate("AGENT-1", "X1-AB12-B6", Priority.REVENUE))
    await transport.aclose()
    assert resp.status == 200
    assert resp.data == {"nav": {}, "fuel": {}}
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer tok"
    assert request.content == b'{"waypointSymbol":"X1-AB12-B6"}'


@respx.mock
async def test_market_path_uses_the_system_symbol():
    route = respx.get("https://api.spacetraders.io/v2/systems/X1-AB12/waypoints/X1-AB12-B6/market").mock(
        return_value=httpx.Response(200, json={"data": {"symbol": "X1-AB12-B6"}})
    )
    transport = HttpTransport("tok")
    await transport.send(endpoints.get_market("AGENT-1", "X1-AB12-B6", Priority.REVENUE))
    await transport.aclose()
    assert route.called


@respx.mock
async def test_timeouts_become_transport_errors():
    respx.post("https://api.spacetraders.io/v2/my/ships/AGENT-1/orbit").mock(side_effect=httpx.ReadTimeout("slow"))
    transport = HttpTransport("tok")
    with pytest.raises(TransportError):
        await transport.send(endpoints.orbit("AGENT-1", Priority.REVENUE))
    await transport.aclose()


def test_system_of():
    assert endpoints.system_of("X1-AB12-B7") == "X1-AB12"
    with pytest.raises(ValueError):
        endpoints.system_of("nope")
