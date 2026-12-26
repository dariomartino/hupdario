"""Pannello (Ingress): stato, compiti, regole, diario e pulsanti per agire subito."""
from __future__ import annotations

import html
import logging
import os
from datetime import datetime

from aiohttp import web

from .memory import PENDING_STATUSES, QUEUED

log = logging.getLogger("hup.web")

# Le pagine Ingress arrivano sempre dal Supervisor: chiunque altro sulla rete interna resta fuori.
SUPERVISOR_IP = "172.30.32.2"

STYLE = """
:root{--bg:#f6f5f2;--card:#fff;--text:#1f1e1c;--muted:#62615c;--line:#e4e2dc;--accent:#5b4fc7;--on:#fff;--warn:#8a4b00}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b1a;--card:#262624;--text:#ecebe6;--muted:#a3a29b;--line:#3a3936;
--accent:#a99ff0;--on:#1b1b1a;--warn:#f0b56a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif;
overflow-wrap:anywhere}
main{max-width:860px;margin:0 auto;padding:20px 16px}h1{font-size:22px;font-weight:600;margin:0 0 4px}
h2{font-size:16px;font-weight:600;margin:24px 0 8px}.sub{color:var(--muted);margin:0 0 16px}.warn{color:var(--warn)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:8px}
.row{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}form{margin:0}
.tag{font-size:13px;color:var(--muted)}button{background:var(--accent);color:var(--on);border:0;border-radius:8px;
padding:10px 14px;font:inherit;cursor:pointer}button.alt{background:none;color:var(--text);border:1px solid var(--line)}
table{width:100%;border-collapse:collapse}
td{padding:6px 4px;border-bottom:1px solid var(--line);vertical-align:top}td.t{color:var(--muted);white-space:nowrap;width:1%}
"""


@web.middleware
async def only_supervisor(req: web.Request, handler):
    if os.environ.get("SUPERVISOR_TOKEN") and req.remote != SUPERVISOR_IP:
        raise web.HTTPForbidden()
    return await handler(req)


def make_app(brain) -> web.Application:
    app = web.Application(middlewares=[only_supervisor])
    tz = brain.cfg.tz
    e = html.escape

    def fmt(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz).strftime("%d/%m %H:%M")

    def button(action: str, label: str, about: str = "", alt: bool = False, **fields) -> str:
        hidden = "".join(f'<input type="hidden" name="{k}" value="{e(str(v))}">' for k, v in fields.items())
        aria = f' aria-label="{e(label)}: {e(about)}"' if about else ""
        return (f'<form method="post" action="{action}">{hidden}'
                f'<button{" class=alt" if alt else ""}{aria}>{e(label)}</button></form>')

    async def room_card(room) -> str:
        try:
            block = await brain.camera_block(room)
        except Exception:  # noqa: BLE001
            block = "Home Assistant non risponde"
        last = brain._last_check(room.name)
        status = ("controllo in corso…" if brain._lock[room.name].locked()
                  else f"ultimo controllo {fmt(last)}" if last else "mai controllata")
        action = f'<span class="tag warn">{e(block)}</span>' if block else button(
            "check", "Controlla ora", room.name, room=room.name)
        goal = f'<div class="tag">{e(brain.goal(room))}</div>'
        if brain.goal_changed(room):
            goal += ('<div class="row"><span class="tag">Obiettivo cambiato in chat</span>'
                     + button("goal", "Torna a quello delle opzioni", room.name, alt=True, room=room.name) + "</div>")
        if room is not brain.rooms()[0]:
            action = ('<div class="row">' + button("priority", "Sposta su", room.name, alt=True, room=room.name)
                      + action + "</div>")
        return (f'<div class="card"><div class="row"><strong>{e(room.name)}</strong>{action}</div>'
                f'<div class="tag">{status}</div>{goal}</div>')

    def task_card(t) -> str:
        actions = ""
        if t.status in PENDING_STATUSES:
            actions = '<div class="row" style="justify-content:flex-start;margin-top:8px">' + "".join(
                button("task", label, t.text, alt=esito != "fatto", id=t.id, esito=esito)
                for esito, label in (("fatto", "Fatto"), ("prossimo", "Prossimo"), ("dopo", "Dopo"),
                                     ("non_serve", "Va bene così"), ("annulla", "Annulla"))
                if not (t.status == QUEUED and esito in ("prossimo", "dopo"))) + "</div>"
        return (f'<div class="card"><div class="row"><span>{e(t.text)}</span><span class="tag">{e(t.room)} · '
                f'{e(t.status.replace("_", " "))} · {fmt(t.updated_at)}</span></div>'
                + (f'<div class="tag">{e(t.note)}</div>' if t.note else "") + actions + "</div>")

    async def index(_req: web.Request) -> web.Response:
        mem = brain.mem
        try:
            available, status = await brain.availability()
        except Exception as exc:  # noqa: BLE001
            log.warning("Stato non leggibile: %r", exc)
            available, status = False, "Home Assistant non risponde"
        warnings = "".join(f'<p class="warn">{e(w)}</p>' for w in brain.cfg.warnings)
        rooms = "".join([await room_card(r) for r in brain.rooms()])
        tasks = "".join(map(task_card, mem.tasks_page(20))) or '<p class="sub">Nessun compito finora.</p>'
        rules = "".join(
            f'<div class="card row"><span>{e(r["room"])}: {e(r["text"])}</span>'
            f'{button("rule", "Elimina", r["text"], alt=True, id=r["id"])}</div>'
            for r in mem.rules()) or '<p class="sub">Nessuna regola salvata.</p>'
        events = "".join(
            f'<tr><td class="t">{fmt(ev["ts"])}</td><td class="tag">{e(ev["room"] or "")}</td>'
            f'<td>{e(ev["kind"])}: {e(ev["text"])}</td></tr>' for ev in mem.events(60))
        body = (f'<!doctype html><html lang="it"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>Hup locale</title>'
                f'{"<meta http-equiv=refresh content=5>" if busy() else ""}<style>{STYLE}</style></head><body><main><h1>{e(brain.cfg.assistant_name)}</h1>'
                f'<p class="{"sub" if available else "warn"}">{"" if available else "In pausa: "}{e(status)}</p>{warnings}'
                f'{button("suggest", "Ho 10 minuti, cosa faccio?")}'
                f'<h2>Stanze</h2><p class="sub">Dalla più importante: Hup parte dalla prima.</p>{rooms}<h2>Compiti</h2>{tasks}'
                f'<h2>Regole ed eccezioni</h2>{rules}<h2>Diario</h2><table>{events}</table></main></body></html>')
        return web.Response(text=body, content_type="text/html")

    async def in_background(coro, room: str | None = None) -> None:
        """Un controllo dura anche mezzo minuto: la pagina torna subito, l'esito arriva nel diario."""
        try:
            res = await coro
            if res.get("esito") == "errore":
                brain.mem.log("errore", res["dettaglio"], room)
            elif res.get("compiti_aperti"):
                brain.mem.log("controllo", f"Ancora da fare: {res['compiti_aperti'][0]['compito']}", room)
            elif res.get("esito") == "ok" and not room:
                brain.mem.log("controllo", res["dettaglio"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Richiesta dal pannello non riuscita: %r", exc)
            brain.mem.log("errore", f"Controllo non riuscito: {exc}"[:300], room)

    def busy() -> bool:
        return any(lock.locked() for lock in brain._lock.values())

    async def check(form) -> None:
        room = brain.cfg.room(str(form.get("room", "")))
        if room and not brain._lock[room.name].locked():
            brain._spawn(in_background(brain.check_room(room, "pannello", force=True), room.name))

    async def suggest(_form) -> None:
        if not busy():
            brain._spawn(in_background(brain.suggest()))

    async def task(form) -> None:
        t = brain.mem.task(str(form.get("id", "")))
        if not t or t.status not in PENDING_STATUSES:
            return
        if form.get("esito") == "annulla":
            await brain._close(t, "annullato")
        elif form.get("esito") == "prossimo":
            if not busy():
                brain._spawn(in_background(brain.next_task(t)))
        elif form.get("esito") in ("fatto", "dopo", "non_serve"):
            await brain.feedback(t.id, form["esito"], canale="pannello")

    async def rule(form) -> None:
        if str(form.get("id", "")).isdigit():
            brain.mem.remove_rule(int(form["id"]))

    async def goal(form) -> None:
        room = brain.cfg.room(str(form.get("room", "")))
        if room:
            brain.reset_goal(room)

    async def priority(form) -> None:
        room = brain.cfg.room(str(form.get("room", "")))
        if room:
            brain.raise_priority(room)

    def post(action):
        async def handler(req: web.Request) -> web.Response:
            await action(await req.post())
            raise web.HTTPSeeOther(location="./")
        return handler

    app.router.add_get("/", index)
    for action in (check, suggest, task, rule, goal, priority):
        app.router.add_post(f"/{action.__name__}", post(action))
    return app
