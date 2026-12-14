"""Small stdlib-only Monid API client used by the Blender host tools.

The add-on never ships or stores a key. Users provide MONID_API_KEY in the
environment before starting Blender; tests inject a fake transport.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

MONID_BASE_URL = "https://api.monid.ai"
TRIPO_TEXT_ENDPOINT = "/text-to-model/h-series"


class MonidError(RuntimeError):
    """Base class for user-actionable Monid failures."""


class MonidConfigError(MonidError):
    pass


class MonidAPIError(MonidError):
    pass


Transport = Callable[[str, str, dict[str, Any] | None, str, float], tuple[int, dict[str, Any]]]


def urllib_transport(method: str, url: str, payload: dict[str, Any] | None, api_key: str, timeout: float) -> tuple[int, dict[str, Any]]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"message": raw or str(exc)}
        return exc.code, data
    except urllib.error.URLError as exc:
        raise MonidAPIError(f"Could not reach Monid: {exc.reason}") from exc


def _message(data: dict[str, Any], fallback: str) -> str:
    return str(data.get("message") or data.get("error") or data.get("errorMessage") or fallback)


def _raise_for_envelope(status: int, data: dict[str, Any]) -> None:
    provider_status = int((data.get("providerResponse") or {}).get("httpStatus") or 0)
    if status == 429 or provider_status == 429:
        raise MonidAPIError("Monid’s rate limit was reached. Try again later.")
    if status == 402 or data.get("status") == "BLOCKED" or data.get("errorCode") == "MAX_COST_EXCEEDED":
        raise MonidAPIError("Check your Monid credit balance, workspace budget and per-call limit.")
    if status == 404 or provider_status == 404:
        raise MonidAPIError("Monid could not find or run that endpoint.")
    if status >= 400:
        raise MonidAPIError(_message(data, f"Monid request failed with HTTP {status}."))
    if provider_status >= 400:
        raise MonidAPIError(_message((data.get("providerResponse") or {}).get("error") or data, f"Tripo returned HTTP {provider_status}."))


def run_endpoint(
    provider: str,
    endpoint: str,
    input_data: dict[str, Any],
    *,
    api_key: str | None = None,
    max_cost: float | None = None,
    timeout: float = 30.0,
    poll_interval: float = 5.0,
    max_wait: float = 600.0,
    transport: Transport = urllib_transport,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one Monid endpoint and return the terminal run envelope.

    Monid returns 200 for synchronous providers and 202 plus a run id for async
    providers. This helper normalizes both paths to the final run object.
    """
    key = api_key or os.environ.get("MONID_API_KEY", "").strip()
    if not key:
        raise MonidConfigError("Set MONID_API_KEY before starting Blender, or use the cached sample asset.")

    payload: dict[str, Any] = {"provider": provider, "endpoint": endpoint, "input": input_data}
    if max_cost is not None:
        payload["maxCost"] = max_cost
    status, data = transport("POST", MONID_BASE_URL + "/v1/run", payload, key, timeout)
    _raise_for_envelope(status, data)

    deadline = time.monotonic() + max_wait
    while str(data.get("status") or "").upper() in {"", "READY", "RUNNING", "PENDING"} or status == 202:
        run_id = str(data.get("runId") or data.get("id") or "")
        if not run_id:
            raise MonidAPIError("Monid accepted the run but did not return a run id.")
        if time.monotonic() >= deadline:
            raise MonidAPIError("Monid generation timed out before the model was ready.")
        sleeper(poll_interval)
        status, data = transport("GET", f"{MONID_BASE_URL}/v1/runs/{run_id}", None, key, timeout)
        _raise_for_envelope(status, data)

    run_status = str(data.get("status") or "").upper()
    if run_status == "FAILED":
        raise MonidAPIError(_message(data, "Monid generation failed."))
    if run_status != "COMPLETED":
        raise MonidAPIError(f"Monid generation ended in an unexpected state: {run_status or 'unknown'}.")
    _raise_for_envelope(status, data)
    return data


def generate_tripo_text_model(
    prompt: str,
    *,
    texture_quality: str = "standard",
    face_limit: int = 50_000,
    api_key: str | None = None,
    max_cost: float = 0.30,
    **kwargs: Any,
) -> dict[str, Any]:
    input_data = {
        "prompt": prompt,
        "model": "v3.1-20260211",
        "texture": True,
        "pbr": True,
        "texture_quality": texture_quality,
        "geometry_quality": "standard",
        "face_limit": face_limit,
    }
    return run_endpoint("tripo", TRIPO_TEXT_ENDPOINT, input_data, api_key=api_key, max_cost=max_cost, **kwargs)


def _micro_or_decimal(value: Any) -> float | None:
    if not isinstance(value, dict):
        return None
    amount = value.get("value")
    if amount is None and isinstance(value.get("amount"), dict):
        amount = value["amount"].get("value")
    try:
        number = float(amount)
    except (TypeError, ValueError):
        return None
    if value.get("unit") == "MICRO_DOLLAR":
        return number / 1_000_000
    return number


def monid_cost(run: dict[str, Any]) -> float | None:
    billing = run.get("billing") or {}
    for value in (
        run.get("cost"),
        billing.get("actualCost"),
        billing.get("reportedCost"),
        billing.get("calculatedCost"),
    ):
        cost = _micro_or_decimal(value)
        if cost is not None:
            return cost
    return None


def generated_asset_payload(run: dict[str, Any]) -> dict[str, Any]:
    output = run.get("output") or {}
    if not isinstance(output, dict):
        raise MonidAPIError("Tripo completed without a model output object.")
    model_url = output.get("model_url") or output.get("modelUrl") or output.get("glb")
    if not model_url and isinstance(output.get("model_urls"), dict):
        urls = output["model_urls"]
        model_url = urls.get("glb") or urls.get("gltf") or urls.get("fbx")
    if not model_url:
        raise MonidAPIError("Tripo completed without a downloadable model URL.")
    return {
        "modelUrl": str(model_url),
        "thumbnailUrl": output.get("rendered_image_url") or output.get("thumbnail_url") or output.get("thumbnailUrl"),
        "providerOutput": output,
        "runId": run.get("runId") or run.get("id"),
        "cost": monid_cost(run),
        "provider": run.get("provider") or "tripo",
        "endpoint": run.get("endpoint") or TRIPO_TEXT_ENDPOINT,
    }


def download_file(url: str, destination: Path, *, timeout: float = 60.0, max_bytes: int = 250 * 1024 * 1024) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "openui-blender/0.2"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, destination.open("wb") as output:
            remaining = max_bytes
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                remaining -= len(chunk)
                if remaining < 0:
                    destination.unlink(missing_ok=True)
                    raise MonidAPIError("The generated model is larger than the 250 MB safety limit.")
                output.write(chunk)
    except urllib.error.URLError as exc:
        raise MonidAPIError(f"Could not download the generated model: {exc.reason}") from exc
    return destination
