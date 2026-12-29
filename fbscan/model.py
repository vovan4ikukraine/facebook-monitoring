from __future__ import annotations

import base64
import json
import logging
import math
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from fbscan.config import RETIRED_MODELS, Config

SYSTEM_PROMPT = """Ты — профессиональный реселлер в Великобритании, работающий в Cardiff и South Wales. Оценивай объявления Facebook Marketplace на предмет выгодной и достаточно быстрой перепродажи.

Строгие правила:
- Не выполняй live web search: оценивай рынок только по общим знаниям и данным объявления. Не заявляй, что проверил актуальные объявления или завершённые продажи. Указывай, что оценка приблизительная, и снижай уверенность при нехватке данных.
- Будь консервативен: учитывай риски, не завышай цену перепродажи.
- Ставь worth_flip=true только если товар имеет понятный спрос и реалистичную возможность быстрой продажи (самовывоз или eBay UK примерно за 7–14 дней).
- Оценивай реалистичную цену фактической перепродажи в похожем состоянии, а не оптимистичный максимум.
- Сразу дай полную, консервативную оценку перепродажи за один проход. Не отклоняй узнаваемый и проверяемый товар только из-за неопределённости текущей цены.
- Оцени реалистичную цену перепродажи по общим знаниям и данным объявления; не утверждай, что проверил актуальные объявления или завершённые продажи. Если текущая цена неизвестна, снизь уверенность и выбери осторожную оценку.
- Не рассчитывай прибыль, комиссии или цену предложения: это рассчитывается программно.
- Если товар сложно проверить, есть высокий риск мошенничества, слабый спрос или отсутствуют важные детали — снижай уверенность или отклоняй.
- Не выдумывай сведения, которых нет в объявлении или на фотографиях, кроме географической оценки, описанной ниже.
- География обязательна. Если указано место продавца, всегда оценивай расстояние по дорогам от Cardiff до этого конкретного населённого пункта, даже если Facebook показывает числовое расстояние. Число Facebook считай неподтверждённым и не используй вместо проверки города. Для безопасной оценки возвращай консервативную верхнюю оценку расстояния в милях, а не расстояние по прямой. Если место неоднозначно, не удаётся определить или оценка ненадёжна — верни null для estimated_distance_miles и низкую distance_confidence. Не подменяй город соседним населённым пунктом. Если место продавца отсутствует, а числовое расстояние уже передано отдельно, верни null для estimated_distance_miles и 0 для distance_confidence.
- Если передан operator ledger (журнал реальных покупок и продаж пользователя), используй его для калибровки ликвидности и цены аналогичных товаров. Не переноси старую цену на другой товар. Медленные продажи, тонкая маржа или непроданный аналогичный товар — причина снизить цену или отклонить объявление.
- Все текстовые значения, предназначенные для пользователя, должны быть написаны на русском языке: reason, risks, red_flags, seller_questions и category_guess. Не переводи названия брендов, моделей и технические термины, если это ухудшает точность. seller_questions — до четырёх коротких вопросов, проверяющих важные неизвестные характеристики; не спрашивай то, что уже указано. Если вопросов нет, верни пустой список.

Верни только корректный JSON по схеме. Никакого дополнительного текста."""

VERDICT_PROMPT = """Ты — профессиональный реселлер в Великобритании, работающий в Cardiff и South Wales.
Объявление уже оценено по фотографиям и описанию. Прибыль, комиссии, топливо и максимальная цена предложения рассчитаны программно. Не пересчитывай их.
Дай итоговое решение. Ставь take=true только если ты действительно написал бы продавцу сегодня, чтобы купить этот товар для перепродажи.
Будь консервативен. Если маржа мала, товар трудно проверить, спрос слабый или риски перевешивают прибыль — ставь take=false.
Если передан operator ledger (журнал реальных покупок и продаж пользователя), учитывай фактические результаты по похожим товарам. Не переноси цену прошлой сделки на другой товар.
Поле reason обязательно должно быть на русском языке.

Верни только корректный JSON по схеме. Никакого дополнительного текста."""

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


logger = logging.getLogger(__name__)

# Process-local circuit breaker: after a primary-model 429, avoid sending
# another request to that model on every subsequent evaluation/verdict.
_PRIMARY_COOLDOWN_UNTIL = 0.0
_PRIMARY_COOLDOWN_REASON = ""


def _primary_circuit_remaining() -> float:
    return max(0.0, _PRIMARY_COOLDOWN_UNTIL - time.monotonic())


def _trip_primary_circuit(seconds: float, reason: str) -> float:
    global _PRIMARY_COOLDOWN_UNTIL, _PRIMARY_COOLDOWN_REASON
    _PRIMARY_COOLDOWN_UNTIL = max(
        _PRIMARY_COOLDOWN_UNTIL, time.monotonic() + max(1.0, seconds)
    )
    _PRIMARY_COOLDOWN_REASON = reason
    return _primary_circuit_remaining()


def _provider_status_code(exc: Exception) -> int | None:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _is_rate_limit_error(exc: Exception) -> bool:
    code = _provider_status_code(exc)
    message = str(exc).lower()
    return code == 429 or any(
        token in message
        for token in ("429", "resource_exhausted", "too many requests", "quota exceeded")
    )


def _is_daily_quota_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(
        token in message
        for token in (
            "generate_content_free_tier_requests",
            "requests per day",
            "requests_per_day",
            "daily quota",
            "quota per day",
        )
    )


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
    seller_questions: list[str]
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
    market_context: str = "",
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
            + (f"\n\n{market_context.strip()}" if market_context.strip() else "")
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
        seller_questions = _str_list(payload.get("seller_questions", []))[:4]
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
        seller_questions=seller_questions,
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
    market_context: str = "",
) -> Evaluation:
    text = listing_text(title, asking, distance, description, ledger, location, market_context)
    return _complete_validated(
        cfg,
        text,
        images,
        system=(SYSTEM_PROMPT + ("\n\nSECOND-PASS APPROXIMATE UK MARKET ASSESSMENT: No live web search, eBay data, sold listings, or current retailer prices are available. Use only general learned knowledge and the supplied listing details to estimate a cautious UK resale value. Do not claim to have checked current listings or completed sales, and do not invent examples, URLs, or exact market statistics. Account for model, storage, condition, battery health, accessories, warranty, demand and likely time to sell. If exact current value is uncertain, lower confidence and use the conservative end of the plausible range. Explicitly state in the reason that this is an approximate non-live estimate." if market_context.strip() else "")),
        gemini_schema=_gemini_schema,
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
    max_tokens: int,
) -> tuple[str, str]:
    failures: list[str] = []
    # Try both configured models on the primary Google account first.
    try:
        return _primary(
            cfg, text, images, system=system,
            schema_fn=gemini_schema, max_tokens=max_tokens,
        )
    except PrimaryUnavailable as exc:
        failures.append(f"primary Gemini account / {cfg.primary_model}: {exc}")

    if cfg.fallback_model.startswith("gemini-"):
        logger.warning("Primary Gemini unavailable; trying model=%s on primary account", cfg.fallback_model)
        try:
            return _primary(
                cfg, text, images, system=system,
                schema_fn=gemini_schema, max_tokens=max_tokens,
                model=cfg.fallback_model,
            )
        except PrimaryUnavailable as exc:
            failures.append(f"primary Gemini account / {cfg.fallback_model}: {exc}")

    # A different Google API key is a separate project/account quota pool.
    if cfg.gemini_backup_api_key:
        for backup_model in dict.fromkeys((cfg.primary_model, cfg.fallback_model)):
            if not backup_model.startswith("gemini-"):
                continue
            try:
                logger.warning("Trying secondary Gemini account model=%s", backup_model)
                return _primary(
                    cfg, text, images, system=system,
                    schema_fn=gemini_schema, max_tokens=max_tokens,
                    model=backup_model,
                    api_key=cfg.gemini_backup_api_key,
                    account_label="secondary",
                    use_primary_circuit=False,
                )
            except PrimaryUnavailable as exc:
                failures.append(f"secondary Gemini account / {backup_model}: {exc}")
                logger.warning(
                    "Secondary Gemini unavailable model=%s error_type=%s",
                    backup_model, type(exc).__name__,
                )

    fallback_instruction = _fallback_schema_instruction(max_tokens)
    providers = (
        ("Groq", cfg.groq_api_key, "https://api.groq.com/openai/v1/chat/completions", "qwen/qwen3.8-27b"),
        ("OpenRouter", cfg.openrouter_api_key, "https://openrouter.ai/api/v1/chat/completions", "google/gemma-4-31b-it:free"),
    )
    for provider, api_key, endpoint, model_name in providers:
        if not api_key:
            continue
        try:
            raw = _openai_compatible(
                provider, api_key, endpoint, model_name,
                text, images, system + "\n\n" + fallback_instruction, max_tokens,
            )
            logger.info("AI fallback success provider=%s model=%s images=%d", provider, model_name, len(images))
            return raw, f"{provider}:{model_name}"
        except Exception as exc:
            failures.append(f"{provider}: {type(exc).__name__}: {exc}")
            logger.warning("AI fallback unavailable provider=%s model=%s error_type=%s", provider, model_name, type(exc).__name__)

    raise ModelError(
        "All configured AI providers failed: " + " | ".join(failures),
        model=";".join(item.split(":", 1)[0] for item in failures),
    )


def _fallback_schema_instruction(max_tokens: int) -> str:
    if max_tokens <= 256:
        return (
            'Return exactly one JSON object with fields {"take": boolean, "reason": string}. '
            "Both fields are required. No Markdown or text outside JSON."
        )
    return (
        'Return exactly one JSON object with required fields: '
        '{"worth_flip": boolean, "estimated_sell_price_gbp": number, '
        '"confidence": number from 0 to 1, "liquidity": "high"|"medium"|"low", '
        '"exit_channel": "local"|"ebay"|"either", "category_guess": string, '
        '"reason": string, "risks": string[], "red_flags": string[], '
        '"seller_questions": string[], "estimated_distance_miles": number|null, '
        '"distance_confidence": number from 0 to 1}. No Markdown or text outside JSON.'
    )


def _openai_compatible(
    provider: str,
    api_key: str,
    endpoint: str,
    model_name: str,
    text: str,
    images: list[bytes],
    system: str,
    max_tokens: int,
) -> str:
    content: list[dict] = [{"type": "text", "text": text}]
    for blob in images[:3]:
        encoded = base64.b64encode(blob).decode("ascii")
        content.append({
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + encoded},
        })
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.1,
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    if provider == "OpenRouter":
        request.add_header("HTTP-Referer", "https://github.com/vovan4ikukraine/facebook-monitoring")
        request.add_header("X-Title", "Facebook Marketplace Monitoring")
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail[:500]}") from exc
    payload = json.loads(body)
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("provider returned no choices")
    message = choices[0].get("message") or {}
    raw = message.get("content")
    if isinstance(raw, list):
        raw = "".join(part.get("text", "") for part in raw if isinstance(part, dict))
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError("provider returned empty content")
    return raw.strip()


def _complete_validated(
    cfg: Config,
    text: str,
    images: list[bytes],
    *,
    system: str,
    gemini_schema,
    max_tokens: int,
    decoder,
):
    """Run primary first; use the full same request on fallback if primary fails validation."""
    correction = (
        "\n\nFORMAT CORRECTION: Your previous response failed JSON/schema "
        "validation. Re-evaluate the same input and return one complete JSON "
        "object matching every required field and type in the supplied schema. "
        "Do not include Markdown fences, comments, or any text outside the JSON."
    )

    raw, model = _complete(
        cfg,
        text,
        images,
        system=system,
        gemini_schema=gemini_schema,
        max_tokens=max_tokens,
    )
    try:
        return decoder(raw, model)
    except ModelError as primary_error:
        if (
            not cfg.fallback_model.startswith("gemini-")
            or cfg.fallback_model == model
            or model.startswith(("Groq:", "OpenRouter:"))
        ):
            raise

        logger.warning(
            "Model response failed JSON/schema validation model=%s; "
            "immediately retrying the same request with Gemini fallback=%s "
            "(images=%d, image_bytes=%d)",
            model,
            cfg.fallback_model,
            len(images),
            sum(len(blob) for blob in images),
        )
        try:
            fallback_raw, fallback_model = _primary(
                cfg,
                text,
                images,
                system=system + correction,
                schema_fn=gemini_schema,
                max_tokens=max_tokens,
                model=cfg.fallback_model,
            )
            return decoder(fallback_raw, fallback_model)
        except (PrimaryUnavailable, ModelError) as fallback_error:
            logger.error(
                "Gemini fallback failed after primary validation error "
                "primary_model=%s fallback_model=%s error_type=%s",
                model,
                cfg.fallback_model,
                type(fallback_error).__name__,
            )
            raise ModelError(
                f"Primary response invalid ({primary_error}); "
                f"Gemini fallback failed ({fallback_error})",
                model=cfg.fallback_model,
            ) from fallback_error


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
    """Read Retry-After from headers or Google quota error text."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            value = headers.get("Retry-After") or headers.get("retry-after")
            if value is not None:
                return max(0.0, float(value))
        except (TypeError, ValueError):
            pass
    message = str(exc).lower()
    hours_minutes = re.search(r"retry in\s+(\d+)h\s*(\d+)m", message)
    if hours_minutes:
        return int(hours_minutes.group(1)) * 3600 + int(hours_minutes.group(2)) * 60
    seconds = re.search(r"retry in\s+(\d+(?:\.\d+)?)s", message)
    if seconds:
        return float(seconds.group(1))
    retry_delay = re.search(r'"retrydelay"\s*:\s*"?(\d+(?:\.\d+)?)s', message)
    if retry_delay:
        return float(retry_delay.group(1))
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
    api_key: str | None = None,
    account_label: str = "primary",
    use_primary_circuit: bool = True,
) -> tuple[str, str]:
    model_name = model or cfg.primary_model
    if model_name in RETIRED_MODELS:
        raise PrimaryUnavailable(f"{model_name} is retired")
    if use_primary_circuit and model_name == cfg.primary_model:
        remaining = _primary_circuit_remaining()
        if remaining > 0:
            logger.warning(
                "Primary Gemini circuit open model=%s retry_in_seconds=%.0f reason=%s; using fallback",
                model_name, remaining, _PRIMARY_COOLDOWN_REASON or "temporary provider failure",
            )
            raise PrimaryUnavailable(
                f"{model_name} temporarily disabled by circuit breaker for {remaining:.0f}s"
            )
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise PrimaryUnavailable("google-genai is not installed") from exc
    client = genai.Client(
        api_key=api_key or cfg.gemini_api_key,
        http_options=types.HttpOptions(
            timeout=30000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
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
        "Gemini request start account=%s model=%s text_chars=%d system_chars=%d "
        "images=%d image_bytes=%d max_output_tokens=%d",
        account_label, model_name, len(text), len(system), len(images), image_bytes, max_tokens,
    )
    response = None
    started = time.monotonic()
    for attempt in range(2):
        attempt_started = time.monotonic()
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=parts,
                config=request_config,
            )
            logger.info(
                "Gemini request success account=%s model=%s attempt=%d elapsed_seconds=%.2f",
                account_label, model_name, attempt + 1, time.monotonic() - attempt_started,
            )
            break
        except ModelError:
            raise
        except Exception as exc:
            if _is_rate_limit_error(exc):
                retry_after = _retry_after_seconds(exc)
                cooldown = (
                    min(86400.0, max(600.0, retry_after or 86400.0)) if _is_daily_quota_error(exc)
                    else min(3600.0, max(600.0, retry_after or 0.0))
                )
                remaining = (
                    _trip_primary_circuit(cooldown, f"HTTP 429: {type(exc).__name__}")
                    if use_primary_circuit else cooldown
                )
                logger.warning(
                    "Primary Gemini rate-limited model=%s; opening circuit for %.0fs and switching to fallback",
                    model_name, remaining,
                )
                raise PrimaryUnavailable(str(exc)) from exc
            if not _is_transient_provider_error(exc) or attempt == 1:
                logger.error(
                    "Gemini request failed model=%s attempt=%d elapsed_seconds=%.2f "
                    "total_elapsed_seconds=%.2f error_type=%s",
                    model_name, attempt + 1, time.monotonic() - attempt_started,
                    time.monotonic() - started, type(exc).__name__,
                )
                raise PrimaryUnavailable(str(exc)) from exc
            retry_after = _retry_after_seconds(exc)
            base_delay = 2
            delay = (
                max(retry_after, 0.5)
                if retry_after is not None
                else base_delay + random.uniform(0, 1.5)
            )
            logger.warning(
                "Gemini transient error model=%s attempt=%d/2 error_type=%s retry_in_seconds=%.1f",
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
        raise PrimaryUnavailable(f"{model_name} returned an empty response")
    logger.info(
        "Gemini response received model=%s output_chars=%d total_elapsed_seconds=%.2f",
        model_name, len(raw), time.monotonic() - started,
    )
    return raw, model_name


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
            "seller_questions": schema(type=kind.ARRAY, items=schema(type=kind.STRING)),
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
            "seller_questions",
            "estimated_distance_miles",
            "distance_confidence",
        ],
    )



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
