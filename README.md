# OrtixifyBot Telegram Bot

Questo bot scarica da YouTube e invia in chat:
- thumbnail (foto)
- video
- audio

Usa cache su SQLite tramite `file_id` Telegram.

## Limite upload (importante)

Con i server ufficiali `https://api.telegram.org` l’upload via Bot API è limitato (documentato) a ~50MB.
Per inviare file grandi (fino a ~2GB) devi usare un **Local Bot API Server** e puntare il bot su quello.

Se vedi errori tipo “Download incompleto (rimasti file .part)”, significa che `yt-dlp` non ha completato
il download (spesso perché il file supera il limite effettivo quando usi i server ufficiali).

## Avvio rapido con Docker Compose (consigliato, sblocca fino a ~2GB)

1. Copia `.env.example` in `.env` e compila:
   - `BOT_TOKEN`
   - `ADMIN_USER_ID`
   - `TELEGRAM_API_ID` e `TELEGRAM_API_HASH` (da https://my.telegram.org)
2. Avvia:
   - `docker compose up -d --build`

Il bot userà automaticamente `API_BASE_URL=http://telegram-bot-api:8081` (Local Bot API Server).

## Avvio senza Docker (limite ~50MB)

1. Esporta variabili:
   - `export BOT_TOKEN=...`
   - `export ADMIN_USER_ID=...`
2. Avvia:
   - `python3 main.py`

## Config

- `BOT_TOKEN`: token BotFather
- `ADMIN_USER_ID`: il tuo user id Telegram
- `API_BASE_URL`: default `https://api.telegram.org` (per 2GB usa il local server)
- `DB_PATH`: default `bot_cache.sqlite3`
- `MAX_UPLOAD_BYTES`: limite massimo desiderato (2GB default). Su server ufficiali viene ridotto automaticamente.
- `ADMIN_CONTACT`: username (senza `@`) mostrato agli sponsor per chiedere il rinnovo. Vuoto = riga omessa.
- `BITCOIN_CHANNEL`: canale delle proposte di pubblicazione (default `@BitcoinPodcastTelegram`).

## Sponsor ("Consigliati")

Ogni messaggio del bot chiude con il blocco `Consigliati:` e una riga per sponsor attivo.
Senza sponsor attivi il blocco non compare.

Gestione dal pulsante **💼 Sponsor**, visibile e utilizzabile solo da `ADMIN_USER_ID`:
il pannello elenca gli sponsor, ognuno apre il proprio menu con ✏️ testo mostrato,
👤 proprietario, 🔄 rinnovo e 🗑️ rimozione. Il testo mostrato è libero: ci si mette un
nome, un link o un @handle (es. `@IlBarattoloBot`) e compare esattamente così.

Restano i comandi equivalenti:

- `/sponsor` — apre il pannello
- `/sponsor_add Nome Sponsor [@username_proprietario]`
- `/sponsor_remove Nome Sponsor`, `/sponsor_clear`

Uno sponsor dura **30 giorni**. Una settimana prima della scadenza il bot avvisa l'admin (con il
pulsante di rinnovo) e il proprietario, se ha già scritto al bot almeno una volta — è il motivo per
cui in fase di inserimento viene chiesto il suo username. Alla scadenza sparisce dai Consigliati e
parte un secondo avviso. Il rinnovo aggiunge 30 giorni alla scadenza se è ancora valida, altrimenti
riparte da oggi.

## Togliere la pubblicità

Chi non vuole il blocco «Consigliati» paga **una tantum** `AD_FREE_PRICE_SATS` sats (20.000 di
default) a `AD_FREE_PAYEE` e resta senza pubblicità per sempre.

Il bot non incassa: l'utente paga fuori, tocca «✅ Ho pagato», l'admin riceve la richiesta con il
profilo e conferma con ✅/❌. Solo allora scatta lo sblocco. Gestione anche da comandi:
`/adfree_list`, `/adfree_add USER_ID`, `/adfree_remove USER_ID`.

Due scelte volute: **l'admin non è sbloccabile**, perché i suoi messaggi vengono copiati sul canale
che deve mostrare gli sponsor; e i **tag dentro i file** restano quelli (canale + sponsor) anche per
chi ha pagato, perché il file è uno solo e viene riusato dalla cache per tutti.

## Link accettati

Basta che nel messaggio ci sia un link supportato: funziona anche se è in mezzo ad altro
testo, se il messaggio è inoltrato, se sta nella didascalia di una foto o di un video, o se
è nascosto dietro un testo formattato. Il bot isola il link e ignora il resto.

## Formato dei file inviati

- **Video**: `sendVideo` con miniatura esplicita (jpeg 320px generato con ffmpeg dalla copertina
  di YouTube) più durata, larghezza e altezza. Senza questi Telegram deve indovinare un frame di
  copertina da solo e spesso mostra un riquadro nero.
- **Audio**: ricodificato in **mp3 192k** da ffmpeg, con tag e copertina incorporati, inviato con
  mime `audio/mpeg`. Il flusso nativo di YouTube è opus in webm: Telegram lo accetta ma i telefoni
  non lo salvano come brano.
- **Nome file**: il titolo del video ripulito dai caratteri che non possono stare in un percorso
  (`_safe_filename`), non `video.mp4`. Vale per video, audio e copertina.
- **Metadati**: prima dell'invio ffmpeg riscrive i tag del file (senza ricodificare) con titolo,
  autore del canale di origine, e `BITCOIN_CHANNEL` + la lista degli sponsor attivi in
  `album`/`publisher`/`comment`. Restano nel file anche fuori da Telegram, quindi chi lo salva o lo
  rigira vede da dove arriva.

La cache dei `file_id` è versionata (`CACHE_FORMAT` in `storage.py`): alzando quel numero le voci
prodotte da versioni precedenti vengono ignorate e rigenerate al primo download successivo.

## Pubblicazione sul canale bitcoin

Le **iscrizioni dell'admin** sono il canale automatico: a ogni nuovo video di un canale seguito da
`ADMIN_USER_ID`, il bot scarica video e audio e li pubblica su `BITCOIN_CHANNEL` senza chiedere
niente — la scelta di cosa seguire è già il filtro.

Per tutto il resto serve l'approvazione: quando titolo, descrizione, tag o canale di un video
contengono termini esplicitamente bitcoin (`bitcoin`, `btc`, `sats`, `satoshi`, `nakamoto`,
`halving`, `hodl`, `lightning network`, `taproot`, `₿`…), il bot manda all'admin una proposta con i
termini trovati e i pulsanti ✅ Pubblica / ❌ Scarta.

## Cookie di YouTube (verifica anti-bot)

Se YouTube risponde "Sign in to confirm you're not a bot", l'IP del server è stato segnalato e servono i
cookie di un account loggato (meglio un account secondario). Esportali in formato Netscape da un browser
(es. estensione "Get cookies.txt LOCALLY", da una finestra privata su youtube.com, poi chiudila senza
uscire dall'account) e copiali nel volume del bot:

```bash
docker cp cookies.txt ytdownloader-ortixify-bot-1:/data/cookies.txt
```

Il file si rilegge a ogni download, non serve riavviare. Quando scadono il bot avvisa l'admin.

Lo stesso file può contenere anche i cookie di **instagram.com** (sempre un account secondario: Instagram
può bloccarlo): servono per i reel che senza login danno "Instagram sent an empty media response".

## Aiutanti: altri dispositivi che scaricano per il Pi

Con `WORKER_TOKEN` nel `.env` del Pi il bot apre la porta 8766 sulla rete di casa e affida i link agli
aiutanti (`worker.py` su PC, tablet...): il Pi prepara solo il messaggio (didascalia, copertina, sponsor),
l'aiutante scarica, converte e lo invia lui su Telegram con il token del bot. Ogni 15 s l'aiutante dice
al Pi a che punto è; se tace per 60 s, o resta fermo sullo stesso punto per 10 minuti, il Pi lo ferma e
rifà il link da sé. Dai server ufficiali un bot carica al massimo 50 MB: per i file più grandi l'aiutante
deve avere un suo Local Bot API Server (`WORKER_BOT_API`), altrimenti il Pi riprende il link.
Il Pi ne fa 2 alla volta da solo, più uno per ogni aiutante libero.

- Su un PC con Docker: `WORKER_TOKEN=... TELEGRAM_API_ID=... TELEGRAM_API_HASH=... scripts/worker.sh [http://192.168.1.21:8766] [nome]`
  (id e hash come nel `.env` del Pi: avviano anche un Local Bot API Server sul PC, così l'aiutante invia fino a 2 GB)
- Senza Docker (es. Termux su Android, non ancora provato): Python 3.11, ffmpeg e `pip install -r requirements.txt`,
  poi `ORTIXIFY_URL=http://192.168.1.21:8766 WORKER_TOKEN=... WORKER_NAME=tablet python worker.py`
- `/aiutanti` (solo admin) mostra chi è collegato, cosa sta scaricando e quanti download ha fatto.

Gli aiutanti usano la stessa linea di casa: aggiungono CPU e RAM, non banda né un IP diverso.

## Deploy sul Pi

```bash
ssh dietpi@192.168.1.21 'cd ~/Bot/YTDownloader && scripts/deploy.sh'            # solo ortixify-bot
ssh dietpi@192.168.1.21 'cd ~/Bot/YTDownloader && scripts/deploy.sh publisher'  # altri servizi
```

Lo script allinea il checkout a `origin/main` (e si ferma se non ci riesce), costruisce l'immagine,
aspetta che il bot non stia scaricando nulla e solo allora lo riavvia. Ogni lunedì alle 04:30 il cron
del Pi lancia `scripts/deploy.sh --fresh`, che reinstalla le dipendenze Python: così yt-dlp resta
all'ultima versione (log in `~/Bot/ortixify-deploy.log`).

## Test

```bash
scripts/test.sh   # pytest nell'immagine del bot, su un database temporaneo
```

## Iscrizioni ai canali

`/sub` accetta il link di un canale (`@handle`, `/channel/UC…`) o di un qualsiasi video del canale.
Ogni 10 minuti il bot legge il feed RSS del canale e scarica i video nuovi (al massimo 3 per giro).

## Publisher: un video orizzontale + uno verticale su tutte le piattaforme

Servizio a parte (`publisher/`, profilo compose `publisher`) che osserva `~/Pubblica` sul Pi,
sincronizzata con Syncthing.

1. Crea una cartella per video, es. `~/Pubblica/lancio-nodo/`, e mettici il video orizzontale
   e quello verticale (nomi liberi: l'orientamento lo legge ffprobe). Facoltativi:
   - `note.txt`: indicazioni per i testi (link, fonti, crediti obbligatori, tono);
   - un `.srt`: usato come trascrizione e caricato come sottotitoli sul video che dura quanto lui;
   - un'immagine (`.jpg`/`.png`): miniatura del video lungo su YouTube.
2. Quando i file smettono di crescere da 2 minuti, il Pi trascrive l'audio (faster-whisper,
   primi 15 minuti, saltato se c'è un `.srt`) e Claude scrive i testi per ogni piattaforma in
   `post.yaml`. Arriva un messaggio da @OrtixifyBot.
3. Correggi `post.yaml`, togli da `piattaforme` quelle da saltare, metti `pubblica: si` e salva.
4. L'esito per piattaforma (link o errore) finisce in `stato.yaml`. Se tutto va bene la cartella
   si sposta in `~/Pubblica/_pubblicati/`; se qualcosa fallisce, salvare di nuovo `post.yaml`
   riprova solo le piattaforme fallite.

| Piattaforma | Video | Note |
|---|---|---|
| youtube | orizzontale | |
| shorts | verticale | solo se dura al massimo 3 minuti |
| nostr | orizzontale | kind 21 (NIP-71) + la stessa cosa come nota kind 1 nel feed, file su Blossom |
| nostr_storia | verticale | storia: solo kind 22 (client di video brevi), niente nota nel feed, scade dopo `NOSTR_STORY_HOURS` (24, 0 = mai); didascalia da `nostr_storia.text` o dal titolo Shorts |
| instagram | verticale (orizzontale se manca) | Reel anche nel feed, da 3 s a 15 min; testo da `instagram.text`/`instagram.hashtags`, altrimenti quello di `nostr` |
| instagram_storia | verticale | storia, al massimo 60 s; l'API non accetta didascalie sulle storie |

Sul canale ogni video esce come rich message: video con copertina, titolo in grassetto, paragrafo che inizia con un'emoji, crediti in un menu a tendina chiuso. La domenica il riepilogo elenca i video della settimana e sotto ognuno i suoi short (collegati dal link «Video completo»).

La domenica dalle 20:00 il publisher manda in privato all'admin il prossimo argomento da trattare, scelto da Claude sui numeri di YouTube (pubblici; con Analytics se il login YouTube include `yt-analytics.readonly`) e sulle visualizzazioni dei post del canale; le proposte passate restano in `/data/insights_history.json`.

`nostr`, `nostr_storia`, `instagram`, `instagram_storia`, `telegram` e `storia` non hanno uscite programmate: con `programma` aspettano sul Pi fino a quell'ora.

Su YouTube, per farsi trovare e seguire: titolo con la parola chiave in testa, prime righe della
descrizione pensate per la ricerca, capitoli (video di almeno 3 minuti), 3 hashtag, 10-15 tag,
categoria scelta da Claude, sottotitoli dal `.srt`, miniatura, link "Iscriviti" con
`?sub_confirmation=1`, lo Short che rimanda al video lungo, e in `post.yaml` `programma`
(uscita programmata) e `playlist`. Gli extra che falliscono (es. miniatura su un canale non
verificato) finiscono come avvisi in `stato.yaml` senza bloccare il caricamento.

Una piattaforma senza credenziali resta in `post.yaml` e fallisce con "credenziali mancanti":
aggiunte le credenziali, salvare di nuovo `post.yaml` la ritenta. Credenziali:

- **Claude**: `ANTHROPIC_API_KEY`.
- **YouTube**: progetto Google Cloud con YouTube Data API v3, client OAuth "Desktop app",
  schermata di consenso **in produzione** (in "Testing" il refresh token scade dopo 7 giorni).
  Poi sul portatile: `python -m publisher.auth youtube`. Finché il progetto non passa l'audit
  di Google, i video caricati via API restano **privati**.
- **Nostr**, senza mettere la nsec sul Pi (NIP-46): sul Pi
  `docker exec -it ytdownloader-publisher-1 python -m publisher.auth nostr` stampa un link
  `nostrconnect://` (e un QR se c'è `qrencode`) da incollare nell'app che custodisce la chiave
  (Amber, nsec.app...); in alternativa gli si passa un `bunker://` copiato dall'app. Una volta
  approvato stampa `NOSTR_BUNKER` e `NOSTR_CLIENT_KEY` per il `.env` (la client key è usa e getta:
  revocandola nell'app il Pi non firma più). Il video orizzontale chiede 4 firme (2 upload Blossom,
  kind 21 e 1), la storia 3 (2 upload, kind 22): nell'app conviene concedere "sempre" a questi kind, altrimenti vanno approvate a
  mano entro 2 minuti. In alternativa `NOSTR_NSEC` (nsec o hex). Poi `NOSTR_RELAYS`, `BLOSSOM_SERVER`.
- **Instagram**: account professionale (creator o business, non serve una pagina Facebook). App su
  developers.facebook.com con il prodotto "Instagram API with Instagram login", l'account aggiunto
  come tester (accettare l'invito da Instagram, Impostazioni > App e siti web), poi "Generate token"
  in "API setup with Instagram login" con i permessi `instagram_business_basic` e
  `instagram_business_content_publish`. `python -m publisher.auth instagram <token>` controlla il
  token e stampa `INSTAGRAM_TOKEN` e `INSTAGRAM_USER_ID` per il `.env`. Il token dura 60 giorni: il
  publisher lo rinnova da solo ogni settimana (in `/data/instagram_token.json`), basta che resti acceso.

Avvio: `docker compose --profile ortixify --profile publisher up -d --build`.
