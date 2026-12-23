"""Bounded OpenAI-compatible native tool-calling workflow for support."""
from __future__ import annotations

import json
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from app.ai.prompts import SYSTEM_PROMPT
from app.ai.tools import (TOOL_FUNCTIONS, ToolAccessError, execute_tool,
                          tool_schemas)
from app.config import settings


class ProviderError(Exception):
    """Sanitized provider failure; its message never contains response bodies or keys."""


class Provider(Protocol):
    def complete(self, messages: list[dict], tools: list[dict]) -> dict: ...


class OpenAICompatibleProvider:
    def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        if not settings.ai_api_key:
            raise ProviderError("missing_api_key")
        if settings.ai_provider.lower() not in {"openai_compatible", "openai"}:
            raise ProviderError("unsupported_provider")
        url = settings.ai_base_url.rstrip("/") + "/chat/completions"
        payload = {"model": settings.ai_model, "messages": messages,
                   "tools": tools, "tool_choice": "auto"}
        # Gemini 3 recommends leaving sampling parameters at model defaults;
        # sending OpenAI's temperature=0 can cause degraded output or rejection.
        if urlsplit(settings.ai_base_url).hostname != "generativelanguage.googleapis.com":
            payload["temperature"] = 0
        elif settings.ai_model.lower() == "gemini-helium":
            # Gemini Helium supports "minimal" reasoning; use it for this
            # short tool-routing task to reduce avoidable support latency.
            payload["reasoning_effort"] = "minimal"
        if settings.ai_model.lower().startswith("gpt-6"):
            payload["reasoning_effort"] = "none"
        try:
            with httpx.Client(timeout=settings.ai_timeout_seconds) as client:
                response = client.post(url, json=payload, headers={
                    "Authorization": f"Bearer {settings.ai_api_key}",
                    "Content-Type": "application/json"})
            if response.status_code == 401:
                raise ProviderError("invalid_api_key")
            if response.status_code == 429:
                raise ProviderError("rate_limited")
            response.raise_for_status()
            parsed = response.json()
            message = parsed["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ProviderError("malformed_response")
            return message
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("provider_unavailable_or_malformed") from exc


class FinalClaims(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: str
    claims: dict[str, str | int | float | bool | None]


_EXPECTED_TOOLS = {
    "status": {"get_order_status"},
    "location": {"get_rider_location"},
    "eta": {"get_order_eta"},
    "delay": {"classify_delay_reason"},
    "timeline": {"get_order_timeline"},
    "pickup": {"get_order_status", "get_order_timeline"},
    "generic": {"get_order_status"},
}


def requested_intent(question: str) -> str:
    q = question.lower()
    if any(word in q for word in ("late", "delay", "why is", "why has")):
        return "delay"
    if any(word in q for word in ("eta", "arrive", "arrival", "when will", "how long")):
        return "eta"
    if any(word in q for word in ("where", "location", "coordinates", "online", "offline")):
        return "location"
    if any(word in q for word in ("timeline", "history", "when did", "timestamps")):
        return "timeline"
    if any(word in q for word in ("picked up", "delivered", "accepted", "payment", "status")):
        return "pickup"
    return "status"


def _arguments(call: dict) -> tuple[str, str]:
    function = call.get("function") or {}
    name, arguments = function.get("name"), function.get("arguments")
    if not isinstance(name, str) or name not in TOOL_FUNCTIONS:
        raise ValueError("unknown_tool")
    if not isinstance(arguments, str):
        raise ValueError("invalid_tool_arguments")
    return name, arguments


def _valid_claims(raw: str | None, intent: str, tool_results: list[dict]) -> bool:
    if not raw:
        return False
    try:
        parsed = FinalClaims.model_validate_json(raw)
    except (ValidationError, ValueError):
        return False
    if parsed.intent != intent or parsed.intent not in _EXPECTED_TOOLS:
        return False
    if not parsed.claims:
        return False
    facts: dict[str, object] = {}
    for result in tool_results:
        for key in ("order_id", "status", "payment_status", "rider_id", "latitude", "longitude",
                    "online", "fresh", "eta_seconds", "eta_minutes", "eta_available",
                    "reason_code", "current_stage"):
            if key in result:
                facts[key] = result[key]
        classification = result.get("delay_classification")
        if isinstance(classification, dict):
            facts["reason_code"] = classification.get("reason_code")
            facts["current_stage"] = classification.get("current_stage")
    return all(key in facts and value == facts[key] for key, value in parsed.claims.items())


def _call_tool(name: str, arguments: str, actor_id: str, actor_role: str,
               order_id: str) -> dict:
    return execute_tool(name, arguments, actor_id=actor_id, actor_role=actor_role,
                        order_id=order_id)


def _run_llm(question: str, order_id: str, actor_id: str, actor_role: str,
             provider: Provider) -> tuple[list[dict], list[str], str]:
    intent = requested_intent(question)
    gemini_single_turn = (isinstance(provider, OpenAICompatibleProvider)
                          and urlsplit(settings.ai_base_url).hostname
                          == "generativelanguage.googleapis.com")
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps({"authorized_order_id": order_id,
                                                   "question": question})},
    ]
    schemas = tool_schemas(order_id)
    results: list[dict] = []
    called: list[str] = []
    final_content = None
    for _round in range(settings.ai_max_tool_rounds):
        message = provider.complete(messages, schemas)
        calls = message.get("tool_calls")
        if not calls:
            final_content = message.get("content")
            break
        if not isinstance(calls, list) or not calls:
            raise ProviderError("malformed_tool_calls")
        messages.append({"role": "assistant", "content": message.get("content"),
                         "tool_calls": calls})
        for call in calls:
            name, arguments = _arguments(call)
            result = _call_tool(name, arguments, actor_id, actor_role, order_id)
            results.append(result)
            called.append(name)
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "name": name, "content": json.dumps(result, default=str)})
        if gemini_single_turn:
            # Gemini's compatibility API can be very slow on a second model
            # turn. A selected, allowlisted tool is the model's decision; tool
            # results and customer-facing wording remain backend-rendered.
            if not set(called).intersection(_EXPECTED_TOOLS[intent]):
                raise ProviderError("no_relevant_tool_call")
            return results, called, intent
    else:
        raise ProviderError("tool_round_limit")
    if not set(called).intersection(_EXPECTED_TOOLS[intent]):
        raise ProviderError("no_relevant_tool_call")
    if not _valid_claims(final_content, intent, results):
        raise ProviderError("ungrounded_or_malformed_final")
    return results, called, intent


def _facts_from_tools(context: dict, seed: list[dict] | None = None) -> tuple[dict, list[str]]:
    results = list(seed or [])
    names = []
    for name in ("get_order_status", "get_rider_location", "get_order_eta",
                 "get_order_timeline", "classify_delay_reason"):
        result = next((item for item in results if item.get("_tool_name") == name), None)
        if result is None:
            result = _call_tool(name, json.dumps({"order_id": context["order_id"]}), **context)
            result["_tool_name"] = name
            results.append(result)
        names.append(name)
    status = next(item for item in results if item.get("_tool_name") == "get_order_status")
    location = next(item for item in results if item.get("_tool_name") == "get_rider_location")
    eta = next(item for item in results if item.get("_tool_name") == "get_order_eta")
    timeline = next(item for item in results if item.get("_tool_name") == "get_order_timeline")
    delay = next(item for item in results if item.get("_tool_name") == "classify_delay_reason")
    facts = {"order_id": context["order_id"], "status": status["status"],
             "payment_status": status["payment_status"], "rider_id": status["rider_id"],
             "rider_assigned": bool(status["rider_id"]),
             "rider_online": location["online"], "location_fresh": location["fresh"],
             "rider_location": ({"lat": location["latitude"], "lng": location["longitude"]}
                                if location["available"] else None),
             "last_seen_at": location["last_seen_at"], "eta_seconds": eta["eta_seconds"],
             "eta_minutes": eta["eta_minutes"], "eta_available": eta["eta_available"],
             "timeline": timeline["timestamps"], "delay_classification": delay}
    return facts, names


def _render(question: str, facts: dict, intent: str) -> str:
    status = facts["status"].replace("_", " ").lower()
    eta = facts["eta_minutes"]
    location = facts["rider_location"]
    if intent == "delay":
        classification = facts["delay_classification"]
        return classification["explanation"]
    if intent == "location":
        if not facts["rider_assigned"]:
            return "No rider has been assigned yet, so a live rider location is unavailable."
        if not facts["rider_online"] or not location:
            return "A rider is assigned, but a fresh rider location is unavailable."
        return (f"Your rider is online near {location['lat']:.5f}, {location['lng']:.5f}. "
                f"The location was last seen at {facts['last_seen_at']}.")
    if intent == "eta":
        if eta is None:
            return "A reliable arrival estimate is unavailable because fresh rider or route information is missing."
        return f"The current delivery estimate is about {eta} minute(s)."
    if intent == "timeline":
        return f"Your order is {status}. The recorded order milestones are included in the order timeline."
    if intent == "pickup":
        phrases = {"PLACED": "has been placed", "ACCEPTED": "has been accepted by the restaurant",
                   "READY": "is ready for pickup", "PICKED_UP": "has been picked up",
                   "DELIVERED": "has been delivered", "CANCELLED": "has been cancelled"}
        return f"Your order {phrases.get(facts['status'], f'is {status}')}."
    rider = "A rider has been assigned." if facts["rider_assigned"] else "A rider has not been assigned yet."
    payment = "Payment is confirmed." if facts["payment_status"] == "PAID" else "Payment is pending."
    return f"Your order is {status}. {payment} {rider}"


def answer_support(*, order_id: str, question: str, actor_id: str, actor_role: str,
                   provider: Provider | None = None) -> dict:
    context = {"order_id": order_id, "actor_id": actor_id, "actor_role": actor_role}
    response_source = "deterministic_fallback"
    fallback_reason = None
    called: list[str] = []
    intent = requested_intent(question)
    seed = []
    if not settings.ai_enabled and provider is None:
        fallback_reason = "ai_disabled"
    elif not settings.ai_api_key and provider is None:
        fallback_reason = "missing_api_key"
    else:
        try:
            results, called, intent = _run_llm(
                question, order_id, actor_id, actor_role, provider or OpenAICompatibleProvider())
            # Keep provider results labeled so deterministic facts reuse those calls.
            seed = []
            for name, result in zip(called, results):
                result["_tool_name"] = name
                seed.append(result)
            response_source = "llm_tool_call"
        except ToolAccessError:
            fallback_reason = "unauthorized_tool_scope"
        except ValueError as exc:
            fallback_reason = str(exc) if str(exc) in {"unknown_tool", "invalid_tool_arguments"} else "invalid_provider_output"
        except ProviderError as exc:
            fallback_reason = str(exc)
        except Exception:
            # Never log provider payloads, keys, questions, or raw exception messages.
            fallback_reason = "support_agent_error"
    facts, all_tools = _facts_from_tools(context, seed)
    tools_called = list(dict.fromkeys([*called, *all_tools]))
    return {"answer": _render(question, facts, intent), "order_id": order_id,
            "status": facts["status"], "eta_minutes": facts["eta_minutes"],
            "grounded": True, "facts": facts,
            "delay_classification": facts["delay_classification"],
            "response_source": response_source, "fallback_reason": fallback_reason,
            "tools_called": tools_called, "model_tools_called": called}
