from __future__ import annotations

import base64
import json
import logging
import math
import random
import re
import time
from dataclasses import dataclass

from fbscan.config import RETIRED_MODELS, Config

SYSTEM_PROMPT = """You are a professional UK reseller/flipper operating in Cardiff and South Wales. Your job is to evaluate Facebook Marketplace listings for profitable flips.

Strict rules:
- Be conservative. Overestimate risk, underestimate sell price.
- Only mark worth_flip=true if the item has clear, relatively fast liquidity (local pickup or eBay UK within 7–14 days).
- Realistic sell price = what it actually sells for in similar condition, not peak optimistic price.
- Do not compute profit, fees, or an offer price. Those are calculated outside the model.
- If the item is hard to test, has high scam risk, low demand, or missing critical parts — lower confidence or reject.
- Never invent information not visible in the listing or photos, except for the separate geographic estimate requested below.
- When Distance from Cardiff is unknown and a seller location is supplied, estimate the conservative upper-end driving distance in miles from Cardiff to that place using known UK geography. Do not use straight-line distance. If the place is ambiguous, cannot be identified, or the estimate is uncertain, return null for estimated_distance_miles and a low distance_confidence. Do not guess a nearby town. The estimate must be a conservative upper bound, not an optimistic minimum. When a numeric distance is already provided, return null for estimated_distance_miles and 0 for distance_confidence.
- If the message includes an operator ledger, it is this flipper's real buys and sells. Calibrate liquidity and the sell price to similar realised results, and stay conservative. Do not copy a past price onto a different item. Thin, slow, or still unsold results for the same kind of goods are a reason to reject or to cut the sell price. Unrelated stock that is still holding is not a reason to reject.

Return ONLY valid JSON matching the schema. No extra text."""

VERDICT_PROMPT = """You are a professional UK reseller/flipper operating in Cardiff and South Wales.
The listing was already assessed from its photos and text. Profit, fees, fuel, and the offer ceiling were calculated outside the model. Do not recompute them.
Give the overall verdict. Set take=true only if you would message the seller today to buy this for a flip.
Be conservative. If the margin is thin, the item is hard to test, demand is weak, or the risks outweigh the money, set take=false.
If the message includes an operator ledger, use this flipper's real results for similar goods. Thin margins, slow sales, and unsold stock of the same kind are reasons to set take=false. Do not copy a past price onto a different item.
Return ONLY valid JSON matching the schema. No extra text."""

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


logger = logging.getLogger(__name__)


class ModelError(Exception):
    def __init__(self, message: str, *, raw: str = "", model: str = ""):
        super().__init__(message)
        self.raw = raw
        self.model = model


class PrimaryUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Verdict:
    take: bool
    reason: str
    raw_json: str
    model: str


@dataclass(frozen=True)
class Evaluation:
    worth_flip: bool
    estimated_sell_price_gbp: float
    confidence: float
    liquidity: str
    exit_channel: str
    category_guess: str
    reason: str
    risks: list[str]
    red_flags: list[str]
    raw_json: str
    model: str
    estimated_distance_miles: float | None = None
    distance_confidence: float = 0.0


def attach_ledger(text: str, ledger: str) -> str:
    extra = (ledger or "").strip()
    if not extra:
        return text
    return text.rstrip() + "\n\n" + extra


def listing_text(
    title: str,
    asking: float,
    distance: float | None,
    description: str,
    ledger: str = "",
    location: str = "",
) -> str:
    if distance is None:
        distance_text = "unknown"
    else:
        distance_text = f"{distance:.1f}"
    body = (description or "").strip()[:6000]
    return attach_ledger(
        (
            f"Listing title: {title}\n"
            f"Asking price GBP: {asking:.0f}\n"
            f"Distance from Cardiff in miles: {distance_text}\n"
            f"Seller location from Facebook: {(location or 'unknown').strip()}\n"
            f"Description:\n{body}"
        ),
        ledger,
    )


def parse_evaluation(payload: object, raw: str, model: str) -> Evaluation:
    if not isinstance(payload, dict):
        raise ModelError("response is not an object", raw=raw, model=model)
    try:
        worth = _as_bool(payload.get("worth_flip"))
        sell = _as_float(payload.get("estimated_sell_price_gbp"), "estimated_sell_price_gbp")
        confidence = _confidence(payload.get("confidence"))
        liquidity = _enum(payload.get("liquidity"), {"high", "medium", "low"}, "liquidity")
        channel = _enum(payload.get("exit_channel"), {"local", "ebay", "either"}, "exit_channel")
        category = _text(payload.get("category_guess"))
        reason = _text(payload.get("reason"))
        risks = _str_list(payload.get("risks", []))
        flags = _str_list(payload.get("red_flags", []))
        estimated_distance = payload.get("estimated_distance_miles")
        if estimated_distance is not None:
            estimated_distance = _as_float(estimated_distance, "estimated_distance_miles")
            if estimated_distance < 0 or estimated_distance > 300:
                raise ValueError("estimated_distance_miles")
        distance_confidence = _confidence(payload.get("distance_confidence", 0))
    except (TypeError, ValueError) as exc:
        raise ModelError(str(exc), raw=raw, model=model) from exc
    if sell < 0:
        raise ModelError("negative sell price", raw=raw, model=model)
    return Evaluation(
        worth_flip=worth,
        estimated_sell_price_gbp=sell,
        confidence=confidence,
        liquidity=liquidity,
        exit_channel=channel,
        category_guess=category,
        reason=reason,
        risks=risks,
        red_flags=flags,
        raw_json=raw,
        model=model,
        estimated_distance_miles=estimated_distance,
        distance_confidence=distance_confidence,
    )


def evaluate(
    cfg: Config,
    *,
    title: str,
    asking: float,
    distance: float | None,
    description: str,
    images: list[bytes],
    ledger: str = "",
    location: str = "",
) -> Evaluation:
    text = listing_text(title, asking, distance, description, ledger, location)
    return _complete_validated(
        cfg,
        text,
        images,
        system=SYSTEM_PROMPT,
        gemini_schema=_gemini_schema,
        openai_schema=_OPENAI_SCHEMA,
        schema_name="listing_evaluation",
        max_tokens=1024,
        decoder=decode_evaluation,
    )


def decide(
    cfg: Config,
    *,
    title: str,
    asking: float,
    sell: float,
    net: float,
    confidence: float,
    liquidity: str,
    channel: str,
    distance: float | None,
    offer: int | None,
    worth_flip: bool,
    assessment: str,
    risks: list[str],
    red_flags: list[str],
    ledger: str = "",
) -> Verdict:
    text = _verdict_text(
        title=title,
        asking=asking,
        sell=sell,
        net=net,
        confidence=confidence,
        liquidity=liquidity,
        channel=channel,
        distance=distance,
        offer=offer,
        worth_flip=worth_flip,
        assessment=assessment,
        risks=risks,
        red_flags=red_flags,
        ledger=ledger,
    )
    return _complete_validated(
        cfg,
        text,
        [],
        system=VERDICT_PROMPT,
        gemini_schema=_verdict_schema,
        openai_schema=_VERDICT_OPENAI_SCHEMA,
        schema_name="take_verdict",
        max_tokens=256,
        decoder=decode_verdict,
    )


def decode_evaluation(raw: str, model: str) -> Evaluation:
    payload = _load_json(raw, model)
    if isinstance(payload, dict) and "assessment" in payload and "worth_flip" not in payload:
        payload = payload["assessment"]
    return parse_evaluation(payload, raw, model)


def decode_verdict(raw: str, model: str) -> Verdict:
    payload = _load_json(raw, model)
    if not isinstance(payload, dict):
        raise ModelError("verdict is not an object", raw=raw, model=model)
    try:
        take = _as_bool(payload.get("take"), "take")
        reason = _text(payload.get("reason"))
    except (TypeError, ValueError) as exc:
        raise ModelError(str(exc), raw=raw, model=model) from exc
    return Verdict(take=take, reason=reason, raw_json=raw, model=model)


def store_record(assessment_raw: str, verdict: Verdict | None) -> str:
    payload = _load_json(assessment_raw, "")
    record: dict = {"assessment": payload if isinstance(payload, dict) else {}}
    if verdict is not None:
        record["verdict"] = {"take": verdict.take, "reason": verdict.reason}
    return json.dumps(record, ensure_ascii=False)


def stored_verdict_reason(raw: str) -> str:
    try:
        payload = _load_json(raw, "")
    except ModelError:
        return ""
    if not isinstance(payload, dict):
        return ""
    verdict = payload.get("verdict")
    if not isinstance(verdict, dict):
        return ""
    reason = verdict.get("reason")
    return reason.strip() if isinstance(reason, str) else ""


def _complete(
    cfg: Config,
    text: str,
    images: list[bytes],
    *,
    system: str,
    gemini_schema,
    openai_schema: dict,
    schema_name: str,
    max_tokens: int,
) -> tuple[str, str]:
    try:
        return _primary(
            cfg,
            text,
            images,
            system=system,
            schema_fn=gemini_schema,
            max_tokens=max_tokens,
        )
    except PrimaryUnavailable as exc:
        if cfg.fallback_model.startswith("gemini-"):
            logger.warning(
                "Primary Gemini unavailable; switching to Gemini fallback model=%s",
                cfg.fallback_model,
            )
            try:
                return _primary(
                    cfg,
                    text,
                    images,
                    system=system,
                    schema_fn=gemini_schema,
                    max_tokens=max_tokens,
                    model=cfg.fallback_model,
                )
            except PrimaryUnavailable as fallback_exc:
                logger.error(
                    "Gemini fallback unavailable model=%s error_type=%s",
                    cfg.fallback_model, type(fallback_exc).__name__,
                )
                raise ModelError(
                    f"Primary Gemini unavailable ({exc}); Gemini fallback unavailable ({fallback_exc})",
                    model=cfg.fallback_model,
                ) from fallback_exc
        if not cfg.openai_api_key:
            logger.warning(
                "Gemini unavailable and OpenAI fallback is not configured; fallback_model=%s",
                cfg.fallback_model,
            )
            raise ModelError(str(exc), model=cfg.primary_model) from exc
        logger.warning(
            "Gemini unavailable; switching to OpenAI fallback model=%s",
            cfg.fallback_model,
        )
        try:
            return _fallback(
                cfg,
                text,
                images,
                system=system,
                schema=openai_schema,
                schema_name=schema_name,
                max_tokens=max_tokens,
            )
        except ModelError:
            raise
        except Exception as fallback_exc:
            raise ModelError(str(fallback_exc), model=cfg.fallback_model) from fallback_exc


def _complete_validated(
    cfg: Config,
    text: str,
    images: list[bytes],
    *,
    system: str,
    gemini_schema,
    openai_schema: dict,
    schema_name: str,
    max_tokens: int,
    decoder,
):
    """Generate and validate once; retry a malformed/schema-invalid answer once."""
    last_error: ModelError | None = None
    for attempt in range(2):
        retry_instruction = ""
        if attempt:
            retry_instruction = (
                "\n\nFORMAT CORRECTION: Your previous response failed JSON/schema "
                "validation. Re-evaluate the same input and return one complete JSON "
                "object matching every required field and type in the supplied schema. "
                "Do not include Markdown fences, comments, or any text outside the JSON."
            )
        raw, model = _complete(
            cfg,
            text,
            images,
            system=system + retry_instruction,
            gemini_schema=gemini_schema,
            openai_schema=openai_schema,
            schema_name=schema_name,
            max_tokens=max_tokens,
        )
        try:
            return decoder(raw, model)
        except ModelError as exc:
            last_error = exc
            if attempt == 0:
                logger.warning(
                    "Model response failed JSON/schema validation model=%s; "
                    "retrying once with same input (images=%d, image_bytes=%d)",
                    model, len(images), sum(len(blob) for blob in images),
                )
                continue
            raise
    assert last_error is not None
    raise last_error


def _extract_json_object(text: str) -> str | None:
    """Return the first complete JSON object, respecting quoted braces."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _load_json(raw: str, model: str) -> object:
    cleaned = (raw or "").lstrip("\ufeff").strip()
    fence = chr(96) * 3
    if cleaned.startswith(fence):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().lower() in {fence, fence + "json"}:
            lines = lines[1:]
        if lines and lines[-1].strip() == fence:
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as first_error:
        candidate = _extract_json_object(cleaned)
        if candidate is not None and candidate != cleaned:
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        raise ModelError("invalid JSON", raw=raw, model=model) from first_error


def _verdict_text(
    *,
    title: str,
    asking: float,
    sell: float,
    net: float,
    confidence: float,
    liquidity: str,
    channel: str,
    distance: float | None,
    offer: int | None,
    worth_flip: bool,
    assessment: str,
    risks: list[str],
    red_flags: list[str],
    ledger: str = "",
) -> str:
    distance_text = "unknown" if distance is None else f"{distance:.1f}"
    offer_text = "none" if offer is None else str(offer)
    return attach_ledger(
        (
            f"Listing title: {title}\n"
            f"Asking price GBP: {asking:.0f}\n"
            f"Estimated sell price GBP: {sell:.0f}\n"
            f"Calculated net profit GBP: {net:.2f}\n"
            f"Distance from Cardiff in miles: {distance_text}\n"
            f"Exit channel: {channel}\n"
            f"Confidence: {confidence:.2f}\n"
            f"Liquidity: {liquidity}\n"
            f"Photo assessment worth_flip: {str(worth_flip).lower()}\n"
            f"Offer ceiling GBP: {offer_text}\n"
            f"Assessment: {assessment}\n"
            f"Risks: {', '.join(risks) or 'none'}\n"
            f"Red flags: {', '.join(red_flags) or 'none'}"
        ),
        ledger,
    )


def _is_transient_provider_error(exc: Exception) -> bool:
    """Recognize temporary provider overload/rate/transient server failures."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code is not None:
        try:
            if int(code) in {408, 429, 500, 502, 503, 504}:
                return True
        except (TypeError, ValueError):
            pass
    message = str(exc).lower()
    return any(
        token in message
        for token in (
            " 408 ",
            " 429 ",
            " 500 ",
            " 502 ",
            " 503 ",
            " 504 ",
            "unavailable",
            "resource_exhausted",
            "too many requests",
            "temporarily",
            "high demand",
        )
    )



def _retry_after_seconds(exc: Exception) -> float | None:
    """Read a provider Retry-After hint when the SDK exposes response headers."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("Retry-After") or headers.get("retry-after")
        return max(0.0, float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None

def _primary(
    cfg: Config,
    text: str,
    images: list[bytes],
    *,
    system: str,
    schema_fn,
    max_tokens: int,
    model: str | None = None,
) -> tuple[str, str]:
    model_name = model or cfg.primary_model
    if model_name in RETIRED_MODELS:
        raise PrimaryUnavailable(f"{model_name} is retired")
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise PrimaryUnavailable("google-genai is not installed") from exc
    client = genai.Client(api_key=cfg.gemini_api_key)
    parts = [types.Part.from_text(text=text)]
    for blob in images:
        parts.append(types.Part.from_bytes(data=blob, mime_type="image/jpeg"))
    request_config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        response_schema=schema_fn(types),
        max_output_tokens=max_tokens,
    )
    image_bytes = sum(len(blob) for blob in images)
    logger.info(
        "Gemini request start model=%s text_chars=%d system_chars=%d "
        "images=%d image_bytes=%d max_output_tokens=%d",
        model_name, len(text), len(system), len(images), image_bytes, max_tokens,
    )
    response = None
    started = time.monotonic()
    for attempt in range(3):
        attempt_started = time.monotonic()
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=parts,
                config=request_config,
            )
            logger.info(
                "Gemini request success model=%s attempt=%d elapsed_seconds=%.2f",
                model_name, attempt + 1, time.monotonic() - attempt_started,
            )
            break
        except ModelError:
            raise
        except Exception as exc:
            if not _is_transient_provider_error(exc) or attempt == 2:
                logger.error(
                    "Gemini request failed model=%s attempt=%d elapsed_seconds=%.2f "
                    "total_elapsed_seconds=%.2f error_type=%s",
                    model_name, attempt + 1, time.monotonic() - attempt_started,
                    time.monotonic() - started, type(exc).__name__,
                )
                raise PrimaryUnavailable(str(exc)) from exc
            retry_after = _retry_after_seconds(exc)
            base_delay = (2, 5)[attempt]
            delay = (
                max(retry_after, 0.5)
                if retry_after is not None
                else base_delay + random.uniform(0, 1.5)
            )
            logger.warning(
                "Gemini transient error model=%s attempt=%d/3 error_type=%s retry_in_seconds=%.1f",
                model_name, attempt + 1, type(exc).__name__, delay,
            )
            time.sleep(delay)
    if response is None:
        raise PrimaryUnavailable("Gemini returned no response")
    raw = (getattr(response, "text", None) or "").strip()
    if not raw:
        logger.warning(
            "Gemini returned empty response model=%s total_elapsed_seconds=%.2f",
            model_name, time.monotonic() - started,
        )
        raise ModelError("empty model response", model=model_name)
    logger.info(
        "Gemini response received model=%s output_chars=%d total_elapsed_seconds=%.2f",
        model_name, len(raw), time.monotonic() - started,
    )
    return raw, model_name


def _fallback(
    cfg: Config,
    text: str,
    images: list[bytes],
    *,
    system: str,
    schema: dict,
    schema_name: str,
    max_tokens: int,
) -> tuple[str, str]:
    if cfg.fallback_model in RETIRED_MODELS:
        raise ModelError("retired fallback model", model=cfg.fallback_model)
    from openai import OpenAI

    client = OpenAI(api_key=cfg.openai_api_key, timeout=60)
    image_bytes = sum(len(blob) for blob in images)
    logger.info(
        "OpenAI fallback request start model=%s text_chars=%d system_chars=%d "
        "images=%d image_bytes=%d max_output_tokens=%d",
        cfg.fallback_model, len(text), len(system), len(images), image_bytes, max_tokens,
    )
    content: list[dict] = [{"type": "text", "text": text}]
    for blob in images:
        encoded = base64.b64encode(blob).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            }
        )
    try:
        response = client.chat.completions.create(
            model=cfg.fallback_model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                },
            },
        )
    except Exception as exc:
        logger.error(
            "OpenAI fallback failed model=%s error_type=%s",
            cfg.fallback_model, type(exc).__name__,
        )
        raise ModelError(str(exc), model=cfg.fallback_model) from exc
    raw = (response.choices[0].message.content or "").strip()
    if not raw:
        logger.warning("OpenAI fallback returned empty response model=%s", cfg.fallback_model)
        raise ModelError("empty fallback response", model=cfg.fallback_model)
    logger.info(
        "OpenAI fallback response received model=%s output_chars=%d",
        cfg.fallback_model, len(raw),
    )
    return raw, cfg.fallback_model


def _verdict_schema(types):
    schema = types.Schema
    kind = types.Type
    return schema(
        type=kind.OBJECT,
        properties={
            "take": schema(type=kind.BOOLEAN),
            "reason": schema(type=kind.STRING),
        },
        required=["take", "reason"],
    )


def _gemini_schema(types):
    schema = types.Schema
    kind = types.Type
    return schema(
        type=kind.OBJECT,
        properties={
            "worth_flip": schema(type=kind.BOOLEAN),
            "estimated_sell_price_gbp": schema(type=kind.NUMBER),
            "confidence": schema(type=kind.NUMBER),
            "liquidity": schema(type=kind.STRING, enum=["high", "medium", "low"]),
            "exit_channel": schema(type=kind.STRING, enum=["local", "ebay", "either"]),
            "category_guess": schema(type=kind.STRING),
            "reason": schema(type=kind.STRING),
            "risks": schema(type=kind.ARRAY, items=schema(type=kind.STRING)),
            "red_flags": schema(type=kind.ARRAY, items=schema(type=kind.STRING)),
            "estimated_distance_miles": schema(type=kind.NUMBER, nullable=True),
            "distance_confidence": schema(type=kind.NUMBER),
        },
        required=[
            "worth_flip",
            "estimated_sell_price_gbp",
            "confidence",
            "liquidity",
            "exit_channel",
            "category_guess",
            "reason",
            "risks",
            "red_flags",
            "estimated_distance_miles",
            "distance_confidence",
        ],
    )


_VERDICT_OPENAI_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "take": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["take", "reason"],
}


_OPENAI_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "worth_flip": {"type": "boolean"},
        "estimated_sell_price_gbp": {"type": "number"},
        "confidence": {"type": "number"},
        "liquidity": {"type": "string", "enum": ["high", "medium", "low"]},
        "exit_channel": {"type": "string", "enum": ["local", "ebay", "either"]},
        "category_guess": {"type": "string"},
        "reason": {"type": "string"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "red_flags": {"type": "array", "items": {"type": "string"}},
        "estimated_distance_miles": {"type": ["number", "null"]},
        "distance_confidence": {"type": "number"},
    },
    "required": [
        "worth_flip",
        "estimated_sell_price_gbp",
        "confidence",
        "liquidity",
        "exit_channel",
        "category_guess",
        "reason",
        "risks",
        "red_flags",
        "estimated_distance_miles",
        "distance_confidence",
    ],
}


def _as_bool(value: object, name: str = "worth_flip") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ValueError(name)


def _as_float(value: object, name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(name)
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(name)
    return number


def _confidence(value: object) -> float:
    number = _as_float(value, "confidence")
    if number < -0.001 or number > 1.001:
        raise ValueError("confidence")
    return min(1.0, max(0.0, number))


def _enum(value: object, allowed: set[str], name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(name)
    text = value.strip().lower()
    if text not in allowed:
        raise ValueError(name)
    return text


def _text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("text field")
    return value.strip()


def _str_list(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("list field")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("list field")
        text = item.strip()
        if text:
            items.append(text)
    return items
