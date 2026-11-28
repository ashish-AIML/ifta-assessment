"""Lineage helpers: content hashes, deterministic record IDs and an append-only event log.

Every curated record carries:
  source_file, source_sha256, source_ref   -> which document and where inside it
  extraction_id                            -> which raw extraction output (bronze JSON)
  run_id, pipeline_version                 -> which run / code version produced it
and every transformation step appends a row to ``lineage_events``.
"""
from __future__ import annotations
import hashlib, json, uuid, datetime as dt
from dataclasses import dataclass, field, asdict

from . import __version__


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def record_id(*parts) -> str:
    """Deterministic ID: re-running the pipeline on the same evidence gives the same IDs."""
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class LineageLog:
    run_id: str = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6])
    events: list = field(default_factory=list)

    def add(self, step: str, record_id: str | None, inputs, outputs, detail: dict | None = None):
        self.events.append({
            "run_id": self.run_id, "pipeline_version": __version__, "ts_utc": now_utc(),
            "step": step, "record_id": record_id,
            "inputs": json.dumps(inputs, default=str), "outputs": json.dumps(outputs, default=str),
            "detail": json.dumps(detail or {}, default=str),
        })
