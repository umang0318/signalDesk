"""HTTP client for a running agent process (standard library only). Any caller can use
it; it speaks only the contract models.

    client = AgentClient("http://127.0.0.1:5051")
    job = client.submit(PredictionInput(...))
    job = client.wait(job.id)          # or poll client.get(job.id)
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from pydantic import BaseModel, TypeAdapter, ValidationError

from .contract import AgentHealth, PredictionInput, PredictionJob


class AgentUnavailable(RuntimeError):
    """The agent process isn't reachable or answered with an error."""


class AgentClient:
    def __init__(self, base_url: str = "http://127.0.0.1:5051", timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: BaseModel | None = None) -> bytes:
        data = body.model_dump_json().encode() if body is not None else None
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("error") or str(exc)
            except (ValueError, AttributeError):
                message = str(exc)
            raise AgentUnavailable(message) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise AgentUnavailable(
                f"The prediction agent isn't running at {self.base_url} "
                "(start it with `uv run prediction-agent serve`)"
            ) from exc

    def _parse(self, model, raw: bytes):
        try:
            if isinstance(model, TypeAdapter):
                return model.validate_json(raw)
            return model.model_validate_json(raw)
        except ValidationError as exc:
            raise AgentUnavailable(f"The agent's reply didn't match the contract: {exc}") from exc

    def health(self) -> AgentHealth:
        return self._parse(AgentHealth, self._request("GET", "/health"))

    def submit(self, data: PredictionInput) -> PredictionJob:
        return self._parse(PredictionJob, self._request("POST", "/v1/predictions", data))

    def get(self, job_id: str) -> PredictionJob:
        return self._parse(PredictionJob, self._request("GET", f"/v1/predictions/{job_id}"))

    def recent(self, limit: int = 20) -> list[PredictionJob]:
        raw = self._request("GET", f"/v1/predictions?limit={int(limit)}")
        return self._parse(TypeAdapter(list[PredictionJob]), raw)

    def wait(self, job_id: str, timeout: float = 900, every: float = 2.0) -> PredictionJob:
        deadline = time.monotonic() + timeout
        while True:
            job = self.get(job_id)
            if job.finished or time.monotonic() > deadline:
                return job
            time.sleep(every)
