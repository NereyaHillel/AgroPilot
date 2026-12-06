"""HTTP calls to registry-service and planner-service.

Two kinds of failure:
- What the API itself needs (the farm's plots, whether a farm or plot exists) raises
  UpstreamUnavailable, which answers 503.
- What a tool does (a plan, a registry change) raises ToolError. The graph hands its message
  to the model as the tool's result, so every toolUse gets a toolResult.
"""

from typing import Any

import httpx

from errors import UpstreamUnavailable

REGISTRY = "registry-service"
PLANNER = "planner-service"


class ToolError(Exception):
    """A tool's call failed. The message is safe to show to the model."""


class Upstream:
    def __init__(self, registry_url: str, planner_url: str, timeout_seconds: float) -> None:
        self._registry_url = registry_url
        self._planner_url = planner_url
        self._http = httpx.Client(timeout=timeout_seconds)

    def close(self) -> None:
        self._http.close()

    # ---- for the API: failures are 503 ----

    def farm_plots(self, farm_id: str) -> list[dict[str, Any]]:
        response = self._registry("GET", f"/v1/plots?farm_id={farm_id}")
        return self._ok(response)

    def farm_exists(self, farm_id: str) -> bool:
        response = self._registry("GET", f"/v1/farms/{farm_id}")
        if response.status_code == 404:
            return False
        self._ok(response)
        return True

    def plot(self, plot_id: str) -> dict[str, Any] | None:
        response = self._registry("GET", f"/v1/plots/{plot_id}")
        if response.status_code in (404, 422):  # 422: not a valid plot id
            return None
        return self._ok(response)

    # ---- for the tools: failures are ToolError ----

    def plan(self, plot_id: str, soil_state: str, days: int) -> dict[str, Any]:
        url = f"{self._planner_url}/v1/plots/{plot_id}/plan"
        return self._tool_call(
            PLANNER, "GET", url, params={"soil_state": soil_state, "days": days}
        )

    def patch_plot(self, plot_id: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._registry_url}/v1/plots/{plot_id}"
        return self._tool_call(REGISTRY, "PATCH", url, json=body)

    # ---- plumbing ----

    def _registry(self, method: str, path: str) -> httpx.Response:
        try:
            return self._http.request(method, f"{self._registry_url}{path}")
        except httpx.TimeoutException:
            raise UpstreamUnavailable(REGISTRY, "did not answer in time") from None
        except httpx.HTTPError:
            raise UpstreamUnavailable(REGISTRY, "is unreachable") from None

    @staticmethod
    def _ok(response: httpx.Response) -> Any:
        if response.status_code != 200:
            raise UpstreamUnavailable(REGISTRY, f"answered with status {response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise UpstreamUnavailable(REGISTRY, "returned an unusable response") from None

    def _tool_call(self, service: str, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.TimeoutException:
            raise ToolError(f"{service} did not answer in time") from None
        except httpx.HTTPError:
            raise ToolError(f"{service} is unreachable") from None
        try:
            body = response.json()
        except ValueError:
            raise ToolError(f"{service} answered with status {response.status_code}") from None
        if response.status_code != 200:
            detail = body.get("detail") if isinstance(body, dict) else None
            raise ToolError(f"{service} refused: {detail or response.status_code}")
        return body
