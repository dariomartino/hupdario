# Hup locale

Un assistente proattivo in stile [Hup](https://www.withhup.com) che gira come app di Home Assistant.
Guarda le stanze dalle telecamere, ti propone un compito alla volta per tenerle in ordine, ne parla
con te a voce (View Assist / satelliti Assist), via notifica dell'app Home Assistant o su Telegram,
e verifica da solo quando hai finito.

## Come funziona

- **Quando guarda:** a intervalli regolari, qualche minuto dopo che sei uscito dalla stanza, oppure
  quando glielo chiedi. Da solo lo fa soltanto se sei in casa, non stai dormendo e non è la fascia di
  silenzio. Se la stanza non è cambiata dall'ultima volta non chiama nemmeno l'AI (ma ogni 3 ore guarda
  comunque).
- **Cosa fa:** propone un compito alla volta. Poi ricontrolla, confrontando la foto di quando l'ha
  proposto con quella attuale: se l'hai fatto ti fa i complimenti, altrimenti te lo ricorda (fino a
  `max_reminders` volte, poi lascia perdere). Se dici "fatto" si fida, anche se dalla foto non sembra.
- **Quando hai tempo:** scrivigli "ho 10 minuti, cosa faccio?" o usa il pulsante nel pannello: guarda le
  stanze e ti propone una cosa sola.
- **Dove ti parla:** capisce dove sei dai sensori di movimento e da ciò che vede la telecamera. Se in
  quella stanza c'è un satellite vocale avvia un dialogo; se c'è un altoparlante (Echo o Google Nest)
  te lo dice a voce e ti manda la notifica con i pulsanti *Fatto*, *Dopo* e *Va bene così* (*Rispondi*
  se Telegram non è configurato); altrimenti solo la notifica. Telegram è la chat libera.
- **Privacy:** in privacy, a *Pulizie mode* spento o se non riesce a leggere quegli interruttori, non
  scatta foto da nessuna strada, nemmeno su richiesta. L'AI può attivare la privacy ma non toglierla.
  Le foto vanno al fornitore AI scelto; l'app non le salva su disco. Quelle che chiedi su Telegram
  restano nella chat. Le notifiche mostrano l'immagine del momento, caricata dal telefono.
- **Memoria:** ricorda i compiti, le tue risposte e le eccezioni ("lo stendino sta lì apposta").
  Quando dici che una cosa va bene così, diventa una regola e non te la ripropone.

## Cosa serve in Home Assistant

Già creati durante la configurazione:

- `script.hup_risposta` (*Hup · Registra risposta*), esposto ad Assist: l'AI della conversazione
  vocale lo usa per passare la tua risposta all'app. Se non è esposto, Hup parla ma non sente le risposte.
- `input_boolean.hup_dormo` (*Hup · Dormo*): quando è acceso l'assistente non parla. L'automazione
  *🤖 Hup · Stato sonno* lo spegne al primo movimento in cucina del mattino (o alle 12).
- `input_boolean.telecamere_in_privacy` (*Telecamere in privacy*) e l'automazione
  *🔒 Sicurezza · Privacy telecamere*: le telecamere restano sempre accese, tranne in privacy, che
  le spegne dalla presa. La privacy si attiva da sola con *Ospiti in casa*; puoi attivarla anche a
  voce ("attiva privacy telecamere", se esponi l'interruttore ad Assist: in quel caso però l'assistente vocale
  può anche toglierla) o scrivendolo al bot. In
  privacy l'assistente si mette in pausa.
- Per le risposte a voce serve un assistente con un agente di conversazione AI (es. Google AI
  Conversation) e il controllo di Home Assistant attivo (API *Assist*). Scrivi il suo nome in `reply_pipeline`:
  Hup lo imposta come primo assistente dell'Echo solo durante il dialogo (`none` per non cambiarlo mai).

## Installazione

1. **Impostazioni → App → Store delle app → ⋮ → Repository**, aggiungi l'URL di questo repository.
2. Installa **Hup locale**.
3. Nella scheda **Configurazione** inserisci almeno `gemini_api_key` (oppure `llm_provider: anthropic`
   e `anthropic_api_key`), poi avvia l'app.
4. Apri il pannello **Hup** nella barra laterale per vedere compiti, regole e diario.

### Telegram

1. Su Telegram scrivi a **@BotFather**, comando `/newbot`, e copia il token in `telegram_bot_token`.
2. Avvia l'app, scrivi un messaggio qualsiasi al tuo bot: ti risponderà con il tuo *chat id*.
3. Copialo in `telegram_chat_id` e riavvia l'app. Il bot risponde solo a quella chat.

## Opzioni principali

| Opzione | Significato |
|---|---|
| `rooms` | Stanze da seguire: nome, telecamera, sensore di movimento, satellite vocale o altoparlante (`media_player.…` o `notify.…`; `none` per disattivarlo), obiettivo in linguaggio naturale. L'ordine è la priorità iniziale, poi si cambia dal pannello, a voce o in chat |
| `satellites` | Satelliti vocali e i sensori di movimento che dicono se sei lì vicino |
| `check_interval_minutes` | Ogni quanto ricontrollare una stanza (se è cambiata) |
| `max_open_tasks` | Quanti compiti al massimo possono essere aperti in tutta la casa. Se esiste l'aiutante `max_tasks_entity` (*Hup · Compiti massimi*) vale il suo valore |
| `speakers` / `speaker_select` | Gli altoparlanti disponibili e il selettore *Hup · Altoparlante avvisi*: "Automatico" parla dove sei, "Solo telefono" solo notifiche, oppure scegli un altoparlante fisso |
| `system_entity` | Interruttore generale *Pulizie mode*: spento = telecamere spente e assistente fermo anche se sei in casa; riacceso = riparte tutto |
| `camera_power_entity` | La presa che alimenta le telecamere: se è spenta Hup non prova a guardare |
| `privacy_entity` | L'interruttore che mette in pausa l'assistente e le telecamere |
| `reminder_minutes` / `postpone_minutes` | Attesa prima di un promemoria / dopo un "dopo". Per il secondo, se esiste l'aiutante `postpone_entity` (*Hup · Rimanda*) vale il suo valore |
| `quiet_hours_start` / `quiet_hours_end` | Fascia in cui l'assistente non parla mai a voce |
| `personality` | Il carattere dell'assistente |

Per disattivare un'entità facoltativa scrivi `none`.

## Comandi da Home Assistant

Lancia l'evento `hup_command` (per esempio da uno script o da Strumenti → Eventi):

- `command: annulla_compiti` (con `stanza` facoltativa): annulla i compiti aperti senza salvarli come regole
- `command: controlla`, `stanza: Cucina`, `annuncia: true`: controlla subito; se è tutto a posto lo dice
- `command: proponi` (con `satellite` facoltativo, l'Echo da cui rispondere): guarda le stanze e propone una sola cosa da fare
- `command: prossimo` (con `satellite` facoltativo): mette in coda il compito attuale e ne propone un altro
- `command: fatto` (con `satellite` facoltativo): segna come fatto il compito attuale
- `command: priorita`, `stanza: Cucina`: la stanza diventa la più importante

## Sviluppo

```bash
pip install -r hup_locale/requirements.txt pytest pytest-asyncio
python -m pytest tests
```
