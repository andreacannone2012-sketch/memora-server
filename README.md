# Memora Server

Server privato che gira sul tuo NAS (**ZimaOS**) e **riceve le lezioni registrate dall'app Android Memora**:
audio, titolo, materia, appunti e segnalibri. L'app registra tutto sul telefono anche senza Internet; quando c'è
rete invia ogni lezione qui. Se modifichi titolo, materia, appunti o segnalibri, l'app reinvia la lezione e il
server **aggiorna solo i metadati** (l'audio, se identico, non viene riscritto).

- **Non perde file**: un audio ricevuto a metà non risulta mai salvato (file temporaneo → `fsync` → rename atomico).
- **Sicuro**: token segreto, container non root a filesystem di sola lettura, nessun segreto nei log.
- **HTTPS**: lo gestisci tu (già configurato). Il server parla `http` sulla porta 8080 e il tuo proxy/tunnel gli inoltra le richieste.

---

## Installazione veloce (consigliata): un solo YAML

L'immagine Docker viene costruita e pubblicata **automaticamente da GitHub** (cartella `.github/workflows`).
Su ZimaOS incolli un solo file, senza terminale e senza build.

1. **Crea un repository su GitHub** (privato o pubblico) e carica tutto il contenuto di questa cartella
   (compresa la cartella nascosta `.github`). Da terminale: `git init && git add -A && git commit -m memora && git branch -M main && git remote add origin <URL> && git push -u origin main`.
2. Su GitHub apri la scheda **Actions**: parte da sola `build-and-publish` (test + build amd64/arm64). Dura 5–10 minuti;
   deve diventare verde. Se Actions è disattivato, abilitalo quando richiesto.
3. **Rendi pubblico il pacchetto** (una volta sola, così ZimaOS lo scarica senza login):
   GitHub → il tuo profilo → *Packages* → `memora-server` → *Package settings* → *Change visibility* → **Public**.
4. Apri l'esecuzione conclusa di Actions: nel **riepilogo** trovi il YAML già pronto con il tuo utente GitHub
   (in alternativa usa `docker-compose.zimaos.yml` e sostituisci `GITHUB_UTENTE` con il tuo utente in minuscolo).
5. Genera un token (nel terminale ZimaOS `openssl rand -hex 32`, o qualsiasi generatore di password da 32+ caratteri)
   e sostituisci `INCOLLA_QUI_IL_TUO_TOKEN`. Con il valore d'esempio il server rifiuta di partire.
6. ZimaOS → *App Store* → **Installa un'app personalizzata** → incolla il YAML → *Installa*.
   I dati finiscono in `/DATA/AppData/memora/data`.
7. Punta il tuo HTTPS a `http://<IP-NAS>:8080` (requisiti del proxy: §2) e inserisci URL e token nell'app.

**Aggiornare**: ogni push su `main` ripubblica `:latest`. Su ZimaOS basta riavviare/aggiornare l'app (il file usa
`pull_policy: always`). Per versioni fisse: `git tag v1.0.1 && git push --tags` pubblica anche `:1.0.1`.

---

## 1. Metodo alternativo: build sul NAS da terminale

1. **Copia la cartella** `memora-server/` sul NAS (app *Files* → ad esempio `AppData/memora-server`, cioè
   `/DATA/AppData/memora-server`).
2. **Apri un terminale** sul NAS (*Impostazioni → Developer → Terminal*, oppure SSH) e genera il token:

   ```sh
   cd /DATA/AppData/memora-server
   ./scripts/generate-token.sh --write-env
   ```

   Crea `.env` con un token casuale a 256 bit. Con `cat .env` copia il valore di `MEMORA_API_TOKEN`: lo inserirai nell'app.
3. **Avvia** (la prima volta costruisce l'immagine, 1–2 minuti):

   ```sh
   docker compose up -d --build
   docker compose ps                              # memora deve diventare "healthy"
   curl http://127.0.0.1:8080/api/v1/health       # {"status":"ok","version":"1.0.0"}
   ```

4. **Prova l'upload** come lo fa l'app:

   ```sh
   ./scripts/test-upload.sh http://127.0.0.1:8080
   ```

   Deve finire con `TUTTO OK`.
5. **Punta il tuo HTTPS al server**: il reverse proxy/tunnel deve inoltrare a `http://<IP-NAS>:8080`
   (porta cambiabile con `MEMORA_HOST_PORT`; con il YAML veloce cambia il mapping `ports`). Se il proxy gira sullo stesso NAS puoi mettere `MEMORA_BIND_ADDR=127.0.0.1`
   in `.env` per non esporre la porta alla LAN.
6. I dati stanno in `/DATA/AppData/memora/data` (cambiabile con `MEMORA_DATA_DIR`).

> **Alternativa dall'interfaccia ZimaOS ("Installa un'app personalizzata")**: costruisci prima l'immagine da terminale
> (`docker build -t memora-server:1.0.0 .`), poi incolla `docker-compose.yml` nella finestra di installazione e
> sostituisci `${MEMORA_API_TOKEN:?…}` con il tuo token. Il blocco `x-casaos` fornisce titolo, descrizioni (it/en),
> porta e volumi.

## 2. Requisiti del tuo proxy HTTPS

L'app invia file di **GB** in streaming, con body **chunked** (senza `Content-Length`). Il proxy deve quindi:

- **non bufferizzare** il body della richiesta (nginx: `proxy_request_buffering off;`, `proxy_http_version 1.1;`);
- accettare body grandi: limite **≥ `MEMORA_MAX_UPLOAD_BYTES`** + margine (default 4 GiB → es. 5 GB;
  nginx: `client_max_body_size 5g;`) — se il proxy risponde 413, l'app lo considera un errore **permanente**;
- avere timeout lunghi su lettura/invio (nginx: `proxy_read_timeout`/`proxy_send_timeout` ≥ 15 min);
- (consigliato) inoltrare `X-Forwarded-For` e inserire l'IP del proxy in `MEMORA_TRUSTED_PROXIES`, così il
  rate limiting e i log vedono l'IP vero. Senza, tutti i client risultano avere l'IP del proxy.

Verifica dal browser **del telefono**: `https://<il-tuo-url>/api/v1/health` deve mostrare
`{"status":"ok","version":"1.0.0"}` senza avvisi di certificato (un certificato autofirmato fa fallire l'app).

## 3. Collegare l'app Android

*Impostazioni → Il tuo NAS* in Memora: **URL HTTPS** (senza `/api/...`) e **token**. Registra una lezione breve:
da "In coda" deve passare a sincronizzata. Controllo sul NAS:

```sh
curl -H "Authorization: Bearer $(grep ^MEMORA_API_TOKEN= .env | cut -d= -f2)" "http://127.0.0.1:8080/api/v1/lessons?limit=5"
```

## 4. Backup

Fai il backup di `/DATA/AppData/memora/data`, in particolare **`lessons/`**: è la fonte di verità (audio +
`metadata.json`). `memora.db` è solo un indice **ricostruibile** (§6). Esempio:

```sh
rsync -a --exclude 'tmp/' --exclude 'memora.db*' /DATA/AppData/memora/data/ /percorso/backup/memora/
```

Conserva anche `.env` (token) in un posto sicuro.

## 5. Aggiornamento

```sh
cd /DATA/AppData/memora-server
# sostituisci i file con la nuova versione (mantieni .env), poi:
docker compose up -d --build
```

I dati non vengono toccati. Per cambiare il token: `./scripts/generate-token.sh --write-env`, riavvia, aggiorna l'app.

## 6. Comandi utili

```sh
docker compose logs -f memora                                     # log JSON (mai token, titoli o appunti)
docker compose run --rm --no-deps memora python -m app reindex    # ricostruisce memora.db dal filesystem
docker compose run --rm --no-deps memora python -m app check-config
./scripts/lock-requirements.sh                                    # (opz.) fissa anche gli hash delle dipendenze
```

`reindex` si può eseguire a server acceso. Parte da solo all'avvio se il database manca o se un upload è stato
salvato ma l'indice non si è aggiornato.

## 7. Risoluzione problemi

| Sintomo | Causa probabile e rimedio |
|---|---|
| Il container si ferma subito, log `CONFIGURAZIONE NON VALIDA` | Token assente, < 32 caratteri o ancora quello d'esempio → `./scripts/generate-token.sh --write-env` |
| `docker compose` dice che `MEMORA_API_TOKEN` non è impostato | Manca il file `.env` nella cartella (crealo con lo script) |
| L'app dà errore su file grandi, ma `health` funziona | Il proxy bufferizza o limita il body (§2): causa tipica `413`/timeout del proxy |
| `permission denied` su `/data` | Il servizio `memora-init` non è partito: `docker compose up -d` lo rilancia |
| Upload con `507` nei log | Disco quasi pieno (resta libero `MEMORA_MIN_FREE_BYTES`): libera spazio, l'app riprova da sola |
| `401` dall'app | Token diverso da `.env`, o spazi/ritorni a capo copiati insieme al token |
| `429` | Troppi errori di autenticazione da quell'IP: attendi un minuto e correggi il token |
| `503` con `Retry-After` | Normale: stesso upload già in corso o troppi simultanei; l'app riprova |
| Lezione inviata ma assente nell'elenco | `docker compose run --rm --no-deps memora python -m app reindex` |

## 8. Sicurezza in breve

- Token confrontato **a tempo costante**; 10 errori/min per IP → `429`. `X-Forwarded-For` è letto **solo** da proxy
  elencati in `MEMORA_TRUSTED_PROXIES`.
- Il nome file inviato dal client **non è mai un percorso**: l'audio è sempre `audio.<ext>` nella cartella dell'`id`.
- Container: utente 10001, root FS read-only, `cap_drop: ALL`, `no-new-privileges`, porta 8080 non privilegiata.
- Nessun CORS, header di sicurezza su ogni risposta, nessun `DELETE` in questa versione.
- Un solo worker per volume (lock di istanza): protegge `/data` da due server contemporanei.

## 9. API (il contratto del client, immutabile)

| Metodo e percorso | Note |
|---|---|
| `POST /api/v1/lessons` | multipart `metadata` (JSON) + `audio`; `Authorization: Bearer`; `Idempotency-Key` = `metadata.id`. Upsert idempotente: `201` nuova, `200` aggiornata. Risposta `{"id","status":"created\|updated\|unchanged","audioSizeBytes","sha256"}` |
| `GET /api/v1/health` | senza auth: `{"status":"ok","version":"…"}` |
| `GET /api/v1/lessons?q=&limit=&offset=` | elenco paginato (max 200), ricerca full-text (FTS5) su titolo/materia/appunti |
| `GET /api/v1/lessons/{id}` | metadati completi + segnalibri |
| `GET /api/v1/lessons/{id}/audio` | file con `Range` (206), `ETag`, `Content-Type` corretto |

**Come il client interpreta gli esiti:** `2xx` = sincronizzata; `5xx`, `408`, `429` = riprova con backoff; ogni altro
`4xx` = errore permanente. Per questo ogni condizione transitoria usa solo 5xx/408/429:

| Esito | Status |
|---|---|
| stesso `id` già in upload · troppi upload · connessione caduta a metà | `503` + `Retry-After` |
| disco insufficiente (anche durante la scrittura) | `507` |
| upload fermo o troppo lungo | `408` |
| troppi errori di autenticazione | `429` |
| errore interno / di I/O | `500` |
| token errato `401` · metadata/multipart/Idempotency-Key non validi `400` · formato audio `415` · troppo grande `413` · `audioSizeBytes` ≠ byte ricevuti `422` | permanenti |

**Predisposizione per il futuro** (non implementato): colonne `transcript_status` / `summary_status`
(`none|queued|done|error`) e file `transcript.*` / `summary.*` accanto all'audio. Nessuna dipendenza AI/GPU.

## 10. Configurazione

Tutte le variabili sono commentate in [`.env.example`](.env.example). Principali: `MEMORA_API_TOKEN` (o
`MEMORA_API_TOKEN_FILE`), `MEMORA_MAX_UPLOAD_BYTES` (4 GiB), `MEMORA_MAX_CONCURRENT_UPLOADS` (4),
`MEMORA_UPLOAD_IDLE_TIMEOUT_SECONDS`, `MEMORA_UPLOAD_MAX_SECONDS` (min. 30 min), `MEMORA_TRUSTED_PROXIES`.

## 11. Sviluppo e test

Solo libreria standard: nessuna dipendenza di test.

```sh
python3 -m unittest discover -s tests -t . -v        # tutto, incluso l'upload da 1 GiB (servono ~1,5 GiB liberi)
MEMORA_TEST_BIG_MIB=64 python3 -m unittest discover -s tests -t .
docker build --target test .                         # stessi test dentro l'immagine (CI)
```

Struttura: `app/server.py` (ASGI, routing, auth, upload/download), `app/multipart.py` (parser in streaming),
`app/upload.py` (sink su file con SHA-256), `app/storage.py` (filesystem, rename atomici), `app/db.py`
(SQLite WAL + FTS5), `app/config.py`, `app/validation.py`, `app/ratelimit.py`, `app/logs.py`.

## 12. Limiti noti

- Nessun `DELETE`, nessuna interfaccia web, un solo token, un solo worker (per scelta).
- Non ho potuto eseguire Docker durante la costruzione: il compose è validato come YAML e la logica è testata,
  ma **il primo `docker compose up` sul NAS è la prova finale**.
- Il tag `python:3.12.8-slim-bookworm` è fissato da conoscenza pregressa: se non esiste più, cambia `PYTHON_IMAGE` nel Dockerfile.
- Gli hash delle dipendenze non sono inclusi (serve rete): `scripts/lock-requirements.sh` li genera.
- Lo spazio libero è controllato per ogni upload, non riservato tra upload simultanei: se il disco si riempie
  durante la scrittura, il server risponde `507` e scarta il temporaneo.

## HTTP o HTTPS

Di default il server parla HTTP (va bene in LAN/VPN: l'app Memora accetta sia `http://` sia `https://`).
Per HTTPS direttamente dal server imposta `MEMORA_TLS_CERT` e `MEMORA_TLS_KEY` (percorsi nel container,
es. `/data/tls/fullchain.pem`). In alternativa usa un reverse proxy. Con HTTP il token viaggia in chiaro.
