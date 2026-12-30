"""Test di regressione: guasti, privacy e risposte che arrivano nel momento sbagliato."""
import asyncio
import io

import aiohttp
import pytest
from PIL import Image, ImageDraw
from test_brain import OPTIONS, env, jpeg, nuovo, settle, tutto_ok  # noqa: F401
from test_llm import serve

from aiohttp import web

from app import config, llm as llm_mod, main as main_mod, web as web_mod
from app.brain import SAME_SCENE_THRESHOLD, Brain, thumb, thumb_diff
from app.llm import GeminiLLM, LLMError, Tool, UnconfiguredLLM
from app.telegram import TelegramBot

pytestmark = pytest.mark.filterwarnings("ignore")
aio = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def senza_attese(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr("app.brain.asyncio.sleep", lambda s: real(0))
    monkeypatch.setattr(llm_mod, "RETRY_DELAYS", (0, 0))


async def proposto(env, **kw):
    brain, ha, llm, mem, clock = env
    llm.vision_results = [nuovo(**kw)]
    await brain.tick()
    await settle()
    return mem.open_tasks()[0]


def verdetto(task, esito, messaggio="ok"):
    return tutto_ok([{"task_id": task.id, "esito": esito, "messaggio": messaggio}])


# ------------------------------------------------------------------ privacy
@aio
@pytest.mark.parametrize("entity,value", [
    ("input_boolean.privacy", "on"), ("input_boolean.privacy", "unavailable"), ("input_boolean.privacy", None),
    ("input_boolean.pulizie_mode", "off"), ("input_boolean.pulizie_mode", "unavailable")])
async def test_nessuna_foto_da_nessuna_strada(env, entity, value):
    brain, ha, llm, mem, clock = env
    ha.states[entity] = value
    shots = []

    async def snap(e):
        shots.append(e)
        return ha.image
    ha.camera_snapshot = snap
    await brain.tick()
    await brain.on_command({"data": {"command": "controlla", "stanza": "cucina", "annuncia": True}})
    await brain.on_command({"data": {"command": "proponi"}})
    for tool, args in (("guarda_stanza", {"stanza": "cucina", "domanda": "?"}),
                       ("controlla_stanza", {"stanza": "cucina"}), ("proponi_compito", {})):
        await brain._tool(tool, args, "telegram")
    assert shots == [] and llm.prompts == []


@aio
async def test_privacy_attivata_durante_lo_scatto_o_l_analisi(env):
    brain, ha, llm, mem, clock = env

    async def snap(e):
        ha.states["input_boolean.privacy"] = "on"
        return ha.image
    ha.camera_snapshot = snap
    await brain.tick()
    assert llm.prompts == []  # la foto non è partita

    ha.states["input_boolean.privacy"] = "off"
    del ha.camera_snapshot

    async def vision(*a):
        ha.states["input_boolean.privacy"] = "on"
        return nuovo()
    llm.vision_json = vision
    clock.advance(31)
    await brain.tick()
    assert mem.open_tasks() == [] and ha.calls == []


@aio
async def test_presa_delle_telecamere_spenta(env):
    brain, ha, llm, mem, clock = env
    brain.cfg.camera_power_entity = "switch.telecamere"
    ha.states["switch.telecamere"] = "off"
    await brain.tick()
    assert llm.prompts == []


# ------------------------------------------------------------------ ciclo dei compiti
@aio
async def test_chiuso_un_compito_guarda_se_c_e_altro(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    await brain.feedback(task.id, "non_serve")
    clock.advance(31)
    llm.vision_results = [nuovo("Butta la bottiglia")]
    await brain.tick()  # stessa identica immagine
    assert mem.open_tasks()[0].text == "Butta la bottiglia"


@aio
async def test_errore_ai_o_risposta_incompleta_non_acceca_la_stanza(env):
    brain, ha, llm, mem, clock = env
    await brain.tick()  # nessuna risposta preparata: l'AI va in errore
    clock.advance(31)
    llm.vision_results = [{}]
    await brain.tick()
    assert not any("Tutto ok" in e["text"] for e in mem.events())
    clock.advance(31)
    llm.vision_results = [nuovo()]
    await brain.tick()
    assert len(mem.open_tasks()) == 1


@aio
async def test_verdetto_mancante_non_scatena_chiamate(env):
    brain, ha, llm, mem, clock = env
    await proposto(env)
    clock.advance(31)
    llm.vision_results = [tutto_ok() for _ in range(60)]
    for _ in range(58):
        await brain.tick()
        clock.advance(0.5)
    assert len(llm.prompts) == 2


@aio
async def test_codice_sbagliato_con_un_solo_compito_vale_lo_stesso(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    clock.advance(31)
    llm.vision_results = [tutto_ok([{"task_id": "boh", "esito": "fatto", "messaggio": "Bravo"}])]
    await brain.tick()
    assert mem.task(task.id).status == "fatto"


@aio
@pytest.mark.parametrize("risposta,atteso", [("non_serve", "non_serve"), ("dopo", "aperto"),
                                             ("fatto", "da_verificare")])
@pytest.mark.parametrize("esito_ai", ["fatto", "non_fatto"])
async def test_risposta_durante_il_controllo_vince(env, risposta, atteso, esito_ai):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    clock.advance(31)

    async def vision(*a):
        await brain.feedback(task.id, risposta)
        return verdetto(task, esito_ai, "messaggio dell'AI")
    llm.vision_json = vision
    await brain.tick()
    assert mem.task(task.id).status == atteso
    assert "messaggio dell'AI" not in str(ha.calls)
    if risposta == "dopo":
        assert mem.task(task.id).next_action_at == clock() + 60 * 60


@aio
@pytest.mark.parametrize("esito_ai", ["non_fatto", "non_visibile"])
async def test_mi_fido_quando_dice_fatto(env, esito_ai):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    await brain.feedback(task.id, "fatto")
    clock.advance(2)
    llm.vision_results = [verdetto(task, esito_ai, "Non mi sembra!")]
    await brain.tick()
    assert mem.task(task.id).status == "fatto_dichiarato"
    assert "Non mi sembra!" not in str(ha.calls)


@aio
async def test_non_visibile_riprova_senza_disturbare(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    n = len(ha.calls)
    clock.advance(31)
    llm.vision_results = [verdetto(task, "non_visibile")]
    await brain.tick()
    after = mem.task(task.id)
    assert len(ha.calls) == n and after.status == "aperto" and after.reminders == 0
    assert after.next_action_at > clock()


@aio
async def test_confronta_con_la_foto_della_proposta(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    clock.advance(31)
    seen = []

    async def vision(system, prompt, images, schema):
        seen.append((prompt, len(images)))
        return verdetto(task, "fatto")
    llm.vision_json = vision
    await brain.tick()
    assert seen[0][1] == 2 and "PRIMA foto" in seen[0][0]
    assert brain._before == {}


@aio
async def test_pulsante_di_una_vecchia_notifica_non_riapre(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    await brain.cancel_tasks()
    assert ha.calls[-1][2] == {"message": "clear_notification", "data": {"tag": f"hup_{task.id}"}}
    await brain.on_notification_action({"data": {"action": f"HUP_FATTO_{task.id}"}})
    assert mem.task(task.id).status == "annullato"
    for _ in range(2):  # "va bene così" vale anche dopo, ma crea una regola sola
        await brain.on_notification_action({"data": {"action": f"HUP_NONSERVE_{task.id}"}})
    assert len(mem.rules()) == 1


@aio
async def test_snapshot_fallito_non_riprova_a_raffica(env):
    brain, ha, llm, mem, clock = env
    await proposto(env)
    clock.advance(31)
    n = []

    async def bad(e):
        n.append(e)
        raise RuntimeError("500")
    ha.camera_snapshot = bad
    for _ in range(8):
        await brain.tick()
        clock.advance(0.5)
    assert len(n) == 3


@aio
async def test_compito_non_verificabile_non_blocca_la_casa_e_scade(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    ha.states.update({"camera.cucina": "unavailable", "camera.studio": "idle"})
    clock.advance(31)
    llm.vision_results = [tutto_ok()]
    await brain.tick()
    assert len(llm.prompts) == 2  # lo studio viene guardato lo stesso
    clock.advance(24 * 60)
    llm.vision_results = [tutto_ok()]
    await brain.tick()
    assert mem.task(task.id).status == "lasciato"


def test_stanza_tolta_dalla_configurazione(env):
    brain, ha, llm, mem, clock = env
    task = mem.add_task("Cantina", "x", clock())
    Brain(brain.cfg, ha, llm, mem, clock=clock)
    assert mem.task(task.id).status == "annullato"


@aio
async def test_annulla_stanza_sconosciuta_non_annulla_tutto(env):
    brain = env[0]
    await proposto(env)
    assert await brain.cancel_tasks("bagno") == 0
    assert len(env[3].open_tasks()) == 1


def test_codice_numerico_e_obiettivo_modificato(env):
    brain, ha, llm, mem, clock = env
    assert mem.task(123456) is None
    assert not mem.add_task("Cucina", "x", 0).id.isdigit()
    room = brain.cfg.room("cucina")
    brain.set_goal(room, "detto in chat")
    brain = Brain(brain.cfg, ha, llm, mem, clock=clock)
    assert brain.goal(room) == "detto in chat"  # resta dopo un riavvio
    room.goal = "cambiato nelle opzioni"
    assert Brain(brain.cfg, ha, llm, mem, clock=clock).goal(room) == "cambiato nelle opzioni"


@aio
async def test_ho_dieci_minuti_propone_una_cosa_sola(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"
    llm.vision_results = [tutto_ok(), nuovo("Sgombra la scrivania")]
    res = await brain._tool("proponi_compito", {}, "telegram")
    assert res["compito"] == "Sgombra la scrivania" and res["stanza"] == "Studio"
    assert ha.calls == []  # lo dice già la chat
    assert (await brain.suggest(announce=False))["esito"] == "gia_aperto"
    assert len(llm.prompts) == 2


# ------------------------------------------------------------------ consegna
@aio
async def test_silenzio_dopo_la_voce_se_dorme(env):
    brain, ha, llm, mem, clock = env
    ha.states["binary_sensor.motion_letto"] = "on"
    await proposto(env)
    n = len(ha.calls)
    ha.states["input_boolean.hup_dormo"] = "on"
    clock.advance(4)
    await brain.tick()
    ha.states["input_boolean.hup_dormo"] = "off"
    await brain.tick()
    assert len(ha.calls) == n


@aio
async def test_voce_fallita_passa_subito_al_telefono(env):
    brain, ha, llm, mem, clock = env
    ha.states["binary_sensor.motion_letto"] = "on"
    original = ha.call_service

    async def call(domain, service, data=None, return_response=False):
        if domain == "assist_satellite":
            raise RuntimeError("500")
        return await original(domain, service, data)
    ha.call_service = call
    await proposto(env)
    assert ha.names() == ["notify.mobile_app_tel"] and brain._voice_wait == {}


@aio
async def test_un_dialogo_alla_volta(env):
    brain, ha, llm, mem, clock = env
    brain.cfg.max_open_tasks = 2
    ha.states.update({"camera.studio": "idle", "binary_sensor.motion_letto": "on"})
    llm.vision_results = [nuovo("uno"), nuovo("due")]
    await brain.tick()
    await settle()
    assert sorted(ha.names()) == ["assist_satellite.start_conversation", "notify.mobile_app_tel"]


@aio
async def test_parla_dove_e_arrivato_per_ultimo(env):
    brain, ha, llm, mem, clock = env
    ha.states.update({"binary_sensor.motion_letto": "on", "binary_sensor.motion_cucina": "on"})
    ha.changed = {"binary_sensor.motion_letto": clock() - 600, "binary_sensor.motion_cucina": clock() - 20}
    assert await brain.locate() == ("speaker", "media_player.nest_cucina")
    ha.changed["binary_sensor.motion_letto"] = clock() - 5
    assert await brain.locate() == ("satellite", "assist_satellite.letto")
    ha.states["assist_satellite.letto"] = "listening"
    assert await brain.locate() is None  # occupato: telefono, non un'altra stanza


@aio
async def test_promemoria_non_consegnato_non_conta(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)

    async def giu(*a, **k):
        raise RuntimeError("HA giù")
    ha.call_service = giu
    clock.advance(31)
    llm.vision_results = [verdetto(task, "non_fatto")]
    await brain.tick()
    assert mem.task(task.id).reminders == 0
    assert any("non consegnato" in e["text"] for e in mem.events())


@aio
async def test_risposta_scritta_al_compito_giusto(env):
    brain, ha, llm, mem, clock = env
    primo = await proposto(env)
    await brain._app(mem.add_task("Studio", "x", clock() + 9999), "x", True)
    await brain.on_notification_action({"data": {"action": "REPLY", "reply_text": "dopo", "tag": f"hup_{primo.id}"}})
    assert primo.id in mem.chat_history()[0]["text"]
    n = len(mem.chat_history())
    await brain.on_notification_action({"data": {"action": "REPLY", "reply_text": "ciao", "tag": "altra"}})
    assert len(mem.chat_history()) == n


@aio
async def test_aggiornamenti_senza_cambio_e_ritorno_in_stanza(env):
    brain, ha, llm, mem, clock = env

    async def movimento(old, new):
        await brain.on_state_changed({"data": {"entity_id": "binary_sensor.motion_cucina",
                                               "old_state": {"state": old}, "new_state": {"state": new}}})
    await movimento("on", "off")
    due = brain._motion_due["Cucina"]
    clock.advance(1)
    await movimento("off", "off")
    assert brain._motion_due["Cucina"] == due
    await movimento("off", "on")
    assert brain._motion_due == {}


# ------------------------------------------------------------------ soglia di cambiamento
def test_soglia_vede_gli_oggetti_e_non_la_luce():
    def stanza(luce=1.0, oggetto=False):
        im = Image.new("L", (1280, 720), int(150 * luce))
        d = ImageDraw.Draw(im)
        d.rectangle((0, 500, 1280, 720), fill=int(110 * luce))
        if oggetto:
            d.rectangle((600, 400, 680, 480), fill=int(40 * luce))
        out = io.BytesIO()
        im.convert("RGB").save(out, "JPEG")
        return thumb(out.getvalue())
    assert thumb_diff(stanza(), stanza(luce=1.1)) < SAME_SCENE_THRESHOLD
    assert thumb_diff(stanza(), stanza(oggetto=True)) > SAME_SCENE_THRESHOLD


@aio
async def test_ogni_tanto_guarda_comunque(env):
    brain, ha, llm, mem, clock = env
    llm.vision_results = [tutto_ok(), tutto_ok()]
    for _ in range(7):
        await brain.tick()
        clock.advance(31)
    assert len(llm.prompts) == 2


# ------------------------------------------------------------------ Telegram, avvio, configurazione
def bot(env, call, chat_id="1"):
    async def on_message(text):
        return "ciao"
    b = TelegramBot(None, "TOKEN", chat_id, on_message, env[3])
    b._call = call
    return b


@aio
async def test_invio_telegram_fallito_non_ferma_il_bot(env):
    polls = []

    async def call(method, **k):
        if method == "getUpdates":
            polls.append(1)
            if len(polls) > 2:
                raise asyncio.CancelledError
            return [{"update_id": len(polls), "message": {"chat": {"id": 1}, "text": "x"}}]
        if method == "sendMessage":
            raise RuntimeError("429")
        return {}
    with pytest.raises(asyncio.CancelledError):
        await bot(env, call).run()
    assert len(polls) == 3


@aio
async def test_telegram_offline_all_avvio_riprova(env, monkeypatch):
    real, tries = asyncio.sleep, []
    monkeypatch.setattr("app.telegram.asyncio.sleep", lambda s: real(0))

    async def call(method, **k):
        tries.append(method)
        if method == "getUpdates":
            raise asyncio.CancelledError
        if len(tries) < 3:
            raise OSError("dns")
        return {}
    with pytest.raises(asyncio.CancelledError):
        await bot(env, call).run()
    assert tries[-1] == "getUpdates"


@aio
async def test_errore_telegram_non_rivela_il_token(env):
    class Session:
        def post(self, url, **k):
            raise aiohttp.ClientError(url)
    b = TelegramBot(Session(), "SEGRETO", "1", None, env[3])
    with pytest.raises(RuntimeError) as err:
        await b.send_text("x")
    assert "SEGRETO" not in str(err.value)


@aio
async def test_un_servizio_che_cade_riparte(monkeypatch):
    real, runs = asyncio.sleep, []
    monkeypatch.setattr("app.main.asyncio.sleep", lambda s: real(0))

    async def job():
        runs.append(1)
        if len(runs) == 3:
            raise asyncio.CancelledError
        raise RuntimeError("giù")
    with pytest.raises(asyncio.CancelledError):
        await main_mod.keep_running("prova", job)
    assert len(runs) == 3


def test_opzioni_sbagliate_non_bloccano_l_avvio():
    o = {**OPTIONS, "quiet_hours_start": "23.30", "quiet_hours_end": "25:99", "timezone": "Europe/Roma",
         "notify_service": "none", "rooms": OPTIONS["rooms"] + [{"name": " cucina ", "camera": "camera.x"}]}
    cfg = config.from_dict(o)
    assert (cfg.quiet_start.hour, cfg.quiet_end.hour, str(cfg.tz)) == (23, 7, "Europe/Rome")
    assert cfg.notify_service is None and len(cfg.rooms) == 2 and len(cfg.warnings) == 4


# ------------------------------------------------------------------ AI
SCHEMA = {"type": "object", "properties": {"risposta": {"type": "string"}}}


@aio
async def test_gemini_riprova_e_segnala_risposte_interrotte():
    replies = [web.Response(status=503, text="<html>"),
               web.json_response({"candidates": [{"finishReason": "STOP",
                                                  "content": {"parts": [{"text": '{"risposta": "ok"}'}]}}]}),
               web.json_response({"candidates": [{"finishReason": "SAFETY", "content": {}}]}),
               web.json_response({"candidates": [{"content": {"parts": [{"text": '{"risp'}]}}]})]
    bodies = []

    async def handler(req):
        bodies.append(await req.json())
        return replies.pop(0)
    runner, base = await serve(handler)
    try:
        async with aiohttp.ClientSession() as s:
            g = GeminiLLM(s, "k", "m")
            g.URL = base + "/{model}"
            assert await g.vision_json("s", "p", [b"i"], SCHEMA) == {"risposta": "ok"}
            assert bodies[0]["store"] is False
            for _ in range(2):
                with pytest.raises(LLMError):
                    await g.vision_json("s", "p", [b"i"], SCHEMA)
    finally:
        await runner.cleanup()


@aio
async def test_gemini_rimanda_l_id_e_omette_parametri_vuoti():
    bodies = []

    async def handler(req):
        body = await req.json()
        bodies.append(body)
        if len(body["contents"]) == 1:
            return web.json_response({"candidates": [{"content": {"parts": [
                {"functionCall": {"id": "c1", "name": "x", "args": {}}}]}}]})
        return web.json_response({"candidates": [{"content": {"parts": [{"text": "fine"}]}}]})
    runner, base = await serve(handler)
    try:
        async with aiohttp.ClientSession() as s:
            g = GeminiLLM(s, "k", "m")
            g.URL = base + "/{model}"

            async def h(name, args):
                return {}
            assert await g.chat("s", [{"role": "user", "text": "x"}], [Tool("x", "x", SCHEMA), Tool("y", "y", {"type": "object", "properties": {}})], h) == "fine"
            assert ["parameters" in f for f in bodies[0]["tools"][0]["functionDeclarations"]] == [True, False]
            assert bodies[-1]["contents"][2]["parts"][0]["functionResponse"]["id"] == "c1"
    finally:
        await runner.cleanup()


@aio
async def test_privacy_tra_un_tentativo_e_l_altro_ferma_la_foto(env):
    brain, ha = env[0], env[1]
    sent = []

    async def handler(req):
        sent.append(1)
        ha.states["input_boolean.privacy"] = "on"
        return web.Response(status=503)
    runner, base = await serve(handler)
    try:
        async with aiohttp.ClientSession() as s:
            g = GeminiLLM(s, "k", "m")
            g.URL = base + "/{model}"
            Brain(brain.cfg, ha, g, env[3], clock=env[4])
            with pytest.raises(LLMError, match="privacy"):
                await g.vision_json("s", "p", [b"i"], SCHEMA)
            assert len(sent) == 1
    finally:
        await runner.cleanup()


# ------------------------------------------------------------------ trovati dalla revisione
@aio
async def test_risposta_su_una_foto_scartata_se_scatta_la_privacy(env):
    brain, ha, llm, mem, clock = env

    async def vision(*a):
        ha.states["input_boolean.privacy"] = "on"
        return {"risposta": "si vede il letto"}
    llm.vision_json = vision
    res = await brain._tool("guarda_stanza", {"stanza": "cucina", "domanda": "?"}, "telegram")
    assert list(res) == ["errore"]


@aio
async def test_altoparlante_ok_ma_telefono_no_non_si_ripete(env):
    brain, ha, llm, mem, clock = env
    ha.states["binary_sensor.motion_cucina"] = "on"
    original = ha.call_service

    async def call(domain, service, data=None, return_response=False):
        if domain == "notify":
            raise RuntimeError("giù")
        return await original(domain, service, data)
    ha.call_service = call
    task = await proposto(env)
    llm.vision_results = [verdetto(task, "non_fatto") for _ in range(20)]
    for _ in range(20):
        clock.advance(5)
        await brain.tick()
    assert ha.names().count("tts.speak") <= 4


@aio
async def test_attesa_vocale_finisce_anche_senza_telefono(env):
    brain, ha, llm, mem, clock = env
    brain.cfg.notify_service = None
    ha.states["binary_sensor.motion_letto"] = "on"
    await proposto(env)
    clock.advance(4)
    await brain.tick()
    assert brain._voice_wait == {}


@aio
@pytest.mark.parametrize("ripensamento", ["dopo", "lo_faccio"])
async def test_fatto_e_poi_ci_ripensa(env, ripensamento):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    await brain.feedback(task.id, "fatto")
    await brain.feedback(task.id, ripensamento)
    assert mem.task(task.id).status == "aperto"


@aio
async def test_errore_vocale_tardivo_non_ripropone(env):
    brain, ha, llm, mem, clock = env
    ha.states["binary_sensor.motion_letto"] = "on"

    async def call(domain, service, data=None, return_response=False):
        if domain == "assist_satellite":
            await brain.feedback(mem.open_tasks()[0].id, "non_serve")
            raise RuntimeError("500")
        ha.calls.append((domain, service, data))
    ha.call_service = call
    llm.vision_results = [nuovo()]
    await brain.tick()
    await settle()
    assert mem.open_tasks() == [] and ha.calls == []


@aio
async def test_una_sola_proposta_anche_da_due_strade(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"

    async def vision(*a):
        for _ in range(3):
            await asyncio.sleep(0)
        return nuovo()
    llm.vision_json = vision
    await asyncio.gather(brain.tick(), brain.suggest(announce=False))
    assert len(mem.open_tasks()) == 1


@aio
async def test_chiuso_durante_il_controllo_poi_riguarda(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    clock.advance(31)

    async def vision(*a):
        await brain.feedback(task.id, "non_serve")
        return verdetto(task, "non_fatto")
    llm.vision_json = vision
    await brain.tick()
    del llm.vision_json
    llm.vision_results = [tutto_ok()]
    clock.advance(31)
    await brain.tick()
    assert len(llm.prompts) == 2


@aio
async def test_controlla_non_dice_due_volte_la_stessa_cosa(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env)
    clock.advance(31)
    n = len(ha.calls)
    llm.vision_results = [verdetto(task, "non_fatto", "Ci pensi?")]
    await brain.on_command({"data": {"command": "controlla", "stanza": "cucina", "annuncia": True}})
    assert len(ha.calls) == n + 1


@aio
async def test_chat_funziona_anche_con_home_assistant_giu(env):
    brain, ha, llm, mem, clock = env

    async def giu(e):
        raise RuntimeError("502")
    ha.state = giu
    assert (await brain.chat("ciao")).startswith("risposta")


# ------------------------------------------------------------------ pannello
async def pannello(brain):
    runner = web.AppRunner(web_mod.make_app(brain))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"


@aio
async def test_pannello_chiude_compiti_e_toglie_regole(env):
    brain, ha, llm, mem, clock = env
    task = await proposto(env, compito="<b>pentola</b>")
    mem.add_rule("Cucina", "regola")
    brain.set_goal(brain.cfg.room("cucina"), "altro obiettivo")
    runner, url = await pannello(brain)
    try:
        async with aiohttp.ClientSession() as s:
            page = await (await s.get(url)).text()
            assert "&lt;b&gt;pentola" in page and "<b>pentola" not in page
            await s.post(url + "task", data={"id": task.id, "esito": "annulla"})
            await s.post(url + "rule", data={"id": "1"})
            await s.post(url + "goal", data={"room": "Cucina"})
            assert (await s.post(url + "rule", data={"id": "x"})).status == 200
            assert mem.open_tasks() == [] and mem.rules() == []
            assert brain.goal(brain.cfg.room("cucina")) == "Cucina in ordine"

            async def giu(e):
                raise RuntimeError("502")
            ha.state = giu
            r = await s.get(url)
            assert r.status == 200 and "non risponde" in await r.text()
    finally:
        await runner.cleanup()


@aio
async def test_pannello_solo_da_home_assistant(env, monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "x")
    runner, url = await pannello(env[0])
    try:
        async with aiohttp.ClientSession() as s:
            assert (await s.get(url)).status == 403
    finally:
        await runner.cleanup()


@aio
async def test_senza_chiave_il_pannello_dice_cosa_manca(env):
    brain = env[0]
    brain.llm = UnconfiguredLLM("Manca gemini_api_key nelle opzioni")
    await brain.tick()
    runner, url = await pannello(brain)
    try:
        async with aiohttp.ClientSession() as s:
            assert "Manca gemini_api_key" in await (await s.get(url)).text()
    finally:
        await runner.cleanup()


@aio
async def test_proponi_risponde_dall_echo_che_ha_chiesto(env):
    brain, ha, llm, mem, clock = env
    ha.states["assist_satellite.echo_sala"] = "idle"  # nessun movimento: senza satellite andrebbe al telefono
    llm.vision_results = [nuovo("Sgombra il tavolo.")]
    await brain.on_command({"data": {"command": "proponi", "satellite": "assist_satellite.echo_sala"}})
    await asyncio.sleep(0)
    assert [c[2]["entity_id"] for c in ha.calls if c[1] == "start_conversation"] == ["assist_satellite.echo_sala"]
    clock.advance(4)  # passato il tempo della richiesta si torna al movimento
    assert await brain._locate_auto() is None


@aio
async def test_errore_http_senza_token():
    from aiohttp import web
    from app.ha import HAClient
    import aiohttp

    async def rotto(_):
        return web.Response(status=500)
    app = web.Application()
    app.router.add_get("/{tail:.*}", rotto)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        async with aiohttp.ClientSession() as s:
            ha = HAClient.__new__(HAClient)
            ha.session, ha.token = s, "SEGRETO"
            ha.api = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
            for call in (ha.camera_snapshot("camera.x"), ha.get_state("light.x")):
                with pytest.raises(RuntimeError) as err:
                    await call
                assert "500" in str(err.value) and "SEGRETO" not in repr(err.value)
    finally:
        await runner.cleanup()


@aio
@pytest.mark.parametrize("eventi, sat, eta, atteso", [
    (["run-start", "stt-start", "stt-vad-end", "stt-end"], "assist_satellite.studio", 5, False),
    (["run-start", "stt-start", "stt-vad-start", "stt-vad-end", "stt-end"], "assist_satellite.studio", 5, True),
    (["run-start", "stt-start", "stt-end"], "assist_satellite.studio", 5, True),  # nessuno sa se c'era voce
    (["run-start", "stt-start", "stt-vad-end", "stt-end"], "assist_satellite.sala", 5, True),  # un altro Echo
    (["run-start", "stt-start", "stt-vad-end", "stt-end"], "assist_satellite.studio", 300, True),  # troppo vecchio
])
async def test_ascolto_senza_voce(eventi, sat, eta, atteso):
    from datetime import datetime, timedelta, timezone
    from app.ha import HAClient
    ora = datetime.now(timezone.utc)

    def run(i, secondi):
        return {"pipeline_run_id": i, "timestamp": (ora - timedelta(seconds=secondi)).isoformat()}
    parlato = [{"type": t, "data": {"satellite_id": "assist_satellite.studio"}}
               for t in ("run-start", "stt-vad-start", "stt-vad-end")]
    risposte = {
        "assist_pipeline/pipeline/list": lambda m: {"pipelines": [{"id": "casa"}, {"id": "ai"}]},
        "assist_pipeline/pipeline_debug/list": lambda m: {"pipeline_runs": (
            [run("prima", eta + 20), run("ultimo", eta)] if m["pipeline_id"] == "ai" else [])},
        "assist_pipeline/pipeline_debug/get": lambda m: {"events": parlato if m["pipeline_run_id"] == "prima" else [
            {"type": t, "data": {"satellite_id": "assist_satellite.studio"} if t == "run-start" else None}
            for t in eventi]},
    }

    async def ws(request):
        w = web.WebSocketResponse()
        await w.prepare(request)
        await w.send_json({"type": "auth_required"})
        await w.receive_json()
        await w.send_json({"type": "auth_ok"})
        async for raw in w:
            m = raw.json()
            await w.send_json({"id": m["id"], "type": "result", "success": True, "result": risposte[m["type"]](m)})
        return w
    app = web.Application()
    app.router.add_get("/", ws)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        async with aiohttp.ClientSession() as s:
            ha = HAClient.__new__(HAClient)
            ha.session, ha.token = s, "x"
            ha.ws_url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
            assert await ha.heard_voice(sat) is atteso
    finally:
        await runner.cleanup()


@aio
async def test_controllo_voce_non_riuscito_tiene_la_risposta(env):
    brain, ha, llm, mem, clock = env
    t = await proposto(env)

    async def rotto(_):
        raise RuntimeError("giù")
    ha.heard_voice = rotto
    await brain.on_feedback_event({"data": {"task_id": t.id, "esito": "fatto", "canale": "voce"}})
    assert mem.task(t.id).status == "da_verificare"


# ------------------------------------------------------------------ coda, fatto a voce e priorità
def comando(brain, cmd, **kw):
    return brain.on_command({"data": {"command": cmd, "satellite": "assist_satellite.letto", **kw}})


def dette(ha):
    return [c[2].get("start_message") or c[2].get("message") for c in ha.calls if c[0] == "assist_satellite"]


@aio
async def test_prossimo_mette_in_coda_e_propone_un_altra_stanza(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"
    primo = await proposto(env)
    llm.vision_results = [nuovo("Sgombra la scrivania", "La scrivania?")]
    await comando(brain, "prossimo")
    await settle()
    assert mem.task(primo.id).status == "in_coda"
    assert [t.text for t in mem.open_tasks()] == ["Sgombra la scrivania"]
    assert ("notify", "mobile_app_tel", {"message": "clear_notification", "data": {"tag": f"hup_{primo.id}"}}) in ha.calls
    assert dette(ha) == ["La scrivania?"]
    assert "Metti la pentola" not in llm.prompts[-1]  # ha guardato lo studio, non di nuovo la cucina


@aio
async def test_prossimo_senza_altro_riprende_la_coda_a_turno(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"
    a = await proposto(env)
    llm.vision_results = [nuovo("B")]
    await comando(brain, "prossimo")
    await settle()
    b = mem.open_tasks()[0]
    clock.advance(1)
    await comando(brain, "prossimo")  # niente di nuovo da guardare: tocca al primo
    await settle()
    assert (mem.task(a.id).status, mem.task(b.id).status) == ("aperto", "in_coda")
    assert "In coda c'è: Metti la pentola" in dette(ha)[-1]


@aio
async def test_la_coda_torna_da_sola_dopo_un_controllo(env):
    brain, ha, llm, mem, clock = env
    t = await proposto(env)
    mem.update_task(t.id, status="in_coda", reminders=0, next_action_at=clock() + 1800)
    clock.advance(29)
    await brain.tick()
    assert mem.task(t.id).status == "in_coda" and len(llm.prompts) == 1  # stanza in coda: non la riguarda
    clock.advance(2)
    llm.vision_results = [verdetto(t, "non_fatto", "La pentola?")]
    await brain.tick()
    assert mem.task(t.id).status == "aperto" and mem.task(t.id).reminders == 1
    mem.update_task(t.id, status="in_coda", next_action_at=clock() + 9e9)
    clock.advance(25 * 60)
    ha.states["camera.cucina"] = "unavailable"
    await brain.tick()
    assert mem.task(t.id).status == "lasciato"


@aio
async def test_fatto_a_voce(env):
    brain, ha, llm, mem, clock = env
    await comando(brain, "fatto")
    assert dette(ha) == ["Adesso non c'è nessun compito attivo."]
    t = await proposto(env)
    altro = mem.add_task("Studio", "Sgombra la scrivania.", clock() + 9e9)
    mem.update_task(altro.id, status="in_coda")
    await comando(brain, "fatto")
    assert mem.task(t.id).status == "da_verificare"
    assert dette(ha)[-1] == ("Segnato come fatto: Metti la pentola nel lavello. In coda c'è: Sgombra la scrivania. "
                             "Se vuoi continuare, di': prossimo compito.")


@aio
async def test_prossimo_nel_dialogo_e_in_chat(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"
    a = await proposto(env)
    llm.vision_results = [nuovo("B")]
    await brain.on_feedback_event({"data": {"task_id": a.id, "esito": "prossimo"}})
    for _ in range(20):
        await settle()
    b = mem.open_tasks()[0]
    assert b.text == "B" and mem.task(a.id).status == "in_coda"
    res = await brain._tool("registra_esito", {"task_id": b.id, "esito": "prossimo"}, "telegram")
    assert res["compito"]["task_id"] == a.id
    assert await brain.cancel_tasks() == 2  # annulla anche la coda


@aio
async def test_prossimo_in_privacy_non_tocca_il_compito(env):
    brain, ha, llm, mem, clock = env
    t = await proposto(env)
    ha.states["input_boolean.privacy"] = "on"
    await comando(brain, "prossimo")
    assert mem.task(t.id).status == "aperto"


@aio
async def test_risponde_dall_echo_anche_se_sta_finendo_di_parlare(env, monkeypatch):
    brain, ha, llm, mem, clock = env
    ha.states["assist_satellite.letto"] = "responding"
    attese = []

    async def attesa(s):
        attese.append(s)
        if len(attese) == 3:
            ha.states["assist_satellite.letto"] = "idle"
    monkeypatch.setattr("app.brain.asyncio.sleep", attesa)
    await comando(brain, "fatto")
    assert len(attese) == 3 and len(dette(ha)) == 1


@aio
async def test_priorita_delle_stanze(env):
    brain, ha, llm, mem, clock = env
    ha.states["camera.studio"] = "idle"
    names = lambda: [r.name for r in brain.rooms()]  # noqa: E731
    assert names() == ["Cucina", "Studio"]
    await comando(brain, "priorita", stanza="studio")
    assert names() == ["Studio", "Cucina"]
    llm.vision_results = [nuovo("Sgombra la scrivania")]
    await brain.tick()
    assert mem.open_tasks()[0].room == "Studio" and len(llm.prompts) == 1
    brain.raise_priority(brain.cfg.room("Cucina"))
    assert names() == ["Cucina", "Studio"]
    assert (await brain._tool("imposta_priorita", {"stanze": ["studio"]}, "telegram"))["ordine"] == ["Studio", "Cucina"]
    assert "errore" in await brain._tool("imposta_priorita", {"stanze": ["garage"]}, "telegram")


@aio
async def test_pannello_coda_e_priorita(env):
    from aiohttp.test_utils import TestClient, TestServer
    brain, ha, llm, mem, clock = env
    t = await proposto(env)
    mem.update_task(t.id, status="in_coda")
    async with TestClient(TestServer(web_mod.make_app(brain))) as c:
        page = await (await c.post("/priority", data={"room": "Studio"})).text()
        assert page.index("<strong>Studio") < page.index("<strong>Cucina") and "in coda" in page
        assert 'value="prossimo"' not in page
        await c.post("/task", data={"id": t.id, "esito": "fatto"})
    assert mem.task(t.id).status == "da_verificare"


# ------------------------------------------------------------------ assistente AI solo durante il dialogo
SELECT = "select.echo_sala_assistant"


@pytest.fixture
def echo(env, monkeypatch):
    brain, ha, llm, mem, clock = env
    ha.states.update({"assist_satellite.echo_sala_assist_satellite": "idle", SELECT: "Comandi casa"})
    eventi = []

    async def call(domain, service, data=None, return_response=False):
        ha.calls.append((domain, service, data))
        if domain == "select":
            ha.states[data["entity_id"]] = data["option"]
            eventi.append(data["option"])
        elif service == "start_conversation":
            eventi.append(f"parla con {ha.states[SELECT]}")
    ha.call_service = call

    async def subito(_s):
        eventi.append("attesa")
    monkeypatch.setattr("app.brain.asyncio.sleep", subito)
    return eventi


@aio
async def test_dialogo_con_gemini_poi_torna_comandi_casa(env, echo):
    brain, ha, llm, mem, clock = env
    t = mem.add_task("Cucina", "Pentola", clock() + 9e9)
    await brain._voice("assist_satellite.echo_sala_assist_satellite", t, "La pentola?", True)
    assert echo == ["Gemini?", "parla con Gemini?", "attesa", "attesa", "attesa", "Comandi casa"]
    assert mem.get("pipeline_restore") is None


@aio
async def test_assistente_ripristinato_anche_se_la_voce_fallisce(env, echo):
    brain, ha, llm, mem, clock = env
    call = ha.call_service

    async def rotto(domain, service, data=None, return_response=False):
        if service == "start_conversation":
            raise RuntimeError("giù")
        await call(domain, service, data)
    ha.call_service = rotto
    t = mem.add_task("Cucina", "Pentola", clock() + 9e9)
    await brain._voice("assist_satellite.echo_sala_assist_satellite", t, "La pentola?", True)
    assert ha.states[SELECT] == "Comandi casa"


@aio
async def test_assistente_ripristinato_dopo_un_riavvio_a_meta_dialogo(env, echo):
    brain, ha, llm, mem, clock = env
    mem.set("pipeline_restore", [SELECT, "Comandi casa"])
    ha.states[SELECT] = "unavailable"
    await brain._restore_pipeline()
    assert mem.get("pipeline_restore")  # Echo scollegato: riprova
    ha.states[SELECT] = "Gemini?"
    ha.states["input_boolean.privacy"] = "on"  # anche in pausa
    await brain.tick()
    assert ha.states[SELECT] == "Comandi casa" and mem.get("pipeline_restore") is None


@aio
async def test_due_dialoghi_di_fila_non_lasciano_gemini(env, echo):
    import asyncio
    brain, ha, llm, mem, clock = env
    t = mem.add_task("Cucina", "Pentola", clock() + 9e9)
    sat = "assist_satellite.echo_sala_assist_satellite"
    await asyncio.gather(brain._voice(sat, t, "Uno?", True), brain._voice(sat, t, "Due?", True))
    assert ha.states[SELECT] == "Comandi casa"
    assert [e for e in echo if e != "attesa"] == ["Gemini?", "parla con Gemini?", "Comandi casa"] * 2
