"""Client minimale per Home Assistant: REST per stati, servizi e snapshot; WebSocket per gli eventi."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger("hup.ha")

EventHandler = Callable[[dict], Awaitable[None]]


class HAClient:
    def __init__(self, session: aiohttp.ClientSession):
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            self.api = "http://supervisor/core/api"
            self.ws_url = "ws://supervisor/core/websocket"
        else:  # sviluppo fuori da Home Assistant
            base = os.environ["HA_URL"].rstrip("/")
            token = os.environ["HA_TOKEN"]
            self.api = f"{base}/api"
            self.ws_url = base.replace("http", "ws", 1) + "/api/websocket"
        self.token = token
        self.session = session
        self._handlers: dict[str, list[EventHandler]] = {}
        self._tasks: set[asyncio.Task] = set()  # riferimenti forti: altrimenti i task possono sparire
        self._delay = 2

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    # ---------- REST ----------
    @staticmethod
    def _check(r: aiohttp.ClientResponse, what: str) -> None:
        """Al posto di raise_for_status: il repr di quell'errore contiene gli header, token compreso."""
        if r.status >= 400:
            raise RuntimeError(f"{what} -> {r.status}")

    async def get_state(self, entity_id: str) -> dict | None:
        async with self.session.get(f"{self.api}/states/{entity_id}", headers=self._headers,
                                    timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 404:
                return None
            self._check(r, entity_id)
            return await r.json()

    async def state(self, entity_id: str) -> str | None:
        s = await self.get_state(entity_id)
        return s["state"] if s else None

    async def call_service(self, domain: str, service: str, data: dict | None = None,
                           return_response: bool = False):
        url = f"{self.api}/services/{domain}/{service}"
        if return_response:
            url += "?return_response"
        async with self.session.post(url, headers=self._headers, json=data or {},
                                     timeout=aiohttp.ClientTimeout(total=60)) as r:
            if r.status >= 400:
                body = await r.text()
                raise RuntimeError(f"{domain}.{service} -> {r.status}: {body[:300]}")
            return await r.json()

    async def camera_snapshot(self, entity_id: str) -> bytes:
        async with self.session.get(f"{self.api}/camera_proxy/{entity_id}", headers=self._headers,
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
            self._check(r, entity_id)
            return await r.read()

    # ---------- WebSocket ----------
    def on(self, event_type: str, handler: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    async def run_events(self) -> None:
        """Resta collegato al WebSocket e smista gli eventi; si riconnette da solo."""
        while True:
            try:
                await self._ws_session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("WebSocket HA caduto (%s), riprovo tra %ss", exc, self._delay)
            await asyncio.sleep(self._delay)
            self._delay = min(self._delay * 2, 10)

    async def _ws_auth(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        msg = await ws.receive_json()
        if msg.get("type") == "auth_required":
            await ws.send_json({"type": "auth", "access_token": self.token})
            msg = await ws.receive_json()
        if msg.get("type") != "auth_ok":
            raise RuntimeError(f"autenticazione WebSocket fallita: {msg}")

    async def heard_voice(self, satellite: str) -> bool:
        """False solo se l'ascolto appena finito su quel satellite si è chiuso senza che nessuno parlasse.

        In quel caso il riconoscimento vocale riceve lo stesso l'audio e può inventare una frase."""
        async with asyncio.timeout(5), self.session.ws_connect(self.ws_url) as ws:
            await self._ws_auth(ws)
            sent = 0

            async def ask(kind: str, **data) -> dict:
                nonlocal sent
                sent += 1
                await ws.send_json({"id": sent, "type": f"assist_pipeline/{kind}", **data})
                msg = await ws.receive_json()
                if not msg.get("success"):
                    raise RuntimeError(f"{kind} -> {msg.get('error')}")
                return msg["result"]

            runs = []
            for p in (await ask("pipeline/list"))["pipelines"]:
                for run in (await ask("pipeline_debug/list", pipeline_id=p["id"]))["pipeline_runs"]:
                    started = datetime.fromisoformat(run["timestamp"])
                    if (datetime.now(timezone.utc) - started).total_seconds() < 180:  # Gemini a volte tarda più di un minuto
                        runs.append((started, p["id"], run["pipeline_run_id"]))
            for _, pipeline, run_id in sorted(runs, reverse=True):
                events = (await ask("pipeline_debug/get", pipeline_id=pipeline, pipeline_run_id=run_id))["events"]
                if not events or (satellite and (events[0]["data"] or {}).get("satellite_id") != satellite):
                    continue
                types = {e["type"] for e in events}
                return "stt-vad-end" not in types or "stt-vad-start" in types
        return True

    async def _ws_session(self) -> None:
        async with self.session.ws_connect(self.ws_url, heartbeat=30) as ws:
            await self._ws_auth(ws)
            self._delay = 2
            for i, ev in enumerate(self._handlers, start=1):
                await ws.send_json({"id": i, "type": "subscribe_events", "event_type": ev})
            log.info("Collegato agli eventi di Home Assistant: %s", ", ".join(self._handlers))
            async for raw in ws:
                if raw.type != aiohttp.WSMsgType.TEXT:
                    if raw.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                data = json.loads(raw.data)
                if data.get("type") != "event":
                    continue
                event = data["event"]
                etype = event.get("event_type")
                if etype != "state_changed":
                    log.info("Evento ricevuto: %s", etype)
                for h in self._handlers.get(etype, []):
                    task = asyncio.create_task(self._safe(h, event))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _safe(handler: EventHandler, event: dict) -> None:
        try:
            await handler(event)
        except Exception:  # noqa: BLE001
            log.exception("Errore nel gestire l'evento %s", event.get("event_type"))
