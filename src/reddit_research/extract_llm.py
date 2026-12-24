"""Optional Stage-B structured extractor for local open-weights LLMs (e.g., Qwen on Ollama/vLLM/Magnitude).

Key design guarantees:
1. STRICT £0 SPEND GUARDRAIL: By default, refuses any endpoint outside localhost
   (`127.0.0.1`, `localhost`, `::1`) or private LAN IPs (`10.x`, `172.16-31.x`,
   `192.168.x`, e.g., a home Proxmox server). It will NEVER silently hit a paid
   cloud API.
2. TWO-STAGE PRE-FILTER: Only sends messages that already matched a tracked
   product in Stage A (and optionally only those with a dose or symptom hint),
   cutting local GPU runtime by 3x-5x.
3. RESUMABLE CHECKPOINTING: Saves every validated extraction into DuckDB's
   `llm_extractions` table keyed by `(message_id, subreddit, model_name)`. Stop
   and restart anytime without repeating work.
4. SEPARATES INDICATIONS FROM SIDE EFFECTS: Explicitly asks the model to put
   pre-existing conditions taken *for* a product into `indications`, and ONLY
   adverse effects *caused by* the product into `side_effects`.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from .config import Settings
from .extract_rules import (
    convert_dose_unit,
    load_product_catalog,
    load_symptom_patterns,
    match_products_with_spans,
    match_symptoms,
)
from .fetch import _emit_progress_dots, _flush_dots_newline
from .store import connect_db

DEFAULT_LOCAL_ENDPOINT = "http://127.0.0.1:11434/v1/chat/completions"
DEFAULT_QWEN_MODEL = "qwen2.5:14b"
MAGNITUDE_ENDPOINT = "http://127.0.0.1:10100/inference/v1/chat/completions"
MAGNITUDE_DEFAULT_MODEL = "magnitude-qwen4-35b-a3b"
# Magnitude IDs for models on this machine. Any other ID may belong to a remote provider.
MAGNITUDE_LOCAL_PREFIXES = ("local:", "hf:")

DEFAULT_WORKERS = 1
# Benchmarked with Qwen4 35B-A3B on a 16 GB RX 9070 XT: 4 was fastest, 8 was slower than 1-4
MAGNITUDE_DEFAULT_WORKERS = 4
DEFAULT_DOT_EVERY = 25
DOTS_PER_STATUS_LINE = 10

REQUEST_TIMEOUT_SECONDS = 120
# The first request also waits for the model to load (~4 min seen for a 35B model on Magnitude)
FIRST_REQUEST_TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class ModelPreset:
    alias: str
    ollama_tag: str
    architecture: str
    memory_note: str
    est_seconds_per_msg: float
    supports_thinking_toggle: bool
    notes: str


LOCAL_MODEL_PRESETS: dict[str, ModelPreset] = {
    "qwen4-35b-a3b": ModelPreset(
        alias="qwen4-35b-a3b",
        ollama_tag="qwen4:35b-a3b",
        architecture="MoE 35B total / 3B active",
        memory_note="~21-22 GB active (36 GB download incl. disk n-gram table); spills cleanly into 64 GB RAM on 16 GB GPU",
        est_seconds_per_msg=3.5,
        supports_thinking_toggle=True,
        notes="Flagship Dec 2026 Qwen4 MoE (requires Ollama >= 0.40.21); think=false default keeps JSON extraction fast",
    ),
    "qwen3.6-35b-a3b": ModelPreset(
        alias="qwen3.6-35b-a3b",
        ollama_tag="qwen3.6:35b-a3b",
        architecture="MoE 35B total / 3B active",
        memory_note="~20-22 GB Q4_K_M; partial expert offload to 64 GB RAM stays brisk (~25-40 tok/s) on 16 GB GPU",
        est_seconds_per_msg=3.0,
        supports_thinking_toggle=True,
        notes="Strong agent/JSON MoE; think=false default avoids long reasoning chains",
    ),
    "qwen3.5-35b-a3b": ModelPreset(
        alias="qwen3.5-35b-a3b",
        ollama_tag="qwen3.5:35b-a3b",
        architecture="MoE 35B total / 3B active",
        memory_note="~20-22 GB Q4_K_M (or Q3_K_M ~16-17 GB); runs well on 16 GB VRAM + 64 GB RAM",
        est_seconds_per_msg=3.0,
        supports_thinking_toggle=True,
        notes="Widely deployed Qwen3.5 MoE; think=false default keeps extraction fast",
    ),
    "qwen2.5-14b": ModelPreset(
        alias="qwen2.5-14b",
        ollama_tag="qwen2.5:14b",
        architecture="Dense 14B",
        memory_note="~9.5-11 GB Q4_K_M (fits 100% inside 16 GB VRAM)",
        est_seconds_per_msg=3.0,
        supports_thinking_toggle=False,
        notes="Zero CPU offload on 16 GB GPU; rock-solid overnight default",
    ),
    "qwen2.5-7b": ModelPreset(
        alias="qwen2.5-7b",
        ollama_tag="qwen2.5:7b",
        architecture="Dense 7B",
        memory_note="~5-6 GB Q4_K_M (fits 100% inside 16 GB VRAM)",
        est_seconds_per_msg=1.5,
        supports_thinking_toggle=False,
        notes="Fastest full-GPU throughput for huge 50k+ candidate archives",
    ),
}

# Shorthand aliases users commonly type
_MODEL_SHORTHANDS: dict[str, str] = {
    "qwen35ba3b": "qwen4-35b-a3b",
    "qwen-35b-a3b": "qwen4-35b-a3b",
    "35b-a3b": "qwen4-35b-a3b",
    "35ba3b": "qwen4-35b-a3b",
}

# Short names for exact Magnitude model IDs (listed at /inference/v1/models)
_MAGNITUDE_ALIASES: dict[str, str] = {
    MAGNITUDE_DEFAULT_MODEL: "local:qwen4-35b-a3b-q4_k_s:851508cbdd89",
}


def resolve_model_name(model_or_alias: str) -> str:
    """Resolve a friendly preset name (e.g. 'qwen4-35b-a3b' or '35ba3b') to its Ollama tag or Magnitude ID."""
    key = model_or_alias.strip().lower()
    if key in _MAGNITUDE_ALIASES:
        return _MAGNITUDE_ALIASES[key]
    if key in _MODEL_SHORTHANDS:
        key = _MODEL_SHORTHANDS[key]
    if key in LOCAL_MODEL_PRESETS:
        return LOCAL_MODEL_PRESETS[key].ollama_tag
    return model_or_alias.strip()


def get_model_preset(model_or_alias: str) -> ModelPreset | None:
    """Look up preset metadata by alias or resolved Ollama tag."""
    resolved = resolve_model_name(model_or_alias).lower()
    for preset in LOCAL_MODEL_PRESETS.values():
        if preset.alias == resolved or preset.ollama_tag.lower() == resolved:
            return preset
    return None


def format_model_presets() -> str:
    """Format a plain-English table of built-in local Qwen presets for CLI output."""
    lines = [
        "=== Built-In Local Qwen Model Presets (£0 on Your 16 GB VRAM / 64 GB RAM Machine) ===",
        "(You can pass either the preset alias OR any raw Ollama tag to --model)\n",
    ]
    for p in LOCAL_MODEL_PRESETS.values():
        lines.append(f"  {p.alias:16s} -> ollama pull {p.ollama_tag}")
        lines.append(f"    Arch:   {p.architecture} (~{p.est_seconds_per_msg:.1f}s/msg est.)")
        lines.append(f"    Memory: {p.memory_note}")
        lines.append(f"    Notes:  {p.notes}\n")
    lines.append("=== Magnitude Models (use with --engine magnitude) ===")
    for alias, model_id in _MAGNITUDE_ALIASES.items():
        lines.append(f"  {alias} -> {model_id}")
    return "\n".join(lines)


class LLMMention(BaseModel):
    product_raw: str = Field(..., description="Product/peptide/supplement name as written")
    experience_type: Literal["first_hand", "second_hand", "question", "general"] = "general"
    dose_value: float | None = Field(default=None, description="Numeric dose taken (null for vial sizes/labs)")
    dose_unit: Literal["mg", "mcg", "g", "iu", "ml"] | None = None
    route: Literal["subq", "im", "oral", "sublingual", "nasal", "topical", "iv"] | None = None
    schedule: str | None = Field(default=None, description="e.g., weekly, twice_weekly, daily, split_dose, cycled")
    indications: list[str] = Field(
        default_factory=list,
        description="Pre-existing conditions/goals the user took this product FOR (NOT side effects)",
    )
    side_effects: list[str] = Field(
        default_factory=list,
        description="ONLY unwanted adverse symptoms caused BY taking this product",
    )
    benefits: list[str] = Field(default_factory=list, description="Positive effects experienced")
    evidence_quote: str = Field(default="", description="Short verbatim quote supporting extraction")


class LLMExtractionPayload(BaseModel):
    mentions: list[LLMMention] = Field(default_factory=list)


@dataclass
class LLMRunSummary:
    subreddit: str
    model_name: str
    candidate_messages: int
    already_cached: int
    processed_now: int
    failed_count: int
    elapsed_seconds: float


@dataclass
class LLMApplySummary:
    subreddit: str
    model_name: str
    extractions_read: int
    dose_events_written: int
    symptom_mentions_written: int


SYSTEM_PROMPT = """You are a meticulous pharmacovigilance data extractor analysing biohacking Reddit messages.
Return ONLY valid JSON matching this exact schema (no markdown fences, no commentary):
{
  "mentions": [
    {
      "product_raw": "string",
      "experience_type": "first_hand" | "second_hand" | "question" | "general",
      "dose_value": number or null,
      "dose_unit": "mg" | "mcg" | "g" | "iu" | "ml" | null,
      "route": "subq" | "im" | "oral" | "sublingual" | "nasal" | "topical" | "iv" | null,
      "schedule": "weekly" | "twice_weekly" | "3x_weekly" | "daily" | "twice_daily" | "split_dose" | "every_other_day" | "5_on_2_off" | "cycled" | "titrating" | null,
      "indications": ["string"],
      "side_effects": ["string"],
      "benefits": ["string"],
      "evidence_quote": "short verbatim quote"
    }
  ]
}

CRITICAL RULES:
1. NEVER put vial sizes ("10mg vial"), reconstitution volumes ("2ml bac water"), food weights ("400g chicken"), or bloodwork labs ("LDL 110 mg/dL") into dose_value. Set dose_value to null if no actual taken dose is stated.
2. NEVER put pre-existing conditions a user took the product FOR (e.g. taking Selank FOR anxiety, taking GHK-Cu FOR hair loss) into side_effects. Put those in `indications` instead!
3. Put a symptom in `side_effects` ONLY if the message indicates the product CAUSED or worsened that unwanted symptom (and it was NOT negated like "no nausea").
4. If the comment refers to "it" or "this", use the Parent Context to identify the product.
5. If no tracked supplement, peptide, hormone, or biohacking protocol is discussed, return {"mentions": []}.
"""


def _is_local_or_private_ip(addr: str) -> bool:
    """Return True only for loopback or private LAN IPs (excluding unspecified/multicast)."""
    cleaned = addr.split("%", 1)[0]  # Strip optional IPv6 scope ID (e.g. fe80::1%eth0)
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return (ip.is_loopback or ip.is_private) and not ip.is_unspecified and not ip.is_multicast


def is_local_or_lan_url(url: str) -> bool:
    """Return True only if URL resolves strictly to localhost or private LAN IPs.

    Hostnames (including `*.local` / `*.lan`) are resolved via `socket.getaddrinfo`
    and EVERY returned IP must be loopback or RFC-1918/private. Unresolvable hosts
    fail closed (return False) so the £0 external spend guardrail cannot be bypassed
    via public DNS or rebinding.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return _is_local_or_private_ip(host)
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, parsed.port or 80, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    resolved_ips = [str(info[4][0]) for info in infos if info[4]]
    return bool(resolved_ips) and all(_is_local_or_private_ip(ip) for ip in resolved_ips)


def _is_magnitude_model(resolved_model: str) -> bool:
    return resolved_model.lower().startswith(MAGNITUDE_LOCAL_PREFIXES)


def _check_spend_guardrail(endpoint: str, resolved_model: str, *, allow_remote: bool) -> None:
    """Refuse any endpoint or Magnitude model that could leave this machine/LAN."""
    if allow_remote:
        return
    if not is_local_or_lan_url(endpoint):
        raise ValueError(
            f"Refusing non-local LLM endpoint {endpoint!r} under £0 external spend policy. "
            "Use a localhost/LAN Ollama, vLLM or Magnitude server, or pass --allow-remote only with explicit approval."
        )
    # Magnitude can be configured with paid remote providers, which a localhost URL check cannot see.
    is_magnitude_endpoint = urllib.parse.urlparse(endpoint).path.startswith("/inference/")
    if is_magnitude_endpoint and not _is_magnitude_model(resolved_model):
        raise ValueError(
            f"Refusing Magnitude model {resolved_model!r} under £0 external spend policy. "
            "Only IDs starting 'local:' or 'hf:' are known to run on your own hardware."
        )


def _strict_payload_schema() -> dict[str, Any]:
    """JSON Schema for the payload with every field required, so the model cannot skip any."""
    schema = LLMExtractionPayload.model_json_schema()
    for obj in (schema, *schema.get("$defs", {}).values()):
        obj["required"] = list(obj["properties"])
        obj["additionalProperties"] = False
    return schema


def _strip_json_fences(raw_text: str) -> str:
    """Clean accidental markdown fences or <think>...</think> blocks from local models."""
    text = raw_text.strip()
    # Strip Qwen3/3.5/3.6/4 reasoning tags if thinking mode was left on
    if "</think>" in text:
        text = text.split("</think>", 1)[-1].strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


# Reddit's own limit for a post is 40,000 characters, so whole messages are sent.
MAX_MESSAGE_CHARS = 40_000
MAX_PARENT_CHARS = 450


def build_llm_request_body(
    message_text: str,
    context_text: str,
    *,
    model_name: str = DEFAULT_QWEN_MODEL,
    think: bool = False,
) -> dict[str, Any]:
    """Construct the OpenAI-compatible JSON body for Ollama/vLLM/Magnitude local extraction."""
    resolved = resolve_model_name(model_name)
    user_prompt = (
        f"Parent Context (for resolving 'it'/'this' only):\n{context_text[:MAX_PARENT_CHARS] if context_text else '(none)'}\n\n"
        f"Message to extract from:\n{message_text[:MAX_MESSAGE_CHARS]}"
    )

    body: dict[str, Any] = {
        "model": resolved,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
    }
    if _is_magnitude_model(resolved):
        # Magnitude silently ignores Ollama's `think` and reasons by default, so always be explicit.
        body["enable_thinking"] = think
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "llm_extraction", "strict": True, "schema": _strict_payload_schema()},
        }
        return body

    # For Qwen3/3.5/3.6/4 thinking models (like 35B-A3B), pass think=False by default
    # so extraction stays fast instead of emitting long chain-of-thought reasoning.
    preset = get_model_preset(resolved)
    is_thinking_family = (preset and preset.supports_thinking_toggle) or any(
        resolved.lower().startswith(p) for p in ("qwen3", "qwen4")
    )
    if is_thinking_family and not think:
        body["think"] = False
    return body


def call_local_llm(
    message_text: str,
    context_text: str,
    *,
    endpoint: str = DEFAULT_LOCAL_ENDPOINT,
    model_name: str = DEFAULT_QWEN_MODEL,
    timeout_seconds: int = REQUEST_TIMEOUT_SECONDS,
    think: bool = False,
    allow_remote: bool = False,
) -> LLMExtractionPayload:
    """Send a single message + short parent context to a local OpenAI-compatible LLM."""
    _check_spend_guardrail(endpoint, resolve_model_name(model_name), allow_remote=allow_remote)

    body = build_llm_request_body(message_text, context_text, model_name=model_name, think=think)

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    content = data["choices"][0]["message"]["content"]
    cleaned = _strip_json_fences(content)
    parsed = json.loads(cleaned)
    return LLMExtractionPayload.model_validate(parsed)


def get_candidate_messages(
    subreddit: str,
    settings: Settings,
    *,
    model_name: str,
    symptoms_or_doses_only: bool = True,
    max_stack_size: int = 5,
    limit: int | None = None,
) -> tuple[int, int, list[tuple[str, str, str]]]:
    """Select Stage-A pre-filtered messages not yet processed by `model_name`.

    Note on selection bias (Issue #21): Stage-B LLM extraction only inspects
    messages already matched by Stage-A rules (`product_mentions`, and by
    default those with a Stage-A symptom or dose hit). Downstream recall is
    therefore conditional on Stage-A rule recall; pass
    `symptoms_or_doses_only=False` to widen coverage to all product messages.

    Returns (total_candidates, already_cached, pending_rows[(message_id, text, context_text)]).
    """
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    conn = connect_db(settings)
    try:
        if symptoms_or_doses_only:
            filter_sql = """
                AND (
                    pm.message_id IN (SELECT message_id FROM symptom_mentions WHERE subreddit = ?)
                    OR pm.message_id IN (SELECT message_id FROM dose_events WHERE subreddit = ?)
                )
            """
            params_base: list[Any] = [sub_clean, max_stack_size, sub_clean, sub_clean]
        else:
            filter_sql = ""
            params_base = [sub_clean, max_stack_size]

        total_candidates = conn.execute(
            f"""
            SELECT count(DISTINCT pm.message_id)
            FROM product_mentions pm
            WHERE pm.subreddit = ? AND pm.stack_size <= ? {filter_sql}
            """,
            params_base,
        ).fetchone()[0]

        already_cached = conn.execute(
            f"""
            SELECT count(DISTINCT pm.message_id)
            FROM product_mentions pm
            JOIN llm_extractions le
                ON le.message_id = pm.message_id
                AND le.subreddit = pm.subreddit
                AND le.model_name = ?
            WHERE pm.subreddit = ? AND pm.stack_size <= ? {filter_sql}
            """,
            [model_name, *params_base],
        ).fetchone()[0]

        limit_sql = f"LIMIT {int(limit)}" if limit is not None else ""
        pending = conn.execute(
            f"""
            SELECT DISTINCT m.message_id, m.text, m.context_text
            FROM messages_with_context m
            JOIN product_mentions pm
                ON pm.message_id = m.message_id AND pm.subreddit = m.subreddit
            LEFT JOIN llm_extractions le
                ON le.message_id = m.message_id
                AND le.subreddit = m.subreddit
                AND le.model_name = ?
            WHERE pm.subreddit = ?
              AND pm.stack_size <= ?
              AND le.message_id IS NULL
              {filter_sql}
            ORDER BY m.created_utc DESC
            {limit_sql}
            """,
            [model_name, *params_base],
        ).fetchall()
    finally:
        conn.close()

    return int(total_candidates), int(already_cached), [(r[0], r[1], r[2]) for r in pending]


def _format_status_line(done: int, total: int, failed: int, elapsed_seconds: float) -> str:
    per_msg = elapsed_seconds / done
    eta_min = (total - done) * per_msg / 60.0
    return f"    ... {done:,}/{total:,} done, {failed:,} failed, {per_msg:.1f}s/msg, ~{eta_min:,.0f} min left"


def run_local_llm_extraction(
    subreddit: str,
    settings: Settings,
    *,
    endpoint: str = DEFAULT_LOCAL_ENDPOINT,
    model_name: str = DEFAULT_QWEN_MODEL,
    symptoms_or_doses_only: bool = True,
    limit: int | None = None,
    dry_run: bool = False,
    think: bool = False,
    allow_remote: bool = False,
    dot_every: int = DEFAULT_DOT_EVERY,
    workers: int = DEFAULT_WORKERS,
) -> LLMRunSummary:
    """Run resumable local LLM extraction over pre-filtered candidate messages.

    Prints one keepalive dot per `dot_every` messages attempted (including
    failures), and a status line every `DOTS_PER_STATUS_LINE` dots. 0 disables both.

    `workers` requests run at once. The first message always runs alone so the
    model loads before the others start, and only this thread touches DuckDB.
    """
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    resolved_model = resolve_model_name(model_name)
    if not dry_run:
        _check_spend_guardrail(endpoint, resolved_model, allow_remote=allow_remote)

    total_candidates, already_cached, pending = get_candidate_messages(
        sub_clean,
        settings,
        model_name=resolved_model,
        symptoms_or_doses_only=symptoms_or_doses_only,
        limit=limit,
    )
    if dry_run:
        return LLMRunSummary(
            subreddit=sub_clean,
            model_name=resolved_model,
            candidate_messages=total_candidates,
            already_cached=already_cached,
            processed_now=0,
            failed_count=0,
            elapsed_seconds=0.0,
        )

    started = time.monotonic()
    processed = 0
    failed = 0

    def extract(row: tuple[str, str, str], timeout_seconds: int) -> tuple[str, LLMExtractionPayload | None]:
        msg_id, text, context_text = row
        try:
            return msg_id, call_local_llm(
                text,
                context_text,
                endpoint=endpoint,
                model_name=resolved_model,
                timeout_seconds=timeout_seconds,
                think=think,
                allow_remote=allow_remote,
            )
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValidationError, KeyError):
            return msg_id, None

    def results() -> Iterator[tuple[str, LLMExtractionPayload | None]]:
        if pending:
            yield extract(pending[0], FIRST_REQUEST_TIMEOUT_SECONDS)
        futures = [pool.submit(extract, row, REQUEST_TIMEOUT_SECONDS) for row in pending[1:]]
        for future in as_completed(futures):
            yield future.result()

    conn = connect_db(settings)
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        for attempted, (msg_id, payload) in enumerate(results(), 1):
            if payload is None:
                failed += 1
            else:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO llm_extractions
                    (message_id, subreddit, model_name, extracted_json, processed_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [msg_id, sub_clean, resolved_model, payload.model_dump_json(), int(time.time())],
                )
                processed += 1

            if dot_every > 0 and attempted % dot_every == 0:
                _emit_progress_dots(1)
                if attempted % (dot_every * DOTS_PER_STATUS_LINE) == 0:
                    _flush_dots_newline()
                    elapsed = time.monotonic() - started
                    print(_format_status_line(attempted, len(pending), failed, elapsed), flush=True)
    finally:
        # On Ctrl+C, drop queued messages and wait only for those already being processed
        pool.shutdown(wait=True, cancel_futures=True)
        _flush_dots_newline()
        conn.close()

    return LLMRunSummary(
        subreddit=sub_clean,
        model_name=resolved_model,
        candidate_messages=total_candidates,
        already_cached=already_cached,
        processed_now=processed,
        failed_count=failed,
        elapsed_seconds=round(time.monotonic() - started, 2),
    )


def apply_llm_extractions_to_tables(
    subreddit: str,
    settings: Settings,
    *,
    model_name: str = DEFAULT_QWEN_MODEL,
) -> LLMApplySummary:
    """Replace rule-based dose_events & symptom_mentions for LLM-processed messages with Qwen's validated outputs.

    Only maps true `side_effects` (NEVER `indications`), eliminating multi-sentence
    confounding-by-indication while keeping the exact same downstream analytics & dashboard.
    Each symptom/benefit row keeps the `compound` it was attributed to, so other products in
    the same stack are not blamed for it.

    Products the LLM named that the rules missed are added to `product_mentions`
    (`match_source = 'llm'`), otherwise their users' side effects would be counted against
    people who do not use the product.

    Note on provenance (Issue #21): Because processed messages replace rule rows
    in-place, downstream tables can blend Stage-A rule rows and Stage-B LLM rows
    (`attribution` / `matched_alias` prefixed with ``llm:``). Reports and the
    dashboard surface this extraction-source split explicitly.
    """
    sub_clean = subreddit.strip().lower().removeprefix("r/")
    resolved_model = resolve_model_name(model_name)
    product_patterns, meta_map = load_product_catalog(settings.config_dir / "products.yaml", for_llm=True)
    symptom_patterns = load_symptom_patterns(settings.config_dir / "symptoms.yaml", for_llm=True)

    conn = connect_db(settings)
    dose_rows: list[tuple[Any, ...]] = []
    sym_rows: list[tuple[Any, ...]] = []
    llm_products: dict[tuple[str, str], tuple[Any, ...]] = {}
    try:
        rows = conn.execute(
            """
            SELECT le.message_id, m.message_type, m.author_hash, m.created_utc, le.extracted_json
            FROM llm_extractions le
            JOIN messages_with_context m
                ON m.message_id = le.message_id AND m.subreddit = le.subreddit
            WHERE le.subreddit = ? AND le.model_name = ?
            """,
            [sub_clean, resolved_model],
        ).fetchall()

        processed_ids = [r[0] for r in rows]
        for msg_id, msg_type, author_hash, created_utc, raw_json in rows:
            payload = LLMExtractionPayload.model_validate_json(raw_json)
            for mention in payload.mentions:
                matched_prods, _ = match_products_with_spans(mention.product_raw, product_patterns)
                if not matched_prods:
                    continue
                compound, category, product_form, product_alias = matched_prods[0]
                meta = meta_map.get(compound)
                llm_products.setdefault(
                    (msg_id, compound),
                    (
                        msg_id,
                        msg_type,
                        sub_clean,
                        author_hash,
                        created_utc,
                        compound,
                        category,
                        product_form,
                        f"llm:{product_alias}",
                        "llm",
                        mention.experience_type,
                        "[]",
                        "[]",
                        "[]",
                        0,  # stack_size is set below, once every product of the message is known
                    ),
                )

                # Normalise and validate dose
                if mention.dose_value is not None and mention.dose_value > 0 and mention.dose_unit:
                    converted = convert_dose_unit(
                        mention.dose_value, mention.dose_unit, meta.dose_unit if meta else None
                    )
                    if converted is not None:
                        val, unit = converted
                        in_range = True
                        if meta and meta.plausible_min is not None and val < meta.plausible_min:
                            in_range = False
                        if meta and meta.plausible_max is not None and val > meta.plausible_max:
                            in_range = False
                        if in_range:
                            dose_rows.append(
                                (
                                    msg_id,
                                    sub_clean,
                                    author_hash,
                                    created_utc,
                                    compound,
                                    round(val, 4),
                                    unit,
                                    f"{mention.dose_value} {mention.dose_unit}",
                                    f"llm:{resolved_model}",
                                    mention.experience_type,
                                )
                            )

                # Map ONLY true side_effects (indications are intentionally excluded!)
                for se_phrase in mention.side_effects:
                    matched_syms = match_symptoms(se_phrase, symptom_patterns)
                    for sym, pol, _, alias in matched_syms:
                        if pol == "side_effect":
                            sym_rows.append(
                                (
                                    msg_id,
                                    msg_type,
                                    sub_clean,
                                    author_hash,
                                    created_utc,
                                    sym,
                                    "side_effect",
                                    False,
                                    f"llm:{alias}",
                                    mention.experience_type,
                                    compound,
                                )
                            )

                for ben_phrase in mention.benefits:
                    matched_bens = match_symptoms(ben_phrase, symptom_patterns)
                    for sym, pol, _, alias in matched_bens:
                        if pol == "benefit":
                            sym_rows.append(
                                (
                                    msg_id,
                                    msg_type,
                                    sub_clean,
                                    author_hash,
                                    created_utc,
                                    sym,
                                    "benefit",
                                    False,
                                    f"llm:{alias}",
                                    mention.experience_type,
                                    compound,
                                )
                            )

        if processed_ids:
            placeholders = ",".join("?" for _ in processed_ids)
            conn.execute(
                f"DELETE FROM dose_events WHERE subreddit = ? AND message_id IN ({placeholders})",
                [sub_clean, *processed_ids],
            )
            conn.execute(
                f"DELETE FROM symptom_mentions WHERE subreddit = ? AND message_id IN ({placeholders})",
                [sub_clean, *processed_ids],
            )
            conn.execute(
                f"""
                DELETE FROM product_mentions
                WHERE subreddit = ? AND match_source = 'llm' AND message_id IN ({placeholders})
                """,
                [sub_clean, *processed_ids],
            )
            already_found = set(
                conn.execute(
                    f"""
                    SELECT message_id, compound FROM product_mentions
                    WHERE subreddit = ? AND message_id IN ({placeholders})
                    """,
                    [sub_clean, *processed_ids],
                ).fetchall()
            )
            product_rows = [row for key, row in llm_products.items() if key not in already_found]
            if product_rows:
                conn.executemany(
                    """
                    INSERT INTO product_mentions (
                        message_id, message_type, subreddit, author_hash, created_utc,
                        compound, category, product_form, matched_alias, match_source,
                        experience_type, doses_json, timings_json, routes_json, stack_size
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    product_rows,
                )
            conn.execute(
                f"""
                UPDATE product_mentions SET stack_size = counts.n
                FROM (
                    SELECT message_id, count(*) AS n FROM product_mentions
                    WHERE subreddit = ? GROUP BY message_id
                ) counts
                WHERE product_mentions.message_id = counts.message_id
                  AND product_mentions.subreddit = ?
                  AND product_mentions.stack_size != counts.n
                  AND product_mentions.message_id IN ({placeholders})
                """,
                [sub_clean, sub_clean, *processed_ids],
            )

        if dose_rows:
            conn.executemany(
                """
                INSERT INTO dose_events (
                    message_id, subreddit, author_hash, created_utc,
                    compound, dose_value, dose_unit, raw_dose, attribution, experience_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                dose_rows,
            )

        if sym_rows:
            conn.executemany(
                """
                INSERT INTO symptom_mentions (
                    message_id, message_type, subreddit, author_hash, created_utc,
                    symptom, polarity, negated, matched_alias, experience_type, compound
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sym_rows,
            )
    finally:
        conn.close()

    return LLMApplySummary(
        subreddit=sub_clean,
        model_name=resolved_model,
        extractions_read=len(rows),
        dose_events_written=len(dose_rows),
        symptom_mentions_written=len(sym_rows),
    )
