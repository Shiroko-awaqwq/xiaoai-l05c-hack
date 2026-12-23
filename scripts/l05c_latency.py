"""Low-overhead request latency tracing for the hybrid voice assistant.

All durations use time.monotonic() and are reported as P50/P95 in milliseconds.
The tracker is intentionally dependency-free so it can be used by the main
assistant and by unit tests without installing extra packages.
"""
from __future__ import annotations

import collections
import json
import math
import os
import statistics
import time
import uuid
from pathlib import Path

STAGES = (
    "audio_received",
    "vad_started",
    "vad_finished",
    "asr_started",
    "asr_finished",
    "intent_finished",
    "llm_started",
    "first_token_received",
    "first_sentence_ready",
    "tts_started",
    "first_audio_ready",
    "playback_started",
    "playback_finished",
)

METRIC_KEYS = (
    "vad_latency_ms",
    "asr_latency_ms",
    "intent_latency_ms",
    "llm_first_token_ms",
    "tts_first_audio_ms",
    "first_playback_latency_ms",
    "total_reply_ms",
)


def percentile(values, p):
    """Nearest-rank percentile; returns None for an empty sequence."""
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return round(vals[0], 1)
    rank = max(1, min(len(vals), int(math.ceil((float(p) / 100.0) * len(vals)))))
    return round(vals[rank - 1], 1)


def summarize(records):
    """Build P50/P95/min/max for each metric present in records."""
    out = {}
    for key in METRIC_KEYS:
        vals = [r.get(key) for r in records if isinstance(r, dict) and r.get(key) is not None]
        if not vals:
            continue
        out[key] = {
            "count": len(vals),
            "p50": percentile(vals, 50),
            "p95": percentile(vals, 95),
            "min": round(min(vals), 1),
            "max": round(max(vals), 1),
            "mean": round(statistics.fmean(vals), 1),
        }
    return out


class RequestTrace:
    """One voice request.  Call mark() as the pipeline crosses each stage."""

    def __init__(self, tracker, source="", text=""):
        self.tracker = tracker
        self.request_id = uuid.uuid4().hex[:12]
        self.source = source or "unknown"
        self.text_preview = (text or "")[:60]
        self.t0 = time.monotonic()
        self.stages = {}
        self.metrics = {}
        self.status = "in_progress"
        self.finished = False

    def mark(self, stage):
        self.stages[stage] = time.monotonic()
        return self

    def record_metric(self, name, value):
        try:
            self.metrics[name] = round(float(value), 1)
        except (TypeError, ValueError):
            pass
        return self

    def stage_ms(self, stage):
        ts = self.stages.get(stage)
        return None if ts is None else (ts - self.t0) * 1000.0

    def _diff_ms(self, start, end):
        a = self.stages.get(start)
        b = self.stages.get(end)
        if a is None or b is None:
            return None
        return max(0.0, (b - a) * 1000.0)

    def finish(self, status="ok", extra=None):
        if self.finished:
            return None
        self.finished = True
        self.status = status or "ok"
        end = time.monotonic()
        stages_rel = {
            stage: round((ts - self.t0) * 1000.0, 1)
            for stage, ts in self.stages.items()
            if ts >= self.t0
        }
        record = {
            "request_id": self.request_id,
            "source": self.source,
            "status": self.status,
            "text_preview": self.text_preview,
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "stages_ms": stages_rel,
            "vad_latency_ms": self.metrics.get("vad_latency_ms"),
            "asr_latency_ms": self.metrics.get("asr_latency_ms"),
            "intent_latency_ms": self.metrics.get("intent_latency_ms"),
            "llm_first_token_ms": self._diff_ms("llm_started", "first_token_received"),
            "tts_first_audio_ms": self._diff_ms("tts_started", "first_audio_ready"),
            "first_playback_latency_ms": None,
            "total_reply_ms": None,
        }
        if "first_token_received" not in self.stages and self.metrics.get("llm_first_token_ms") is not None:
            record["llm_first_token_ms"] = self.metrics["llm_first_token_ms"]
        if "intent_finished" in self.stages:
            record["intent_latency_ms"] = self._diff_ms("asr_finished", "intent_finished")
        audio_ts = self.stages.get("audio_received")
        playback_ts = self.stages.get("first_audio_ready") or self.stages.get("playback_started")
        pre_audio_ms = (record.get("vad_latency_ms") or 0.0) + (record.get("asr_latency_ms") or 0.0)
        if audio_ts is not None and playback_ts is not None:
            record["first_playback_latency_ms"] = round(
                (playback_ts - audio_ts) * 1000.0 + pre_audio_ms, 1)
        finish_ts = self.stages.get("playback_finished") or end
        if audio_ts is not None:
            record["total_reply_ms"] = round(
                (finish_ts - audio_ts) * 1000.0 + pre_audio_ms, 1)
        if extra:
            record.update(extra)
        self.tracker.record(record)
        return record


class LatencyTracker:
    """Collect per-request traces, emit JSON log lines and P50/P95 summaries."""

    def __init__(self, cfg=None, logger=None, file_path=None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.logger = logger
        self.file_path = Path(file_path).resolve() if file_path else None
        self.max_samples = max(20, int(cfg.get("max_samples", 500)))
        self.summary_every = max(1, int(cfg.get("summary_every", 10)))
        self.samples = collections.deque(maxlen=self.max_samples)
        self.total = 0

    def start(self, source="", text=""):
        return RequestTrace(self, source=source, text=text)

    def record(self, record):
        self.total += 1
        self.samples.append(record)
        if not self.enabled:
            return None
        if self.logger:
            # Keep the line compact and single-line so logs are easy to grep.
            self.logger("[latency] " + json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        if self.total % self.summary_every == 0:
            self.emit_summary(self.logger)
        return record

    def summary(self):
        return summarize(self.samples)

    def emit_summary(self, logger=None):
        data = {
            "requests": self.total,
            "window": len(self.samples),
            "metrics": self.summary(),
        }
        if logger:
            logger("[latency-summary] " + json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        self.write_report(data)
        return data

    def write_report(self, data=None):
        if not self.file_path:
            return None
        data = data or {
            "requests": self.total,
            "window": len(self.samples),
            "metrics": self.summary(),
        }
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = str(self.file_path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.file_path)
        except OSError:
            return None
        return data


def load_report(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
