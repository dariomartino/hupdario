"""Il cervello: decide quando guardare, cosa proporre, come e dove parlare con Dario."""
from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import datetime
from statistics import median
from typing import Awaitable, Callable

from PIL import Image

from . import prompts
from .config import Config, Room
from .llm import LLM, LLMError, Tool
from .memory import OPEN_STATUSES, PENDING_STATUSES, QUEUED, Memory, Task

log = logging.getLogger("hup.brain")

ESITI = ("fatto", "lo_faccio", "dopo", "prossimo", "non_serve", "altro")
# Dopo un "sì, lo faccio" ricontrollo con la telecamera dopo questo tempo, senza insistere prima.
DOING_CHECK_MINUTES = 10
# Differenza massima di una zona (0-255) sotto la quale la stanza si considera invariata.
# shortcut: soglia scelta su immagini sintetiche, da ritarare con foto vere delle telecamere.
SAME_SCENE_THRESHOLD = 15.0
# Anche se sembra invariata, ogni tanto la guardo comunque: la soglia può non vedere oggetti piccoli.
FULL_CHECK_SECONDS = 3 * 3600
# Un compito ancora in sospeso dopo un giorno si chiude da solo, in silenzio.
TASK_MAX_AGE_SECONDS = 24 * 3600
RETRY_SECONDS = 300
DIALOG_MAX_SECONDS = 120
ASKED_SECONDS = 180  # per quanto rispondo dall'Echo da cui Dario ha chiesto

TextSender = Callable[[str], Awaitable[None]]
PhotoSender = Callable[[bytes, str], Awaitable[None]]


def thumb(img: bytes) -> list[int]:
    """Impronta 32x32 in scala di grigi, per capire se la stanza è cambiata senza chiamare l'AI."""
    with Image.open(io.BytesIO(img)) as im:
        return list(im.convert("L").resize((32, 32)).tobytes())


def shrink(img: bytes, max_side: int = 1280) -> bytes:
    """Riduce la foto prima di mandarla all'AI: molto più veloce e costa meno, i dettagli bastano."""
    with Image.open(io.BytesIO(img)) as im:
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=80)
        return out.getvalue()


def thumb_diff(a: list[int] | None, b: list[int] | None) -> float:
    """La zona che è cambiata di più, a parità di luce: un oggetto conta, una nuvola no."""
    if not a or not b or len(a) != len(b):
        return 255.0
    gain = max(median(a), 1) / max(median(b), 1)
    return max(abs(x - y * gain) for x, y in zip(a, b))


def clean(text, limit: int = 300) -> str:
    """Testo ricavato da una foto: una riga sola, breve e senza virgolette, prima di darlo ad altri assistenti."""
    return " ".join(str(text or "").split()).replace('"', "'")[:limit]


def valid_check(result) -> dict:
    """Una risposta incompleta dell'AI non deve passare per "tutto in ordine"."""
    if not (isinstance(result, dict) and isinstance(result.get("immagine_utile"), bool)
            and isinstance(result.get("verifiche"), list) and isinstance(result.get("nuovo_compito"), dict)):
        raise LLMError(f"Risposta AI incompleta: {str(result)[:200]}")
    return result


class Brain:
    def __init__(self, cfg: Config, ha, llm: LLM, mem: Memory, clock=time.time):
        self.cfg, self.ha, self.llm, self.mem, self.clock = cfg, ha, llm, mem, clock
        self.telegram_text: TextSender | None = None
        self.telegram_photo: PhotoSender | None = None
        self._lock: dict[str, asyncio.Lock] = {r.name: asyncio.Lock() for r in cfg.rooms}
        self._chat_lock = asyncio.Lock()
        self._dialog_lock = asyncio.Lock()
        self._motion_due: dict[str, float] = {}
        self._asked_from: tuple[str, float] = ("", 0.0)  # Echo da cui è arrivata l'ultima richiesta
        self._last_sat = ""  # Echo dell'ultimo dialogo
        self._current_id = ""  # compito di cui ho parlato per ultimo
        self._voice_wait: dict[str, float] = {}  # task_id -> scadenza attesa risposta vocale
        self._before: dict[str, bytes] = {}  # task_id -> foto di quando l'ho proposto (solo in memoria)
        self._bg: set[asyncio.Task] = set()
        self._seen: dict[str, float] = {}  # stanza -> quando la telecamera ha visto Dario
        llm.gate = self.camera_block  # ricontrollato prima di ogni invio di foto, anche nei nuovi tentativi
        self._startup_cleanup()

    def _startup_cleanup(self) -> None:
        """Allinea la memoria alla configurazione, che può essere cambiata dall'ultimo avvio."""
        names = {r.name for r in self.cfg.rooms}
        for t in self.mem.open_tasks() + self.mem.queued_tasks():
            if t.room not in names:
                self.mem.update_task(t.id, status="annullato", next_action_at=self.clock())
                self.mem.log("annullati", f"La stanza non c'è più: {t.text}", t.room)
        for room in self.cfg.rooms:
            base = self.mem.get(f"goal_base:{room.name}")
            if base is not None and base != room.goal:  # l'ultima modifica è quella nelle opzioni: vince lei
                self.reset_goal(room)
            elif base is None and self.goal_changed(room):
                self.mem.set(f"goal_base:{room.name}", room.goal)

    # ------------------------------------------------------------------ utilità
    def now_dt(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), self.cfg.tz)

    def now_text(self) -> str:
        giorni = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
        d = self.now_dt()
        return f"{giorni[d.weekday()]} {d:%d/%m %H:%M}"

    def in_quiet_hours(self) -> bool:
        t = self.now_dt().time()
        start, end = self.cfg.quiet_start, self.cfg.quiet_end
        if start == end:
            return False
        if start < end:
            return start <= t < end
        return t >= start or t < end

    async def availability(self) -> tuple[bool, str]:
        if getattr(self.llm, "reason", None):
            return False, self.llm.reason
        if await self.ha.state(self.cfg.person_entity) != "home":
            return False, "Dario è fuori casa"
        block = await self.camera_block()
        if block:
            return False, block
        if self.cfg.sleep_entity and await self.ha.state(self.cfg.sleep_entity) == "on":
            return False, "Dario sta dormendo"
        if self.in_quiet_hours():
            return False, "fascia di silenzio"
        return True, "attivo, Dario è in casa e sveglio"

    async def camera_block(self, room: Room | None = None) -> str | None:
        """Perché adesso non si può guardare, oppure None. Nel dubbio non si guarda."""
        if not await self.system_on():
            return "Pulizie mode non è acceso"
        if await self.privacy_on():
            return "le telecamere sono in privacy (o non riesco a leggere l'interruttore)"
        if room and not await self.camera_ok(room):
            return f"la telecamera di {room.name} non è raggiungibile"
        return None

    async def _number(self, entity: str | None, fallback: int) -> int:
        """Valore regolabile da Home Assistant (input_number), con ripiego sulle opzioni dell'app."""
        if entity:
            try:
                value = await self.ha.state(entity)
                if value not in (None, "unknown", "unavailable"):
                    return int(float(value))
            except Exception:  # noqa: BLE001
                pass
        return fallback

    async def postpone_minutes(self) -> int:
        return await self._number(self.cfg.postpone_entity, self.cfg.postpone_minutes)

    async def max_open_tasks(self) -> int:
        return await self._number(self.cfg.max_tasks_entity, self.cfg.max_open_tasks)

    async def system_on(self) -> bool:
        """Interruttore generale (Pulizie mode): spento = telecamere spente e assistente fermo."""
        if not self.cfg.system_entity:
            return True
        return await self.ha.state(self.cfg.system_entity) == "on"

    async def privacy_on(self) -> bool:
        return bool(self.cfg.privacy_entity) and await self.ha.state(self.cfg.privacy_entity) != "off"

    async def camera_ok(self, room: Room) -> bool:
        # A presa spenta molte telecamere restano "idle": guardo anche l'interruttore che le alimenta.
        if self.cfg.camera_power_entity and await self.ha.state(self.cfg.camera_power_entity) == "off":
            return False
        return await self.ha.state(room.camera) not in (None, "unavailable", "unknown")

    def goal(self, room: Room) -> str:
        return self.mem.goal(room.name, room.goal)

    def goal_changed(self, room: Room) -> bool:
        return self.goal(room) != room.goal

    def set_goal(self, room: Room, text: str) -> None:
        self.mem.set_goal(room.name, text)
        self.mem.set(f"goal_base:{room.name}", room.goal)

    def reset_goal(self, room: Room) -> None:
        self.mem.reset_goal(room.name)
        self.mem.set(f"goal_base:{room.name}", None)

    def rooms(self) -> list[Room]:
        """Le stanze in ordine di priorità; quelle mai ordinate restano in fondo, come nelle opzioni."""
        order = self.mem.get("room_order") or []
        return sorted(self.cfg.rooms, key=lambda r: order.index(r.name) if r.name in order else len(order))

    def set_priority(self, first: list[Room]) -> list[str]:
        """Mette queste stanze davanti alle altre, nell'ordine dato."""
        names = list(dict.fromkeys([r.name for r in first] + [r.name for r in self.rooms()]))
        self.mem.set("room_order", names)
        self.mem.log("priorità", ", ".join(names))
        return names

    def raise_priority(self, room: Room) -> None:
        """Un posto più su."""
        rooms = self.rooms()
        i = rooms.index(room)
        if i:
            rooms[i - 1], rooms[i] = rooms[i], rooms[i - 1]
            self.set_priority(rooms)

    def _last_check(self, room: str) -> float:
        return float(self.mem.get(f"last_check:{room}", 0))

    # ------------------------------------------------------------------ ciclo principale
    async def tick(self) -> None:
        now = self.clock()
        if not self._dialog_lock.locked():
            await self._restore_pipeline()  # solo se l'app si è fermata a metà di un dialogo
        available, reason = await self.availability()
        if not available:
            # Chi non ha risposto a voce prima della pausa non va disturbato sul telefono.
            self._voice_wait = {tid: end for tid, end in self._voice_wait.items() if end > now}
            if self.mem.get("last_unavailable_reason") != reason:
                self.mem.set("last_unavailable_reason", reason)
                self.mem.log("pausa", f"In pausa: {reason}")
            return
        if self.mem.get("last_unavailable_reason"):
            self.mem.set("last_unavailable_reason", None)
            self.mem.log("pausa", "Di nuovo attivo")
        await self._voice_timeouts(now)
        for t in self.mem.open_tasks():
            if now - t.created_at > TASK_MAX_AGE_SECONDS and t.next_action_at <= now and t.id not in self._voice_wait:
                await self._close(t, "fatto_dichiarato" if t.status == "da_verificare" else "lasciato")
                self.mem.log("lasciato", f"In sospeso da troppo tempo: {t.text}", t.room)
        await self._tick_queue(now)
        for room in self.rooms():
            try:
                await self._tick_room(room, now)
            except Exception as exc:  # noqa: BLE001  una stanza in errore non ferma le altre
                log.warning("Controllo %s non riuscito: %r", room.name, exc)
                self.mem.log("errore", f"Controllo non riuscito: {exc!r}"[:300], room.name)
                self._retry_later(room)

    async def _tick_queue(self, now: float) -> None:
        """Riprende un compito dalla coda quando c'è posto: lo ricontrolla con la foto e, se serve, lo ricorda."""
        for t in self.mem.queued_tasks():
            if now - t.created_at > TASK_MAX_AGE_SECONDS:
                await self._close(t, "lasciato")
                self.mem.log("lasciato", f"In coda da troppo tempo: {t.text}", t.room)
        if await self._blocking_tasks() >= await self.max_open_tasks():
            return
        for room in self.rooms():
            due = [t for t in self.mem.queued_tasks(room.name) if t.next_action_at <= now]
            if due and await self.camera_ok(room):
                self.mem.update_task(due[0].id, status="aperto", next_action_at=now)
                return

    def _retry_later(self, room: Room) -> None:
        """Dopo un errore riprovo tra qualche minuto, non a raffica."""
        now = self.clock()
        self.mem.set(f"last_check:{room.name}", now)
        for t in self.mem.open_tasks(room.name):
            if t.next_action_at <= now:
                self.mem.update_task(t.id, next_action_at=now + RETRY_SECONDS)

    async def _tick_room(self, room: Room, now: float) -> None:
        if not await self.camera_ok(room):
            return
        due_tasks = [t for t in self.mem.open_tasks(room.name)
                     if t.next_action_at <= now and t.id not in self._voice_wait]
        since_last = now - self._last_check(room.name)
        motion_at = self._motion_due.get(room.name)
        if due_tasks:
            await self.check_room(room, "verifica")
        elif since_last < self.cfg.min_minutes_between_checks * 60:
            return
        elif motion_at and motion_at <= now:
            self._motion_due.pop(room.name, None)
            await self.check_room(room, "movimento")
        elif since_last >= self.cfg.check_interval_minutes * 60:
            await self.check_room(room, "periodico")

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Errore nel ciclo principale")
            await asyncio.sleep(30)

    # ------------------------------------------------------------------ controllo stanza
    async def check_room(self, room: Room, reason: str, force: bool = False, announce: bool = True) -> dict:
        async with self._lock[room.name]:
            return await self._check_room(room, reason, force, announce)

    async def _blocking_tasks(self) -> int:
        """Compiti aperti che contano per il limite: non quelli che adesso non posso verificare."""
        rooms = [self.cfg.room(t.room) for t in self.mem.open_tasks()]
        return sum([1 for r in rooms if r and await self.camera_ok(r)])

    async def _snapshot(self, room: Room) -> bytes | None:
        """Una foto, oppure None se non riesce. Prima di ogni tentativo ricontrolla di poter guardare."""
        for attempt in range(3):  # le telecamere RTSP a volte non danno subito il fotogramma
            if attempt:
                await asyncio.sleep(3 * attempt)
            if await self.camera_block(room):
                return None
            try:
                img = await self.ha.camera_snapshot(room.camera)
            except Exception as exc:  # noqa: BLE001
                log.warning("Snapshot %s non riuscito: %r", room.name, exc)
                continue
            # La privacy può essere stata attivata durante lo scatto: in quel caso la foto si butta.
            return None if await self.camera_block() else img
        return None

    async def _check_room(self, room: Room, reason: str, force: bool, announce: bool) -> dict:
        now = self.clock()
        block = await self.camera_block(room)
        if block:
            return {"esito": "errore", "dettaglio": block}
        open_tasks = self.mem.open_tasks(room.name)
        allow_new = force or await self._blocking_tasks() < await self.max_open_tasks()
        if not open_tasks and not allow_new:
            # Ci sono già abbastanza compiti aperti in casa: non serve nemmeno guardare.
            self.mem.set(f"last_check:{room.name}", now)
            return {"esito": "in_attesa", "dettaglio": "troppi compiti già aperti in casa"}
        if not open_tasks and not force and self.mem.queued_tasks(room.name):
            self.mem.set(f"last_check:{room.name}", now)
            return {"esito": "in_attesa", "dettaglio": "c'è già un compito in coda per questa stanza"}
        log.info("Guardo %s (%s)", room.name, reason)
        img = await self._snapshot(room)
        if img is None:
            self.mem.log("errore", "Snapshot non riuscito", room.name)
            self._retry_later(room)
            return {"esito": "errore", "dettaglio": await self.camera_block(room) or "snapshot non riuscito"}
        fp = thumb(img)
        diff = thumb_diff(self.mem.get(f"thumb:{room.name}"), fp)
        self.mem.set(f"last_check:{room.name}", now)
        any_due = any(t.next_action_at <= now for t in open_tasks)
        recent = now - float(self.mem.get(f"last_analysis:{room.name}", 0)) < FULL_CHECK_SECONDS
        if not force and not any_due and recent and diff < SAME_SCENE_THRESHOLD:
            log.info("%s invariata (diff %.1f), salto l'analisi", room.name, diff)
            return {"esito": "invariata"}

        photo = shrink(img)
        before = self._before.get(open_tasks[0].id) if len(open_tasks) == 1 else None
        t0 = time.monotonic()
        result = valid_check(await self.llm.vision_json(
            prompts.check_system(self.cfg.assistant_name, self.cfg.personality),
            prompts.check_prompt(
                room.name, self.goal(room), self.mem.rules(room.name), [t.as_dict() for t in open_tasks],
                [t.as_dict() for t in self.mem.recent_closed(room.name)], self.now_text(), before=bool(before)),
            [before, photo] if before else [photo],
            prompts.CHECK_SCHEMA,
        ))
        log.info("Controllo %s (%s, AI %.1fs)", room.name, reason, time.monotonic() - t0)
        # Mentre l'AI guardava può essere cambiato tutto: privacy, uscita di casa, ora di dormire.
        paused = await self.camera_block()
        if not paused and not force:
            available, why = await self.availability()
            paused = None if available else why
        if paused:
            return {"esito": "errore", "dettaglio": paused}

        if result.get("persona_presente"):
            self._seen[room.name] = now
        useful = result["immagine_utile"]
        if useful:
            self.mem.set(f"thumb:{room.name}", fp)
            self.mem.set(f"last_analysis:{room.name}", now)
        else:
            self.mem.log("controllo", "Immagine non utilizzabile", room.name)
        await self._apply_verdicts(open_tasks, result["verifiche"] if useful else [], now)
        if len(self.mem.open_tasks(room.name)) < len(open_tasks):  # chiuso adesso: al prossimo giro guardo di nuovo
            self.mem.set(f"thumb:{room.name}", None)
        if not useful:
            return {"esito": "immagine_non_utile"}

        new = result["nuovo_compito"]
        # Mentre l'AI guardava può essere nato un compito in un'altra stanza.
        allow_new = force or await self._blocking_tasks() < await self.max_open_tasks()
        if reason == "proposta":
            allow_new = not any(t.status == "aperto" for t in self.mem.open_tasks())
        if not open_tasks and allow_new and new.get("presente") and new.get("compito"):
            task = self.mem.add_task(room.name, clean(new["compito"]), now + self.cfg.reminder_minutes * 60)
            self._before[task.id] = photo
            self.mem.log("nuovo", task.text, room.name)
            message = clean(new.get("messaggio")) or task.text
            if announce and not await self._say(task, message, interactive=True) and (
                    self.mem.task(task.id).next_action_at == task.next_action_at):
                self.mem.update_task(task.id, next_action_at=now + RETRY_SECONDS)
            return {"esito": "nuovo_compito", "compito": task.text, "task_id": task.id, "messaggio": message,
                    "descrizione": result.get("descrizione")}
        if not open_tasks:
            self.mem.log("controllo", f"Tutto ok: {clean(result.get('descrizione'))}", room.name)
        return {"esito": "ok", "descrizione": result.get("descrizione"),
                "compiti_aperti": [t.as_dict() for t in self.mem.open_tasks(room.name)]}

    async def _apply_verdicts(self, tasks: list[Task], verdicts: list, now: float) -> None:
        by_id = {str(v.get("task_id", "")).strip().lower(): v for v in verdicts if isinstance(v, dict)}
        for task in tasks:
            if self.mem.task(task.id) != task:
                continue  # Dario ha risposto mentre l'AI guardava: vale la sua risposta
            v = by_id.get(task.id)
            if v is None and len(tasks) == len(by_id) == 1:  # un compito, un verdetto: l'AI ha sbagliato solo il codice
                v = next(iter(by_id.values()))
            v = v or {}
            due = task.next_action_at <= now
            if v.get("esito") == "fatto":
                await self._close(task, "fatto")
                self.mem.log("completato", task.text, task.room)
                await self._say(task, clean(v.get("messaggio")) or "Perfetto, grazie!", interactive=False)
            elif not due:
                continue
            elif task.status == "da_verificare":
                # Dario dice di averlo fatto: mi fido di lui, anche se dalla telecamera non sembra.
                await self._close(task, "fatto_dichiarato")
                self.mem.log("completato", f"{task.text} (lo dice Dario, dalla foto non risulta)", task.room)
            elif v.get("esito") == "non_fatto":
                await self._remind(task, clean(v.get("messaggio")) or f"Ti ricordo: {task.text}")
            else:  # non si vede, o l'AI non si è espressa: riprovo più tardi senza disturbare
                self.mem.update_task(task.id, next_action_at=now + self.cfg.reminder_minutes * 60)

    async def _close(self, task: Task, status: str, note: str | None = None) -> None:
        self.mem.update_task(task.id, status=status, next_action_at=self.clock(), note=note or task.note)
        self._voice_wait.pop(task.id, None)
        self._before.pop(task.id, None)
        self.mem.set(f"thumb:{task.room}", None)  # così il prossimo controllo guarda se c'è altro da fare
        await self._clear_notification(task)

    async def _clear_notification(self, task: Task) -> None:
        if task.channel == "app" and self.cfg.notify_service:
            await self._fire(*self.cfg.notify_service.split(".", 1),
                             {"message": "clear_notification", "data": {"tag": f"hup_{task.id}"}})

    async def _remind(self, task: Task, message: str) -> None:
        now = self.clock()
        if task.reminders >= self.cfg.max_reminders:
            await self._close(task, "lasciato")
            self.mem.log("lasciato", f"Lascio perdere: {task.text}", task.room)
            return
        reminded = self.mem.update_task(task.id, reminders=task.reminders + 1,
                                        next_action_at=now + self.cfg.reminder_minutes * 60)
        self.mem.log("promemoria", message, task.room)
        if not await self._say(reminded, message, interactive=True) and (
                self.mem.task(task.id).next_action_at == reminded.next_action_at):
            self.mem.update_task(task.id, reminders=task.reminders, next_action_at=now + RETRY_SECONDS)

    async def suggest(self, announce: bool = True) -> dict:
        """Una sola cosa da fare adesso: quella già in sospeso, o la prima che trovo guardando le stanze."""
        for t in self.mem.open_tasks():
            if t.status == "aperto":
                if announce:
                    await self._say(t, f"C'è ancora questo da fare: {t.text.rstrip('. ')}. Ci pensi tu?", interactive=True)
                return {"esito": "gia_aperto", "compito": t.as_dict()}
        problem = await self.camera_block()
        if problem:
            return {"esito": "errore", "dettaglio": problem}
        looked = False
        waiting = {t.room for t in self.mem.queued_tasks()}
        for room in [r for r in self.rooms() if r.name not in waiting]:
            try:
                res = await self.check_room(room, "proposta", force=True, announce=announce)
            except Exception as exc:  # noqa: BLE001
                res = {"esito": "errore", "dettaglio": str(exc)}
            if res["esito"] == "nuovo_compito":
                return {**res, "stanza": room.name}
            pending = [t.as_dict() for t in self.mem.open_tasks() if t.status == "aperto"]
            if pending:  # nato nel frattempo per un'altra strada
                return {"esito": "gia_aperto", "compito": pending[0]}
            if res["esito"] == "ok":
                looked = True
            else:
                problem = f"{room.name}: {res.get('dettaglio', res['esito'])}"
        queued = self.mem.queued_tasks()
        if queued:
            t = self.mem.update_task(queued[0].id, status="aperto",
                                     next_action_at=self.clock() + self.cfg.reminder_minutes * 60)
            if announce:
                await self._say(t, f"Non vedo altro di nuovo. In coda c'è: {t.text.rstrip('. ')}. Ci pensi tu?",
                                interactive=True)
            return {"esito": "gia_aperto", "compito": t.as_dict()}
        if not looked:
            return {"esito": "errore", "dettaglio": problem or "nessuna stanza da guardare"}
        return {"esito": "ok", "dettaglio": "tutto in ordine nelle stanze che riesco a vedere", "problemi": problem}

    def current_task(self) -> Task | None:
        """Il compito a cui Dario si riferisce quando dice solo "fatto" o "prossimo"."""
        tasks = [t for t in self.mem.open_tasks() if t.status == "aperto"]
        return next((t for t in tasks if t.id == self._current_id), tasks[-1] if tasks else None)

    async def next_task(self, task: Task | None = None, announce: bool = True) -> dict:
        """Mette in coda il compito attuale e ne propone un altro."""
        problem = await self.camera_block()
        if problem:
            return {"esito": "errore", "dettaglio": problem}
        task = task or self.current_task()
        if task and task.status == "aperto":
            self._voice_wait.pop(task.id, None)
            self.mem.update_task(task.id, status=QUEUED, reminders=0,
                                 next_action_at=self.clock() + await self.postpone_minutes() * 60)
            self.mem.log("in coda", task.text, task.room)
            await self._clear_notification(task)
        return await self.suggest(announce)

    async def _tell_suggestion(self, coro) -> None:
        """Una proposta chiesta a voce: se non c'è niente da proporre, lo dice."""
        try:
            res = await coro
        except Exception as exc:  # noqa: BLE001
            log.warning("Proposta non riuscita: %r", exc)
            res = {"esito": "errore", "dettaglio": "qualcosa non ha funzionato"}
        if res["esito"] == "ok":
            await self._announce("Ho dato un'occhiata: è tutto in ordine.")
        elif res["esito"] == "errore":
            await self._announce(f"Adesso non riesco a guardare: {res['dettaglio']}.")

    # ------------------------------------------------------------------ consegna messaggi
    async def _recent(self, entity: str | None) -> tuple[bool, float] | None:
        """(movimento in corso, da quando): il più grande è il posto dove Dario è arrivato per ultimo."""
        if not entity:
            return None
        st = await self.ha.get_state(entity)
        if not st or st["state"] not in ("on", "off"):
            return None
        active, changed = st["state"] == "on", datetime.fromisoformat(st["last_changed"]).timestamp()
        if active or self.clock() - changed <= self.cfg.voice_presence_minutes * 60:
            return active, changed
        return None

    async def _usable(self, entity: str | None) -> bool:
        if not entity:
            return False
        if entity.startswith("notify."):
            return True  # i servizi notify non hanno stato: in caso di errore ripiego sull'app
        if entity.startswith("assist_satellite."):
            return await self.ha.state(entity) == "idle"  # se sta già parlando o ascoltando non lo interrompo
        return await self.ha.state(entity) not in (None, "unavailable", "unknown")

    AUTO, PHONE_ONLY = "Automatico", "Solo telefono"

    def speaker_options(self) -> list[str]:
        return [self.AUTO, self.PHONE_ONLY] + [s.name for s in self.cfg.speakers]

    async def sync_speaker_select(self) -> None:
        """Tiene allineate le voci del selettore in Home Assistant con gli altoparlanti configurati."""
        if not self.cfg.speaker_select:
            return
        try:
            state = await self.ha.get_state(self.cfg.speaker_select)
            if state and state.get("attributes", {}).get("options") == self.speaker_options():
                return
            await self.ha.call_service("input_select", "set_options", {
                "entity_id": self.cfg.speaker_select, "options": self.speaker_options()})
        except Exception as exc:  # noqa: BLE001
            log.warning("Selettore altoparlante non aggiornato: %s", exc)

    async def on_ha_started(self, _event: dict) -> None:
        await self.sync_speaker_select()

    @staticmethod
    def _kind(entity: str) -> str:
        return "satellite" if entity.startswith("assist_satellite.") else "speaker"

    async def locate(self) -> tuple[str, str] | None:
        """Dove parlare a Dario: ("satellite", entità) o ("speaker", entità).

        Se nel selettore ha scelto un altoparlante preciso, uso quello; altrimenti lo cerco io.
        """
        if not (await self.availability())[0]:
            return None  # di notte, in privacy o fuori casa niente voce, nemmeno su richiesta
        if self.cfg.speaker_select:
            choice = await self.ha.state(self.cfg.speaker_select)
            if choice == self.PHONE_ONLY:
                return None
            chosen = next((s for s in self.cfg.speakers if s.name == choice), None)
            if chosen and await self._usable(chosen.entity):
                return self._kind(chosen.entity), chosen.entity
        return await self._locate_auto()

    async def _locate_auto(self) -> tuple[str, str] | None:
        sat, when = self._asked_from
        if sat and self.clock() - when <= ASKED_SECONDS:  # ha appena parlato da lì
            for _ in range(15):  # l'Echo può stare ancora finendo la sua risposta
                if await self._usable(sat):
                    return "satellite", sat
                if await self.ha.state(sat) in (None, "unavailable", "unknown"):
                    break
                await asyncio.sleep(1)
        places: list[tuple[tuple[bool, float], list[str]]] = []
        for sat in self.cfg.satellites:
            for sensor in sat.motion:
                when = await self._recent(sensor)
                if when:
                    places.append((when, [sat.entity]))
        horizon = self.cfg.voice_presence_minutes * 60
        for room in self.cfg.rooms:
            times = [await self._recent(room.motion)]
            seen = self._seen.get(room.name)
            if seen and self.clock() - seen <= horizon:
                times.append((False, seen))
            when = max((t for t in times if t), default=None)
            if when:
                places.append((when, [e for e in (room.satellite, room.speaker) if e]))
        if not places:
            return None
        latest = max(when for when, _ in places)
        # Se dove si trova adesso non c'è modo di parlargli, meglio il telefono che un'altra stanza.
        for entity in [e for when, entities in places if when == latest for e in entities]:
            if await self._usable(entity):
                return self._kind(entity), entity
        return None

    async def _say(self, task: Task, message: str, interactive: bool) -> bool:
        """Consegna il messaggio dove Dario si trova. False se nessun canale ha funzionato."""
        if interactive:
            self._current_id = task.id
        try:
            where = await self.locate()
        except Exception as exc:  # noqa: BLE001
            log.warning("Non riesco a capire dove si trova Dario: %r", exc)
            where = None
        if where and where[0] == "satellite" and not self._voice_wait:  # un dialogo alla volta
            if interactive:
                self._voice_wait[task.id] = self.clock() + self.cfg.voice_reply_timeout_minutes * 60
            self._spawn(self._voice(where[1], task, message, interactive))
            return True
        spoke = bool(where) and where[0] == "speaker" and await self._speak(where[1], message)
        if spoke:
            self.mem.log("voce", message, task.room)
            if not interactive:
                return True
            # L'altoparlante non ascolta: la risposta arriva dai pulsanti della notifica.
        return await self._app(task, message, interactive) or spoke

    async def _speak(self, speaker: str, message: str) -> bool:
        try:
            if speaker.startswith("notify."):
                await self.ha.call_service("notify", speaker.split(".", 1)[1],
                                           {"message": message, "data": {"type": "announce"}})
            else:
                await self.ha.call_service("tts", "speak", {"entity_id": self.cfg.tts_entity,
                                                            "media_player_entity_id": speaker,
                                                            "message": message})
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Altoparlante %s non disponibile: %s", speaker, exc)
            return False

    async def _voice(self, sat: str, task: Task, message: str, interactive: bool) -> None:
        if not interactive:
            await self._talk(sat, task, message, interactive)
            return
        async with self._dialog_lock:
            swapped = await self._ai_pipeline(sat)
            try:
                await self._talk(sat, task, message, interactive)
                if swapped:
                    await self._dialog_end(sat)
            finally:
                await self._restore_pipeline()

    async def _ai_pipeline(self, sat: str) -> bool:
        """Chi risponde a Hup è il primo assistente dell'Echo: per il dialogo ci vuole quello con l'AI."""
        select = f"select.{sat.split('.', 1)[-1].removesuffix('_assist_satellite')}_assistant"
        wanted = self.cfg.reply_pipeline
        try:
            before = await self.ha.state(select)
            if wanted.lower() in ("", "none") or before in (None, "unavailable", "unknown", wanted):
                return False
            self.mem.set("pipeline_restore", [select, before])
            await self.ha.call_service("select", "select_option", {"entity_id": select, "option": wanted})
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Assistente per le risposte non impostato: %s", exc)
            return False

    async def _dialog_end(self, sat: str) -> None:
        """Aspetta che l'Echo resti fermo tre secondi: tra una fase e l'altra passa un attimo da idle."""
        still = 0
        for _ in range(DIALOG_MAX_SECONDS):
            await asyncio.sleep(1)
            still = still + 1 if await self.ha.state(sat) == "idle" else 0
            if still == 3:
                return

    async def _restore_pipeline(self) -> None:
        saved = self.mem.get("pipeline_restore")
        if not saved:
            return
        select, before = saved
        try:
            now = await self.ha.state(select)
            if now in (None, "unavailable", "unknown"):
                return  # Echo scollegato: riprovo al prossimo giro
            if now == self.cfg.reply_pipeline:
                await self.ha.call_service("select", "select_option", {"entity_id": select, "option": before})
            self.mem.set("pipeline_restore", None)
        except Exception as exc:  # noqa: BLE001
            log.warning("Assistente dell'Echo non ripristinato, riprovo: %s", exc)

    async def _talk(self, sat: str, task: Task, message: str, interactive: bool) -> None:
        if interactive:
            self._last_sat = sat
            service, data = "start_conversation", {
                "entity_id": sat,
                "start_message": message,
                "extra_system_prompt": prompts.voice_context(
                    self.cfg.assistant_name, self.cfg.personality, task.id, task.room, task.text, message,
                    self.cfg.feedback_script.split(".", 1)[-1]),
                "preannounce": True,
            }
        else:
            service, data = "announce", {"entity_id": sat, "message": message, "preannounce": True}
        try:
            await self.ha.call_service("assist_satellite", service, data)
        except asyncio.TimeoutError:  # la chiamata dura quanto il dialogo: probabilmente sta ancora parlando
            log.info("%s non ha ancora confermato la fine del messaggio", sat)
        except Exception as exc:  # noqa: BLE001
            log.warning("Voce non disponibile (%s)", exc)
            if interactive and self._voice_wait.pop(task.id, None) is None:
                return  # ha già risposto
            await self._app(task, message, interactive)
            return
        self.mem.log("voce", message, task.room)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _fire(self, domain: str, service: str, data: dict) -> None:
        try:
            await self.ha.call_service(domain, service, data)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s.%s non riuscito: %s", domain, service, exc)

    async def _app(self, task: Task, message: str, interactive: bool) -> bool:
        if self.cfg.notify_service:
            room = self.cfg.room(task.room)
            data: dict = {"tag": f"hup_{task.id}", "group": "hup"}
            if interactive:
                # Android mostra al massimo tre pulsanti: con Telegram attivo le risposte libere vanno lì.
                data["actions"] = [
                    {"action": f"HUP_FATTO_{task.id}", "title": "Fatto"},
                    {"action": f"HUP_DOPO_{task.id}", "title": "Dopo"},
                    {"action": f"HUP_NONSERVE_{task.id}", "title": "Va bene così"} if self.telegram_text
                    else {"action": "REPLY", "title": "Rispondi"},
                ]
            try:
                if room and not await self.camera_block(room):
                    data["image"] = f"/api/camera_proxy/{room.camera}"
                await self.ha.call_service(*self.cfg.notify_service.split(".", 1), {
                    "title": f"{self.cfg.assistant_name} · {task.room}", "message": message, "data": data})
                self.mem.update_task(task.id, channel="app")
                self.mem.log("messaggio", message, task.room)
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("Notifica app non riuscita: %r", exc)
        if self.telegram_text:
            try:
                await self.telegram_text(message)
                self.mem.update_task(task.id, channel="telegram")
                self.mem.log("messaggio", message, task.room)
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("Messaggio Telegram non riuscito: %s", exc)
        self.mem.log("errore", f"Messaggio non consegnato: {message}", task.room)
        return False

    async def _notify_text(self, message: str) -> None:
        """Una notifica semplice, senza compito."""
        if self.cfg.notify_service:
            await self._fire(*self.cfg.notify_service.split(".", 1), {
                "title": self.cfg.assistant_name, "message": message, "data": {"tag": "hup_chat", "group": "hup"}})

    async def _voice_timeouts(self, now: float) -> None:
        for tid, deadline in list(self._voice_wait.items()):
            if deadline > now:
                continue
            task = self.mem.task(tid)
            self._voice_wait.pop(tid, None)
            if task and task.status in OPEN_STATUSES:
                await self._app(task, f"Te ne parlavo a voce: {task.text}", interactive=True)

    # ------------------------------------------------------------------ risposte di Dario
    async def feedback(self, task_id: str, esito: str, nota: str = "", canale: str = "") -> dict:
        task = self.mem.task(task_id or "")
        if not task:
            return {"ok": False, "errore": f"compito {task_id} non trovato"}
        esito = (esito or "altro").strip().lower().replace(" ", "_")
        if esito not in ESITI:
            esito = "altro"
        # Un pulsante di una vecchia notifica non riapre un compito chiuso; "va bene così" vale comunque.
        if task.status not in PENDING_STATUSES and (esito != "non_serve" or task.status == "non_serve"):
            return {"ok": False, "errore": f"compito già chiuso ({task.status})"}
        self._voice_wait.pop(task.id, None)
        now = self.clock()
        nota = str(nota or "").strip()
        note = nota or task.note
        if esito == "lo_faccio":
            self.mem.update_task(task.id, status="aperto", next_action_at=now + DOING_CHECK_MINUTES * 60,
                                 note=note, reminders=0)
        elif esito == "fatto":
            self.mem.update_task(task.id, status="da_verificare", next_action_at=now + 90, note=note)
        elif esito == "dopo":
            self.mem.update_task(task.id, status="aperto", next_action_at=now + await self.postpone_minutes() * 60,
                                 note=note, reminders=0)
        elif esito == "prossimo":
            self._spawn(self._tell_suggestion(self.next_task(task)))
        elif esito == "non_serve":
            await self._close(task, "non_serve", nota)
            reason = f" ({nota})" if nota else ""
            self.mem.add_rule(task.room, f"Non serve: «{task.text}»{reason}")
        else:
            self.mem.update_task(task.id, next_action_at=now + self.cfg.reminder_minutes * 60, note=note)
        self.mem.log("risposta", f"{esito}{': ' + nota if nota else ''} [{canale or '?'}]", task.room)
        return {"ok": True, "task_id": task.id, "esito": esito}

    async def on_feedback_event(self, event: dict) -> None:
        d = event.get("data", {})
        try:
            heard = d.get("canale", "voce") != "voce" or await self.ha.heard_voice(self._last_sat)
        except Exception as exc:  # noqa: BLE001
            log.warning("Non so se qualcuno ha parlato, tengo la risposta: %r", exc)
            heard = True
        if not heard:  # il compito resta in attesa: allo scadere arriva la notifica
            log.info("Risposta scartata, nessuno ha parlato: %s %s", d.get("esito"), d.get("nota", ""))
            return
        self._asked_from = (self._last_sat, self.clock())
        await self.feedback(d.get("task_id", ""), d.get("esito", ""), d.get("nota", ""), d.get("canale", "voce"))

    async def on_notification_action(self, event: dict) -> None:
        d = event.get("data", {})
        action = d.get("action", "")
        if action.startswith("HUP_FATTO_"):
            await self.feedback(action.removeprefix("HUP_FATTO_"), "fatto", canale="app")
        elif action.startswith("HUP_DOPO_"):
            await self.feedback(action.removeprefix("HUP_DOPO_"), "dopo", canale="app")
        elif action.startswith("HUP_NONSERVE_"):
            await self.feedback(action.removeprefix("HUP_NONSERVE_"), "non_serve", canale="app")
        elif action == "REPLY" and d.get("reply_text") and str(d.get("tag", "")).startswith("hup_"):
            # Il tag dice a quale notifica sta rispondendo; quelle delle altre automazioni non mi riguardano.
            task_id = d["tag"].removeprefix("hup_")
            try:
                answer = await self.chat(f"[Risposta alla notifica del compito {task_id}] {d['reply_text']}",
                                         source="app")
            except Exception as exc:  # noqa: BLE001
                log.warning("Risposta non elaborata: %r", exc)
                answer = "Non sono riuscito a elaborare la tua risposta, riprova tra poco."
            await self._notify_text(answer)

    async def cancel_tasks(self, room: str | None = None) -> int:
        found = self.cfg.room(room) if room else None
        if room and not found:
            return 0
        name = found.name if found else None
        tasks = self.mem.open_tasks(name) + self.mem.queued_tasks(name)
        for t in tasks:
            await self._close(t, "annullato")
        if tasks:
            self.mem.log("annullati", f"Annullati {len(tasks)} compiti", found.name if found else None)
        return len(tasks)

    async def on_command(self, event: dict) -> None:
        """Comandi da Home Assistant (evento hup_command): annulla_compiti, controlla, proponi, prossimo, fatto, priorita."""
        d = event.get("data", {})
        cmd = d.get("command")
        if cmd == "annulla_compiti":
            await self.cancel_tasks(d.get("stanza"))
        elif cmd in ("proponi", "prossimo", "fatto"):
            sat = str(d.get("satellite") or "")
            self._asked_from = (sat if sat.startswith("assist_satellite.") else "", self.clock())
            if cmd == "fatto":
                await self._done_by_voice()
            else:
                await self._tell_suggestion(self.next_task() if cmd == "prossimo" else self.suggest())
        elif cmd == "priorita":
            room = self.cfg.room(str(d.get("stanza", "")))
            if room:
                self.set_priority([room])
        elif cmd == "controlla":
            room = self.cfg.room(str(d.get("stanza", "")))
            if not room:
                return
            reminders = {t.id: t.reminders for t in self.mem.open_tasks(room.name)}
            try:
                res = await self.check_room(room, "comando", force=True)
            except Exception as exc:  # noqa: BLE001
                log.warning("Controllo %s non riuscito: %r", room.name, exc)
                res = {"esito": "errore", "dettaglio": "l'AI non ha risposto"}
            reminded = any(t.reminders > reminders.get(t.id, 0) for t in self.mem.open_tasks(room.name))
            if not d.get("annuncia") or reminded:
                return
            if res["esito"] == "ok" and res["compiti_aperti"]:
                await self._announce(f"In {room.name} c'è ancora da fare: {res['compiti_aperti'][0]['compito']}")
            elif res["esito"] == "ok":
                await self._announce(f"Ho dato un'occhiata: {room.name} è in ordine.")
            elif res["esito"] != "nuovo_compito":
                await self._announce(f"Non riesco a controllare {room.name}: "
                                     f"{res.get('dettaglio', 'immagine non utilizzabile')}.")

    async def _done_by_voice(self) -> None:
        task = self.current_task()
        if task:
            await self.feedback(task.id, "fatto", canale="voce")
            message = f"Segnato come fatto: {task.text.rstrip('. ')}."
        else:
            message = "Adesso non c'è nessun compito attivo."
        queued = self.mem.queued_tasks()
        if queued:
            message += f" In coda c'è: {queued[0].text.rstrip('. ')}. Se vuoi continuare, di': prossimo compito."
        await self._announce(message)

    async def _announce(self, message: str) -> None:
        where = await self.locate()
        if where and where[0] == "satellite" and not self._voice_wait:
            await self._fire("assist_satellite", "announce",
                             {"entity_id": where[1], "message": message, "preannounce": True})
        elif not (where and where[0] == "speaker" and await self._speak(where[1], message)):
            await self._notify_text(message)

    async def on_state_changed(self, event: dict) -> None:
        d = event.get("data", {})
        entity = d.get("entity_id")
        old, new = ((d.get(k) or {}).get("state") for k in ("old_state", "new_state"))
        if old == new:
            return  # è cambiato solo un attributo (es. la batteria del sensore)
        for room in self.cfg.rooms:
            if room.motion and entity == room.motion:
                if new == "off":
                    self._motion_due[room.name] = self.clock() + self.cfg.motion_cleared_minutes * 60
                elif new == "on":
                    self._motion_due.pop(room.name, None)  # è tornato: aspetto che esca di nuovo

    # ------------------------------------------------------------------ chat (Telegram e risposte app)
    TOOLS = [
        Tool("guarda_stanza", "Guarda adesso una stanza dalla telecamera e rispondi a una domanda su cosa si vede.",
             {"type": "object", "properties": {
                 "stanza": {"type": "string"},
                 "domanda": {"type": "string", "description": "Cosa vuoi sapere dell'immagine"},
                 "invia_foto": {"type": "boolean", "description": "true per mandare la foto a Dario su Telegram"}},
              "required": ["stanza", "domanda"]}),
        Tool("controlla_stanza", "Fa subito il controllo ordine di una stanza, come quelli automatici.",
             {"type": "object", "properties": {"stanza": {"type": "string"}}, "required": ["stanza"]}),
        Tool("registra_esito", "Registra la risposta di Dario a un compito proposto.",
             {"type": "object", "properties": {
                 "task_id": {"type": "string"},
                 "esito": {"type": "string", "enum": list(ESITI)},
                 "nota": {"type": "string"}},
              "required": ["task_id", "esito"]}),
        Tool("aggiungi_regola", "Salva un'eccezione o preferenza stabile di Dario per una stanza "
                                "(es. 'lo stendino può stare vicino alla finestra').",
             {"type": "object", "properties": {"stanza": {"type": "string"}, "regola": {"type": "string"}},
              "required": ["stanza", "regola"]}),
        Tool("rimuovi_regola", "Elimina una regola salvata, dato il suo numero.",
             {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}),
        Tool("imposta_obiettivo", "Cambia l'obiettivo di Dario per una stanza.",
             {"type": "object", "properties": {"stanza": {"type": "string"}, "obiettivo": {"type": "string"}},
              "required": ["stanza", "obiettivo"]}),
        Tool("annulla_compiti", "Annulla i compiti aperti (di una stanza, o di tutta la casa se non indichi la "
                                "stanza) senza salvarli come regole.",
             {"type": "object", "properties": {"stanza": {"type": "string"}}}),
        Tool("proponi_compito", "Sceglie una sola cosa utile da fare adesso, guardando le stanze. Usalo quando Dario "
                                "chiede cosa può fare o dice di avere un po' di tempo.",
             {"type": "object", "properties": {}}),
        Tool("imposta_priorita", "Decide quali stanze sistemare prima. Elenca le stanze dalla più importante; quelle "
                                 "non elencate restano dopo, nell'ordine attuale.",
             {"type": "object", "properties": {"stanze": {"type": "array", "items": {"type": "string"}}},
              "required": ["stanze"]}),
        Tool("attiva_privacy", "Mette le telecamere in privacy (le spegne, es. arrivano ospiti). Per toglierla Dario "
                               "deve usare l'interruttore in Home Assistant: tu non puoi farlo.",
             {"type": "object", "properties": {}}),
    ]

    async def _tool(self, name: str, args: dict, source: str):
        room = self.cfg.room(str(args.get("stanza", ""))) if "stanza" in args else None
        if "stanza" in args and not room:
            return {"errore": f"Stanza sconosciuta. Stanze disponibili: {[r.name for r in self.cfg.rooms]}"}
        if name == "annulla_compiti":
            return {"annullati": await self.cancel_tasks(room.name if room else None)}
        if name == "proponi_compito":
            return await self.suggest(announce=False)
        if name == "imposta_priorita":
            rooms = [self.cfg.room(str(s)) for s in args.get("stanze") or []]
            if not rooms or None in rooms:
                return {"errore": f"Stanze disponibili: {[r.name for r in self.cfg.rooms]}"}
            return {"ok": True, "ordine": self.set_priority(rooms)}
        if name == "attiva_privacy":
            if not self.cfg.privacy_entity:
                return {"errore": "privacy_entity non configurato"}
            await self.ha.call_service("homeassistant", "turn_on", {"entity_id": self.cfg.privacy_entity})
            self.mem.log("privacy", "Telecamere in privacy")
            return {"ok": True, "privacy": True}
        if name == "guarda_stanza":
            img = await self._snapshot(room)
            if img is None:
                return {"errore": await self.camera_block(room) or "La foto non è riuscita, riprova tra poco."}
            res = await self.llm.vision_json(
                prompts.check_system(self.cfg.assistant_name, self.cfg.personality),
                f"Stanza {room.name}. Domanda di Dario: {args.get('domanda', 'Cosa vedi?')}",
                [shrink(img)], prompts.LOOK_SCHEMA)
            block = await self.camera_block()
            if block:
                return {"errore": block}
            if (args.get("invia_foto") and source == "telegram" and self.telegram_photo):
                await self.telegram_photo(img, room.name)
            return res
        if name == "controlla_stanza":
            return await self.check_room(room, "richiesta", force=True, announce=False)
        if name == "registra_esito" and args.get("esito") == "prossimo":
            return await self.next_task(self.mem.task(str(args.get("task_id", ""))), announce=False)
        if name == "registra_esito":
            return await self.feedback(str(args.get("task_id", "")), str(args.get("esito", "")),
                                       str(args.get("nota", "")), canale=source)
        if name == "aggiungi_regola":
            return {"ok": True, "id": self.mem.add_rule(room.name, str(args["regola"]))}
        if name == "rimuovi_regola":
            return {"ok": self.mem.remove_rule(int(args["id"]))}
        if name == "imposta_obiettivo":
            self.set_goal(room, str(args["obiettivo"]))
            return {"ok": True}
        return {"errore": f"strumento {name} sconosciuto"}

    async def chat(self, text: str, source: str = "telegram") -> str:
        async with self._chat_lock:
            try:
                _, presence = await self.availability()
            except Exception:  # noqa: BLE001
                presence = "Home Assistant non risponde"
            events = [f"{datetime.fromtimestamp(e['ts'], self.cfg.tz):%d/%m %H:%M} {e['room'] or ''} "
                      f"{e['kind']}: {e['text']}" for e in self.mem.events(12)]
            system = prompts.chat_system(
                self.cfg.assistant_name, self.cfg.personality, self.now_text(), presence,
                [{"name": r.name, "goal": self.goal(r)} for r in self.rooms()],
                [t.as_dict() for t in self.mem.open_tasks() + self.mem.queued_tasks()], self.mem.rules(), events)
            self.mem.add_chat("user", text)
            history = self.mem.chat_history()

            async def handler(name: str, args: dict):
                try:
                    return await self._tool(name, args, source)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Strumento %s fallito", name)
                    return {"errore": str(exc)}

            answer = await self.llm.chat(system, history, self.TOOLS, handler)
            answer = answer or "Ok."
            self.mem.add_chat("assistant", answer)
            return answer
