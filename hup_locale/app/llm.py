"""Livello AI indipendente dal fornitore: Gemini o Claude, stessa interfaccia.

Due operazioni:
- vision_json: immagini + istruzioni -> JSON con uno schema fisso (per i controlli delle stanze)
- chat: conversazione con strumenti (per Telegram e le risposte alle notifiche)
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger("hup.llm")


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON Schema (tipi minuscoli)


ToolHandler = Callable[[str, dict], Awaitable[Any]]
Gate = Callable[[], Awaitable[str | None]]  # motivo per cui una foto non può partire, oppure None

MAX_TOOL_ROUNDS = 6
# Attese tra un tentativo e l'altro quando il fornitore è sovraccarico o la rete cade.
RETRY_DELAYS = (1, 3)
MAX_RETRY_AFTER = 20  # se il fornitore chiede di aspettare di più, rinuncio e riprovo al prossimo giro
RETRY_STATUSES = (429, 500, 502, 503, 504, 529)


def _to_gemini_schema(schema: dict) -> dict:
    """Converte uno JSON Schema semplice nel formato OpenAPI di Gemini (tipi maiuscoli)."""
    out: dict = {}
    for key, value in schema.items():
        if key == "type":
            out["type"] = value.upper()
        elif key == "properties":
            out["properties"] = {k: _to_gemini_schema(v) for k, v in value.items()}
        elif key == "items":
            out["items"] = _to_gemini_schema(value)
        elif key in ("required", "enum", "description", "nullable"):
            out[key] = value
    return out


def _strict_schema(schema: dict) -> dict:
    """Schema per le risposte strutturate di Claude: ogni oggetto deve vietare i campi in più."""
    out = dict(schema)
    if "properties" in out:
        out["properties"] = {k: _strict_schema(v) for k, v in out["properties"].items()}
        out["additionalProperties"] = False
    if "items" in out:
        out["items"] = _strict_schema(out["items"])
    return out


class LLMError(RuntimeError):
    pass


async def _post_json(session: aiohttp.ClientSession, url: str, headers: dict, body: dict,
                     timeout: float, gate: Gate | None = None) -> tuple[int, dict]:
    """POST con nuovi tentativi sugli errori temporanei. Restituisce (stato, risposta)."""
    for delay in (*RETRY_DELAYS, None):
        block = await gate() if gate else None
        if block:
            raise LLMError(f"Foto non inviata: {block}")
        try:
            async with session.post(url, headers=headers, json=body,
                                    timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                status, text = r.status, await r.text()
                asked = r.headers.get("retry-after", "")
            if asked.isdigit() and delay is not None:
                delay = int(asked) if int(asked) <= MAX_RETRY_AFTER else None
        except aiohttp.ClientError as exc:
            if delay is None:
                raise LLMError(f"AI non raggiungibile: {type(exc).__name__}") from exc
        except asyncio.TimeoutError as exc:  # già attesa a lungo: non insisto
            raise LLMError("L'AI non ha risposto in tempo") from exc
        else:
            if status not in RETRY_STATUSES or delay is None:
                try:
                    data = json.loads(text)
                except ValueError:
                    data = {"error": text[:200]}
                return status, data if isinstance(data, dict) else {"error": data}
        await asyncio.sleep(delay)
    raise AssertionError("irraggiungibile")


def _parse_object(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise LLMError(f"Risposta AI non leggibile: {text[:200]!r}") from exc
    if not isinstance(data, dict):
        raise LLMError(f"Risposta AI inattesa: {text[:200]!r}")
    return data


class LLM:
    gate: Gate | None = None

    async def vision_json(self, system: str, prompt: str, images: list[bytes], schema: dict) -> dict:
        raise NotImplementedError

    async def chat(self, system: str, history: list[dict], tools: list[Tool], handler: ToolHandler) -> str:
        raise NotImplementedError


class GeminiLLM(LLM):
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    # Ragionamento ridotto al minimo per avere risposte rapide. I modelli Gemini 3 usano
    # thinkingLevel, i 2.5 thinkingBudget: provo nell'ordine e ricordo quello accettato.
    THINKING = [{"thinkingLevel": "low"}, {"thinkingBudget": 0}, None]

    def __init__(self, session: aiohttp.ClientSession, api_key: str, model: str, vision_model: str | None = None):
        self.session, self.key, self.model = session, api_key, model
        self.vision_model = vision_model or model
        self._thinking: dict[str, int] = {}  # per modello: ognuno accetta un formato diverso

    async def _post(self, body: dict, model: str | None = None, gate: Gate | None = None) -> dict:
        model = model or self.model
        while True:
            thinking = self.THINKING[self._thinking.get(model, 0)]
            payload = {**body, "store": False}  # le foto di casa non vanno conservate nei registri di Google
            gen = dict(payload.get("generationConfig", {}))
            if thinking:
                gen["thinkingConfig"] = thinking
            if gen:
                payload["generationConfig"] = gen
            status, data = await _post_json(
                self.session, self.URL.format(model=model),
                {"x-goog-api-key": self.key, "Content-Type": "application/json"}, payload, 120, gate)
            if status == 400 and thinking and "think" in json.dumps(data).lower():
                self._thinking[model] = self._thinking.get(model, 0) + 1
                log.info("Gemini non accetta %s, provo l'alternativa", thinking)
                continue
            if status >= 400:
                raise LLMError(f"Gemini {status}: {json.dumps(data)[:400]}")
            return data

    @staticmethod
    def _content(data: dict) -> dict:
        try:
            candidate = data["candidates"][0]
            if candidate.get("finishReason", "STOP") != "STOP":
                raise LLMError(f"Gemini si è interrotto: {candidate['finishReason']}")
            return candidate["content"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"Risposta Gemini senza contenuto: {json.dumps(data)[:400]}") from exc

    async def vision_json(self, system, prompt, images, schema):
        parts = [{"text": prompt}] + [
            {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(img).decode()}} for img in images
        ]
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": _to_gemini_schema(schema),
            },
        }
        try:
            data = await self._post(body, self.vision_model, self.gate)
        except LLMError as exc:
            if self.vision_model == self.model or " 404" not in f" {exc}":
                raise
            log.warning("Modello %s non disponibile, uso %s", self.vision_model, self.model)
            self.vision_model = self.model
            data = await self._post(body, self.model, self.gate)
        content = self._content(data)
        return _parse_object("".join(p.get("text", "") for p in content.get("parts", [])))

    async def chat(self, system, history, tools, handler):
        contents = [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["text"]}]}
            for m in history
        ]
        body: dict = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents}
        if tools:
            body["tools"] = [{"functionDeclarations": [
                {"name": t.name, "description": t.description,
                 # Gemini rifiuta un oggetto senza campi: per gli strumenti senza argomenti va omesso.
                 **({"parameters": _to_gemini_schema(t.parameters)} if t.parameters.get("properties") else {})}
                for t in tools
            ]}]
        for _ in range(MAX_TOOL_ROUNDS):
            content = self._content(await self._post(body))
            parts = content.get("parts", [])
            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not calls:
                return "".join(p.get("text", "") for p in parts).strip()
            # Il contenuto del modello va rimandato così com'è (contiene le thought signature).
            contents.append({"role": "model", "parts": parts})
            responses = []
            for call in calls:
                result = await handler(call["name"], call.get("args") or {})
                response = {"name": call["name"], "response": {"result": result}}
                if call.get("id"):
                    response["id"] = call["id"]
                responses.append({"functionResponse": response})
            contents.append({"role": "user", "parts": responses})
        return "Scusa, mi sono incartato: riprova a chiedermelo."


class AnthropicLLM(LLM):
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, session: aiohttp.ClientSession, api_key: str, model: str):
        self.session, self.key, self.model = session, api_key, model

    async def _post(self, body: dict, gate: Gate | None = None) -> dict:
        status, data = await _post_json(
            self.session, self.URL,
            {"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"}, body,
            90, gate)
        if status >= 400:
            raise LLMError(f"Anthropic {status}: {json.dumps(data)[:400]}")
        if data.get("stop_reason") not in ("end_turn", "tool_use", None):
            raise LLMError(f"Claude si è interrotto: {data['stop_reason']}")
        return data

    async def vision_json(self, system, prompt, images, schema):
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(img).decode()}}
            for img in images
        ] + [{"type": "text", "text": prompt}]
        body = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": [{"role": "user", "content": content}],
            "output_config": {"effort": "low",
                              "format": {"type": "json_schema", "schema": _strict_schema(schema)}},
        }
        data = await self._post(body, self.gate)
        return _parse_object("".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"))

    async def chat(self, system, history, tools, handler):
        messages = [{"role": m["role"], "content": m["text"]} for m in history]
        body: dict = {"model": self.model, "max_tokens": 4096, "system": system, "messages": messages,
                      "output_config": {"effort": "low"}}
        if tools:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                             for t in tools]
        for _ in range(MAX_TOOL_ROUNDS):
            data = await self._post(body)
            blocks = data.get("content", [])
            uses = [b for b in blocks if b.get("type") == "tool_use"]
            if not uses:
                return "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
            messages.append({"role": "assistant", "content": blocks})
            results = []
            for use in uses:
                result = await handler(use["name"], use.get("input") or {})
                results.append({"type": "tool_result", "tool_use_id": use["id"],
                                "content": json.dumps(result, ensure_ascii=False)})
            messages.append({"role": "user", "content": results})
        return "Scusa, mi sono incartato: riprova a chiedermelo."


class UnconfiguredLLM(LLM):
    """Senza chiave l'app parte lo stesso, così il pannello può dire cosa manca."""

    def __init__(self, reason: str):
        self.reason = reason

    async def vision_json(self, system, prompt, images, schema):
        raise LLMError(self.reason)

    async def chat(self, system, history, tools, handler):
        raise LLMError(self.reason)


def make_llm(session: aiohttp.ClientSession, cfg) -> LLM:
    if cfg.llm_provider == "anthropic":
        if not cfg.anthropic_api_key:
            return UnconfiguredLLM("Manca anthropic_api_key nelle opzioni")
        return AnthropicLLM(session, cfg.anthropic_api_key, cfg.anthropic_model)
    if not cfg.gemini_api_key:
        return UnconfiguredLLM("Manca gemini_api_key nelle opzioni")
    return GeminiLLM(session, cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_vision_model)
