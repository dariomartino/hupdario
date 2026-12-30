# Novità

## 0.6.4

- Nel dialogo a voce Hup non fa più domande dopo la prima: ogni domanda riapriva il microfono e, con le frasi inventate dal silenzio, il dialogo andava avanti da solo. Se la frase non c'entra con il compito, chiude con "Va bene, ne riparliamo".

## 0.6.3

- Se dopo un messaggio nessuno parla, il riconoscimento vocale può inventare una frase ("Va bene"). Hup ora chiede a Home Assistant se in quell'ascolto c'era davvero una voce: se non c'era scarta la risposta, il compito resta com'era e arriva la notifica. Se Home Assistant non sa dirlo, la risposta vale.

## 0.6.2

- Aggiunto l'Echo Cucina: in cucina Hup parla e ascolta da lì. Il Nest della cucina resta come riserva quando l'Echo è occupato o scollegato.

## 0.6.1

- Quando Hup ti parla da un Echo, il primo assistente dell'Echo diventa per la durata del dialogo quello di `reply_pipeline` (*Gemini?*), poi torna quello di prima. Così "Alexa" può restare su un assistente senza AI e le risposte a voce a Hup vengono capite lo stesso.

## 0.6.0

- **Prossimo compito**: quello attuale va in coda e Hup ne propone un altro. Quando non trova altro di nuovo, riprende la coda. Un compito in coda torna da solo dopo il tempo di *Hup · Rimanda*, dopo un nuovo controllo con la foto; dopo 24 ore si chiude.
- **Fatto a voce**: segna il compito di cui Hup ha parlato per ultimo, senza dover essere in un dialogo.
- **Priorità delle stanze**: Hup parte dalla prima. Si cambia dal pannello, a voce o in chat.
- Tolti dai valori predefiniti gli altoparlanti Alexa, che non ci sono più.

## 0.5.1

- Se chiedi una proposta a voce, Hup risponde dall'Echo a cui hai parlato.
- Quando una foto o uno stato non si legge, il log non riporta più il token interno di Home Assistant.

## 0.5.0

**Privacy**
- In privacy, a *Pulizie mode* spento o se gli interruttori non sono leggibili, nessuna foto parte da nessuna strada.
- Se attivi la privacy durante un controllo, la foto o il risultato vengono buttati.
- L'AI può attivare la privacy ma non toglierla.
- Il pannello risponde solo a Home Assistant; il token di Telegram non compare più negli errori.

**Affidabilità**
- Un errore dell'AI, di Telegram o di Home Assistant non blocca più una stanza né ferma l'app.
- Chiuso un compito, Hup guarda se c'è altro da fare.
- Le risposte date mentre Hup sta controllando non vanno perse; i vecchi pulsanti non riaprono compiti chiusi.
- Il confronto tra foto nota gli oggetti piccoli e ignora i cambi di luce.
- I controlli delle stanze funzionano anche con i modelli Claude attuali.
- Un'opzione scritta male non impedisce l'avvio: il pannello la segnala.

**Meno insistente**
- Un compito aperto alla volta e un solo promemoria (valori predefiniti).
- Quando dici "fatto" si fida.
- "Ho 10 minuti, cosa faccio?" in chat, nel pannello o con il comando `proponi`.
- Pulsante "Va bene così" nelle notifiche.

**Pannello**
- Chiudere compiti, eliminare regole, ripristinare un obiettivo, vedere perché è in pausa.

**Da controllare dopo l'aggiornamento:** le opzioni già salvate restano quelle di prima. Satelliti e altoparlanti
nuovi e `max_reminders` vanno cambiati a mano nella configurazione. Il numero di compiti aperti si regola con
l'aiutante *Hup · Compiti massimi*, che vale più dell'opzione `max_open_tasks`.
