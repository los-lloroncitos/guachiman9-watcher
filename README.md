# guachiman9-watcher

Tres programas chicos, en Python y Docker Compose, que ayudan a mantener **[los-lloroncitos/guachiman9](https://github.com/los-lloroncitos/guachiman9)** desde una Mac mini:

| Carpeta / archivo | Qué hace |
|---|---|
| `watcher.py` | **Vigilante de PRs.** Revisa los PRs cada 15 minutos y avisa por webhook solo cuando hay algo accionable (CI en rojo, cambios pedidos, conflicto, listo para mergear). |
| `nightly.py` | **Revisión nocturna.** A las 03:00 ART resume los PRs mergeados y los issues nuevos de las últimas 24 h. |
| `agent/` | **Agente de issues.** Toma los issues con label `agente`, los resuelve con Aider y un LLM, y abre un PR para que lo revise una persona. |

Es **código educativo**: está pensado para mostrarse en clase de AI Engineering, así que los pasos están separados en funciones, los comentarios explican el *porqué* y el README tiene diagramas.

Para empezar, cloná el repo y copiá la plantilla de configuración:

```bash
git clone https://github.com/los-lloroncitos/guachiman9-watcher.git
cd guachiman9-watcher
cp .env.example .env   # completá los tokens y claves; .env nunca se sube a GitHub
```

Vigilante de PRs de **los-lloroncitos/guachiman9** para la Mac mini M4 (16 GB).
Reemplaza el polling manual de CI/PRs que hoy hace Roger (y gasta uso de Grok Bot):
revisa GitHub cada 15 minutos en horario activo y **solo avisa cuando hay algo accionable**.

## Cómo funciona

1. Cada `POLL_MINUTES` (15) dentro de `ACTIVE_HOURS` (09-24, hora de Buenos Aires) lee con `gh`:
   PRs abiertos + los últimos PRs mergeados.
2. Compara contra `data/state.json`. Si nada cambió, escribe **una línea** en el log y duerme.
3. Si cambió algo, arma eventos compactos:
   - `ci_red` – el CI pasó a rojo (**accionable**)
   - `changes_requested` – un revisor pidió cambios (**accionable**)
   - `conflict` – apareció un conflicto con la base (**accionable**)
   - `ready_to_merge` – aprobado + CI ok + sin conflictos + no draft (**accionable**)
   - `ci_green`, `merged`, `closed`, `pr_opened` – informativos
   - `review_comments` – comentarios nuevos (generales, de review o inline). Informativo,
     salvo que el modelo local lo clasifique como **bloqueante**.
   - `agent_pr_review` – un PR del agente (rama `agente/<n>-<slug>`) tiene código nuevo y su CI
     ya terminó, en verde o en rojo, también si es borrador (**accionable**). Es el pedido de
     revisión para Tito. Ver [PRs del agente: pedido de revisión](#prs-del-agente-pedido-de-revisión).
4. Para CI en rojo (log del run fallido, recortado; si el log venció usa pasos fallidos y anotaciones)
   y para comentarios, le pide al **modelo local** un resumen de 2-3 líneas en español y una
   clasificación `bloqueante | menor | informativo`. Se manda `"reasoning_effort": "none"`
   (y `chat_template_kwargs.enable_thinking=false`); si el servidor rechaza esos parámetros,
   reintenta sin ellos. Si el modelo no responde, usa un resumen crudo.
5. Todos los eventos se agregan a `data/events.jsonl`.
6. Solo los accionables se envían con `POST WEBHOOK_URL` con body `{"events": [...]}`
   El POST va firmado en el header `X-Watcher-Signature` con formato estilo Stripe:
   `t=<unix seconds>,v1=<hex HMAC-SHA256 de "<t>.<body crudo>">`. El secreto se lee de
   `WEBHOOK_SECRET` o, si está vacío, del archivo `WEBHOOK_SECRET_FILE` (default `/data/.webhook_secret`,
   o sea `./data/.webhook_secret` en la Mac; permisos 600).
   Si `WEBHOOK_URL` está vacío, es **dry-run**: solo registra.
7. La primera ejecución solo guarda el estado inicial (sin avisos).

El watcher **solo lee** de GitHub: no comenta, no aprueba, no mergea.

## Por qué el modelo NO va dentro de un contenedor en Mac

En macOS, Docker corre los contenedores dentro de una VM Linux. Esa VM **no tiene acceso a la GPU
Metal** del chip M4, así que un modelo dentro de un contenedor (por ejemplo Ollama en Docker)
correría solo en CPU: mucho más lento y gastando más energía. Por eso:

- **El modelo corre en la Mac**, con aceleración Metal, usando **Docker Model Runner** (recomendado,
  viene con Docker Desktop) u **Ollama nativo**.
- **El watcher corre en un contenedor** y le habla al modelo por `host.docker.internal`.

## Opción A: Docker Model Runner

1. Instalá y abrí Docker Desktop (Apple Silicon).
2. Activá Model Runner con acceso TCP desde el host:

   ```bash
   docker desktop enable model-runner --tcp 12434
   # verificar
   docker model status
   ```

   O desde la interfaz: **Settings → AI → Enable Docker Model Runner** y
   **Enable host-side TCP support** (puerto 12434).
   Desde un contenedor también se puede usar `http://model-runner.docker.internal/engines/v1`.
3. Bajá el modelo (≈6,6 GB, cuantizado 4 bits):

   ```bash
   docker model pull ai/qwen3.5:9b
   docker model ls
   ```

   ⚠️ No uses `ai/qwen3.5` sin tag ni `:latest`: ese tag apunta al 35B-A3B (~23 GB), que no entra en 16 GB.
   Alternativa más liviana: `ai/qwen3.5:4b` (~3,4 GB).
4. Probá la API:

   ```bash
   curl http://localhost:12434/engines/v1/models
   ```

En `.env`:

```
LLM_BASE_URL=http://host.docker.internal:12434/engines/v1
LLM_MODEL=ai/qwen3.5:9b
```

## Opción B: Ollama nativo (alternativa)

```bash
brew install ollama
brew services start ollama
ollama pull qwen3.5:9b
```

En `.env`:

```
LLM_BASE_URL=http://host.docker.internal:11434/v1
LLM_MODEL=qwen3.5:9b
```

Si Ollama solo escucha en 127.0.0.1 y el contenedor no llega, configuralo para escuchar en todas
las interfaces (`OLLAMA_HOST=0.0.0.0`) pero **sin abrir el puerto al router**.

## Puesta en marcha

```bash
cd ~/guachiman9-watcher
cp .env.example .env
mkdir -p data
```

1. Creá un token de GitHub (idealmente *fine-grained*, solo para `los-lloroncitos/guachiman9`) con
   permisos de **lectura**: Contents, Pull requests, Checks, Actions, Metadata.
   Pegalo en `.env` como `GH_TOKEN=...`.
2. Dejá `WEBHOOK_URL=` vacío para probar en dry-run. Más adelante se completa con el endpoint
   que despierte a Roger/Grok Bot.
3. Construí la imagen:

   ```bash
   docker compose build
   ```

## Probar una vez

```bash
docker compose run --rm watcher --once
```

- Primera vez: `primera ejecucion: estado inicial guardado (...)`.
- Siguientes sin cambios: `sin cambios (N PRs abiertos)`.
- `--once` ignora `ACTIVE_HOURS`. `--dry-run` nunca envía webhook. `--reset-state` borra el estado.

Ver eventos registrados:

```bash
cat data/events.jsonl
```

## Correr en segundo plano

```bash
docker compose up -d
docker compose logs -f watcher
```

Para parar: `docker compose down`. El estado queda en `./data`.

## Variables

| Variable | Default | Qué hace |
|---|---|---|
| `GH_TOKEN` | – | Token de GitHub (solo lectura) |
| `REPO` | `los-lloroncitos/guachiman9` | Repo a vigilar |
| `WEBHOOK_URL` | vacío (dry-run) | Destino de los eventos accionables |
| `WEBHOOK_SECRET` | vacío | Secreto para firmar el webhook (opcional si existe el archivo) |
| `WEBHOOK_SECRET_FILE` | `/data/.webhook_secret` | Archivo con el secreto de firma |
| `LLM_BASE_URL` | `http://host.docker.internal:12434/engines/v1` | API OpenAI-compatible del modelo local |
| `LLM_MODEL` | `ai/qwen3.5:9b` | Nombre del modelo |
| `LLM_ENABLED` | `true` | `false` = siempre resumen crudo |
| `POLL_MINUTES` | `15` | Intervalo entre revisiones |
| `ACTIVE_HOURS` | `09-24` | Horario en que revisa (hora local) |
| `TZ_NAME` | `America/Argentina/Buenos_Aires` | Zona horaria |
| `MERGED_LIMIT` | `20` | PRs mergeados recientes que revisa |
| `CI_LOG_CHARS` | `4000` | Recorte del log de CI para el modelo |

## Pruebas

```bash
python3 -m unittest -v test_watcher   # datos simulados, sin red
```

## Formato de evento (events.jsonl / webhook)

```json
{"ts": "2026-12-14T23:50:00+00:00", "repo": "los-lloroncitos/guachiman9", "pr": 240,
 "title": "...", "url": "https://github.com/los-lloroncitos/guachiman9/pull/240",
 "type": "ci_red", "detail": "CI paso a rojo: build-test",
 "summary": "TestFoo falla: esperaba 3 y obtuvo 4...", "classification": "bloqueante",
 "llm": true, "actionable": true}
```

Todos los eventos llevan además `head_ref`, la rama del PR (por ejemplo `agente/195-feature-flags-para-la-musica`).

### PRs del agente: pedido de revisión

El agente de issues abre PRs desde ramas `agente/<n>-<slug>`, a veces en borrador con una sección
«⚠️ Trabajo incompleto». Para que Tito los revise sin que nadie se lo pida a mano, el watcher manda
**un** `agent_pr_review` por cada commit (`head SHA`) de esos PRs, recién cuando **todos** los checks
de ese commit terminaron (verde o rojo). Si el CI sigue corriendo, o GitHub todavía no creó checks
para el commit, espera a la próxima vuelta.

```mermaid
flowchart LR
    A["PR con rama agente/..."] --> B{"¿SHA ya avisado?"}
    B -->|sí| Z["nada"]
    B -->|no| C{"¿CI terminado?"}
    C -->|no| W["esperar la próxima vuelta"]
    C -->|sí| D["agent_pr_review<br/>(reemplaza ci_red, ci_green<br/>y ready_to_merge)"]
    D --> E["guardar el SHA en state.json<br/>(agent_review_notified)"]
```

- En los PRs del agente **no** se mandan `ci_red`, `ci_green` ni `ready_to_merge`: los reemplaza
  `agent_pr_review`, porque es el revisor quien decide. `changes_requested`, `conflict`,
  `review_comments` y `merged` siguen igual.
- Los SHA ya avisados se guardan en `data/state.json` bajo `agent_review_notified`, así un reinicio
  no reenvía avisos. Un push nuevo (otro SHA) genera otro aviso.
- **Primera vuelta después de actualizar:** el `state.json` viejo no tiene esa clave. El watcher marca
  como vistos los SHA actuales de los PRs del agente, salvo los abiertos tocados en las últimas 2 horas,
  que reciben su aviso (cuando termine su CI). Así no llega una tanda de avisos viejos.
- Una instalación nueva (sin `state.json`) marca como vistos todos los PRs del agente existentes.

```json
{"events": [{
  "pr": 287, "title": "enhancement(audio): feature flags para la música (#195)",
  "url": "https://github.com/los-lloroncitos/guachiman9/pull/287",
  "head_ref": "agente/195-feature-flags-para-la-musica",
  "type": "agent_pr_review",
  "detail": "PR del agente con codigo nuevo (a6970d0) y CI terminado en verde: pedir revision",
  "head_sha": "a6970d0", "is_draft": false, "ci": "verde", "issue": 195,
  "motivos_incompletos": [], "files_changed": 5,
  "summary": "PR del agente con codigo nuevo (a6970d0) y CI terminado en verde: pedir revision",
  "classification": "menor", "llm": false,
  "ts": "2026-12-26T22:00:00+00:00", "repo": "los-lloroncitos/guachiman9", "actionable": true
}]}
```

| Campo | Qué trae |
|---|---|
| `head_sha` | Commit del PR, abreviado a 7 caracteres |
| `is_draft` | `true` si el PR está en borrador |
| `ci` | `"verde"`, o `"rojo: <checks fallidos>"` |
| `issue` | Número del issue: de `Closes #n` (o `Fixes`/`Resolves`) del cuerpo; si no está, de la rama `agente/<n>-...` |
| `motivos_incompletos` | Viñetas bajo «Trabajo incompleto» del cuerpo (hasta 10, cada una recortada a 200 caracteres); `[]` si no hay |
| `files_changed` | Cantidad de archivos cambiados |
| `head_ref` | Rama del PR |


## Webhook

Probar el envío una vez (manda `{"events":[],"test":true}`, firmado):

```bash
docker compose run --rm watcher --test-webhook
```

## Servicio

```bash
docker compose up -d          # arranca en segundo plano (restart: unless-stopped)
docker compose logs -f watcher
docker compose ps
docker compose down           # detener
```
---

## Revisión nocturna (`nightly`)

Un segundo servicio, con la misma imagen y el mismo volumen `./data` que el watcher, que corre **una vez por noche a las 03:00 ART**. Lee los PRs mergeados y los issues abiertos en las últimas 24 h de `los-lloroncitos/guachiman9` y deja un resumen en Markdown en `data/nightly/AAAA-MM-DD.md`: posibles bugs o riesgos de cada PR, labels sugeridos para cada issue nuevo (solo de los que ya existen en el repo) y posibles duplicados. Si hubo novedades, manda el resumen por el mismo webhook firmado que el watcher.

### Cómo funciona

```mermaid
flowchart TD
    A["Planificador: cada 30 s<br/>¿pasaron las 03:00 y falta la corrida de hoy?"] -->|sí| B["1. Recolectar con gh"]
    A -->|no| A
    B --> B1["PRs mergeados en 24 h<br/>título, descripción, archivos,<br/>+/- líneas, diff recortado a ~6000"]
    B --> B2["Issues creados en 24 h"]
    B --> B3["Issues abiertos + labels del repo"]
    B1 --> C["2. Modelo local qwen3.5:9b<br/>una llamada por ítem"]
    B2 --> D["Pre-filtro léxico<br/>Jaccard de palabras + difflib<br/>→ hasta 5 candidatos"]
    B3 --> D
    D --> C
    C --> C1["Por PR: riesgos<br/>o «nada raro»"]
    C --> C2["Por issue: labels sugeridos<br/>+ duplicados confirmados"]
    C1 --> E["3. Resumen Markdown<br/>data/nightly/AAAA-MM-DD.md"]
    C2 --> E
    C -. "LLM caído" .-> E2["Lista cruda<br/>sin análisis"]
    E2 --> E
    E --> F{"¿Hubo PRs mergeados<br/>o issues nuevos?"}
    F -->|sí| G["POST firmado al webhook<br/>nightly_summary"]
    F -->|no| H["Solo el archivo"]
```

Algunas decisiones de diseño, útiles para entender el código (`nightly.py`):

- **Una llamada al modelo por ítem.** Un modelo de 9B pierde calidad y mezcla hallazgos cuando el contexto es largo. Separado, cada respuesta es corta y se puede validar.
- **Pre-filtro léxico antes del modelo.** Comparar un issue nuevo contra los ~30 abiertos en un solo prompt es mucho contexto para un modelo chico. Primero se mide el parecido de palabras (Jaccard) y de títulos (`difflib`), sin gastar inferencia, y al modelo solo se le pasan hasta 5 candidatos para que confirme.
- **Validar lo que devuelve el modelo.** Solo se aceptan labels que existen en el repo y duplicados que estaban entre los candidatos: así un modelo chico no puede inventar labels ni números.
- **Diff recortado por archivo.** Si el diff pasa de ~6000 caracteres, se omiten archivos enteros y se dice cuáles, en vez de cortar a mitad de un archivo.
- **Planificador que se recupera.** En vez de dormir hasta las 03:00, cada 30 s mira si ya pasó la hora y falta la corrida de hoy. Si la Mac se durmió o el contenedor se reinició, corre apenas vuelve, y guarda la fecha en `data/nightly/.last_run` para no repetir. Si GitHub falla, reintenta a los 15 min.
- **Degradación elegante.** Si el modelo no responde, el resumen sale igual como lista cruda.

### Desplegar en la Mac mini

Copiá `nightly.py`, `docker-compose.yml` y este README a `~/guachiman9-watcher` (sin pisar `.env` ni `data/`), y después:

```bash
cd ~/guachiman9-watcher && docker compose up -d --build
docker compose run --rm nightly --once --dry-run
docker compose logs -f nightly
```

La prueba escribe `data/nightly/AAAA-MM-DD.md` y muestra el resumen, sin mandar el webhook. Para mandarlo de verdad una vez: `docker compose run --rm nightly --once`.

**La Mac no se tiene que dormir de noche**, si no la corrida de las 03:00 se atrasa hasta que despierte:

```bash
sudo pmset -a sleep 0        # nunca suspender el sistema
pmset -g | grep -E ' sleep|disablesleep'
```

Si preferís no tocar `disablesleep`, alcanza con `sudo pmset -c sleep 0` (no dormir mientras está enchufada).

### Opciones y variables

| Opción / variable | Default | Qué hace |
|---|---|---|
| `--once` | – | Corre ahora, sin esperar el horario |
| `--dry-run` | – | No envía el webhook |
| `--since-hours N` | `24` | Ventana hacia atrás, en horas |
| `--print` | – | Imprime el resumen al terminar |
| `NIGHTLY_AT` | `03:00` | Hora local de la corrida |
| `NIGHTLY_DIFF_CHARS` | `6000` | Recorte del diff por PR |
| `NIGHTLY_LLM_TIMEOUT` | `300` | Segundos de espera por llamada al modelo |

### Formato del webhook

```json
{"events": [{
  "type": "nightly_summary",
  "repo": "los-lloroncitos/guachiman9",
  "date": "2026-12-15",
  "summary_markdown": "# Revisión nocturna ...",
  "counts": {"merged_prs": 3, "new_issues": 5, "open_issues": 30,
             "possible_duplicates": 1, "prs_with_risks": 2, "llm_calls": 8},
  "llm_used": true
}]}
```

Misma firma que el watcher (`X-Watcher-Signature`, secreto en `data/.webhook_secret`). Si no hubo PRs mergeados ni issues nuevos, se escribe el archivo pero no se envía nada.

### Pruebas

```bash
python3 -m unittest -v test_nightly   # datos simulados, sin red
python3 -m unittest -v test_watcher
```

## Agente de issues (`agent`)

Un agente de código que corre en Docker en la Mac mini. Toma issues de
`los-lloroncitos/guachiman9` marcados con el label `agente`, los resuelve con
**Aider** usando un modelo del **proxy de 4Geeks** (`llm.4geeks.ai`) y abre un PR
en una rama `agente/<n>-<slug>`. Después vigila el CI de ese PR. La revisión
humana la hace Tito.

El código está en `agent/agent.py` y está pensado para leerse siguiendo el flujo:
cada paso del ciclo es una función con el mismo nombre
(`buscar_issue`, `preparar_rama`, `implementar`, `verificar`, `abrir_pr`, `vigilar_ci`).

### Cómo funciona

Cada issue avanza por **etapas**, y después de cada etapa se guarda un **checkpoint**
en `data/agent/state/issue-<n>.json` (escritura atómica: primero un temporal, después se renombra).
Si el contenedor se corta, la próxima corrida lee el checkpoint y **sigue desde la última etapa guardada**,
reusando la rama `agente/<n>-<slug>` (local o la de GitHub) en vez de empezar de cero.

```mermaid
flowchart TD
    A["buscar_issue: primero retomables,<br/>después nuevos con label agente<br/>(si hay < MAX_OPEN_PRS abiertos)"] --> B{"¿hay checkpoint<br/>retomable?"}
    B -->|sí| R["retomar: checkout de la rama existente<br/>conserva cambios; si está limpia, actualiza con origin/main"]
    B -->|no| C["claimed: label agente:en-curso"]
    C --> D["cloned + branch_ready:<br/>rama agente/n-slug desde main"]
    R --> E
    D --> E{"¿aider_done?"}
    E -->|no| F["implementar: Aider (--edit-format diff)<br/>+ saneamiento (rutas, espacios, CRLF/LF, diff -w)"]
    E -->|sí| G
    F -->|sin cambios| X["sin PR: label agente:fallo<br/>(sin comentarios si AGENT_COMMENTS=false)"]
    F -->|hay cambios| G["committed: postprocesar + commit WIP (--no-verify)<br/>+ pushed: push inmediato del WIP"]
    G --> H{"tests_run: go vet, go test<br/>(1 reintento si es flaky), go build y smoke"}
    H -->|falla, hasta 2 arreglos| I["Aider corrige con --file<br/>y bloques --- FAIL: TestX concretos"]
    I -->|0 cambios| K
    I -->|hay cambios| H
    H -->|pasa| P{"chequeo previo a publicar:<br/>alcance Go, formato, capturas,<br/>decisiones de Samuel"}
    P -->|todo OK| J["pr_opened: PR con plantilla del equipo<br/>listo para revisión + label agente:pr-abierto"]
    P -->|alguna alerta| K
    H -->|sigue fallando| K["pr_opened: PR en BORRADOR (plantilla del equipo)<br/>con motivos, log y logs de la Mac<br/>labels agente:pr-abierto (+ agente:fallo si hubo fallo técnico)"]
    T["corte: SIGTERM, timeout<br/>o error inesperado"] -.-> S["guardar checkpoint, commit y push del WIP,<br/>PR borrador si hay cambios"]
    S --> K
    J --> L{"ci_checked: vigilar_ci"}
    K --> M["una persona revisa el PR borrador"]
    L -->|verde| N["Tito revisa y Samuel mergea"]
    L -->|rojo tras 2 intentos| K
    L -->|rojo, hasta 2 intentos| O["Aider arregla el CI con --file y push"]
    O --> L
```

Etapas del checkpoint, en orden: `claimed`, `cloned`, `branch_ready`, `aider_done`, `committed`,
`tests_run` (con el resultado), `pushed`, `pr_opened` (con número y URL), `ci_checked`, `done`.
El archivo guarda además la rama, la cantidad de intentos y el estado (`in_progress`, `done`, `failed`, `sin_cambios`).

1. Cada `POLL_MINUTES` (15) dentro de `ACTIVE_HOURS` (hora de Buenos Aires), primero
   revisa el CI de los PRs que ya abrió y después busca un issue.
2. **Primero lo que quedó a medias.** Un issue con `agente:en-curso` y checkpoint sin terminar
   es retomable, no está trabado. Retomar no cuenta para el límite diario.
   Un issue `agente:en-curso` **sin** checkpoint se saltea (no sabemos desde dónde seguir).
3. Toma **un solo issue por vez** y lo marca `agente:en-curso`.
4. Clona o actualiza el repo en la carpeta propia del issue, `data/agent/work/issue-<n>`, crea `agente/<n>-<slug>` desde el último `main`
   y le pasa a Aider el título, la descripción y los comentarios del issue, más las convenciones.
5. Antes de **cada** commit (WIP, arreglos, rescates y publicación) sanea tanto lo pendiente como lo ya
   commiteado en la rama (`origin/main...HEAD`): elimina o reubica rutas sospechosas, aplica `gofmt -w` a
   los `.go` tocados, limpia espacios finales, restaura el fin de línea original (CRLF o LF) contra `origin/main` y revisa `git diff -w`
   contra el diff normal para revertir archivos con puro ruido de espacios o avisar si hubo reformateo excesivo.
   Apenas hay cambios, hace un commit WIP (`--no-verify`, excluyendo `.aider*` vía `.git/info/exclude`)
   y lo **pushea**. Así, aunque se corte después, el trabajo ya está en GitHub.
6. Verifica dentro del contenedor lo mismo que el CI: `gofmt -l` sobre los `.go` tocados, `go vet ./...`, `go test ./...` (con `LIBGL_ALWAYS_SOFTWARE=1`),
   `go build ./cmd/client` y, si hay xvfb, el smoke test (`scripts/ci-smoke.sh`).
   Si `go test ./...` falla, lo reintenta una vez para descartar tests inestables (*flaky*): si pasa en
   el reintento, sigue adelante y lo anota en el cuerpo del PR. Si los únicos tests que fallan están en `AGENT_KNOWN_ENV_FAILURES` (por defecto `TestHeadlessDemoFinishes`), tampoco manda a borrador y deja nota para que decida el CI. Si confirma fallo, le pasa a Aider los
   bloques `--- FAIL: TestX` concretos, los paquetes fallidos, el resumen del issue y `--file` con los
   archivos del error y de la rama (hasta 2 veces; si un intento no cambia nada, corta y pasa a PR borrador).
7. **Chequeos de calidad y reglas del equipo antes de publicar (plantilla oficial del repo):**
   - **Alcance Go:** antes de publicar, el agente busca símbolos Go exportados nuevos (funciones, métodos,
     tipos, variables y constantes) que el juego no usa de verdad fuera de `*_test.go`. Un uso desde otro
     símbolo nuevo que tampoco se usa **no** cuenta como cableado (así se escapó `MusicEnabled` en el PR #287:
     solo lo llamaba `TracksForScene`, que tampoco se usaba), y tampoco cuentan los tests ni los comentarios.
     Si encuentra alguno, **por defecto lo borra** (`limpieza.py`), junto con los helpers, campos y tests
     nuevos que solo existían para él, y saca los imports que quedan sin uso. Antes, el agente le pedía a
     Aider "cablearlo": en el PR #287 eso hizo que `initMusic` filtrara con `TracksForScene`, una función
     muerta, y la radio quedó muda con `audio.music=true` (commit `450226b`). Solo pide **cablear** un
     símbolo si el issue o una `--decision` lo nombra y pide usarlo (por ejemplo "cablear X en initMusic");
     nombrarlo para borrarlo no cuenta. El borrado es determinístico (sin LLM); si no alcanza o rompe algo,
     se deshace y se le pide a Aider con un prompt estricto de borrado. Después de cada paso se vuelve a
     verificar (vet, test, build) y se controla que no se haya borrado código de la base ni perdido llamadas
     que ya hacía una función existente; si algo falla, se deshace el paso con un commit nuevo (sin reescribir
     historia). El commit de este paso es `refactor: eliminar simbolos sin uso`. Si al final siguen quedando
     símbolos sin uso, el PR queda en borrador listándolos.

     ```mermaid
     flowchart TD
         A["símbolos Go exportados nuevos<br/>sin uso fuera de tests"] --> B{"¿el issue o una decision<br/>pide usar ese simbolo?"}
         B -->|no, por defecto| C["borrar automaticamente:<br/>simbolo + helpers, campos,<br/>tests nuevos e imports sin uso"]
         C --> D{"verificacion OK, sin codigo<br/>de la base borrado y sin<br/>llamadas previas perdidas?"}
         D -->|si| E["commit refactor: eliminar<br/>simbolos sin uso"]
         D -->|no| F["deshacer y pedir a Aider<br/>BORRAR (prompt estricto)"]
         F --> G{"mismos controles y<br/>el simbolo ya no existe?"}
         G -->|si| E
         G -->|no| H["deshacer: queda como estaba"]
         B -->|si| I["pedir a Aider cablear<br/>SIN reemplazar caminos existentes"]
         I --> J{"mismos controles?"}
         J -->|si| K["commit refactor: cablear<br/>simbolos pedidos"]
         J -->|no| H
         E --> L["chequeo de publicacion"]
         K --> L
         H --> L
     ```
   - **gofmt final:** justo antes del commit final y del PR corre `gofmt -w` sobre los `.go` tocados y
     comprueba que `gofmt -l` quede limpio; si no, el PR queda en borrador con el motivo.
   - **Markdown sin reformateos:** en los `.md` tocados, las líneas que solo cambiaron de formato (fin de
     línea CRLF/LF, espacios, relleno de tablas, viñetas o cortes de línea) se restauran desde `main`, así el
     diff muestra solo cambios reales de contenido. Si queda algún reformateo que no se pudo restaurar, el PR
     queda en borrador con el motivo.
   - **PRs reemplazados:** si el agente abre un PR para un issue que ya tiene otro PR abierto suyo desde otra
     rama `agente/<n>-*` (como #284, reemplazado por #287 en el issue #195), cierra el anterior **sin
     comentarios** para que no cuente en el tope de 5 PRs, y escribe «Reemplaza a #284» en el cuerpo del PR
     nuevo y en el reporte de la corrida. En `--dry-run` solo lo informa.
   - **Cambios visuales:** si toca `cmd/client/screens/`, shaders, render o assets visuales, queda en borrador
     con la instrucción para subir capturas vía `scripts/pr-shots.sh`.
   - **Decisiones reservadas a Samuel:** si el issue dice «lo decide Samuel» / «a definir», se le pide a Aider
     dejar `// TODO(Samuel)` y el PR queda en borrador listando esas decisiones.
   - **Plantilla y título:** el cuerpo usa las secciones de `.github/pull_request_template.md` y el título
     no duplica prefijos convencionales (`feat(ui):`, `enhancement(audio):`, etc.).
   - **Sin comentarios en GitHub por defecto (`AGENT_COMMENTS=false`):** el estado se refleja solo en labels
     y en el cuerpo del PR.
   - **Tope de PRs abiertos (`MAX_OPEN_PRS=5`):** antes de tomar un issue nuevo, si ya hay 5 o más PRs abiertos
     en el repo, saltea el ciclo.
   - **Toda corrida real con cambios termina en un PR** (listo si todo pasó, borrador si hubo fallo o alertas).
     Si ya hay un PR abierto para la rama, lo actualiza sin duplicar. Solo si Aider no cambió ningún archivo
     queda sin PR y pone `agente:fallo`.
8. Si llega SIGTERM (`docker stop`, `docker compose stop`) o Ctrl+C, guarda el checkpoint e intenta
   subir el WIP y abrir el PR borrador antes de salir.
9. Vigila el CI del PR con la API de Actions. Si queda en rojo, Aider intenta arreglarlo hasta 2 veces.
   Si sigue en rojo, pasa el PR a borrador y pone `agente:fallo`.
10. Al final de cada issue imprime un **resumen** (en pantalla y en el log principal): issue, etapas
    completadas, URL del PR o motivo si no hay, y dónde están los logs.

Los prompts y las respuestas de Aider quedan en `data/agent/logs/`, el estado general
(issues del día, PRs vigilados) en `data/agent/state.json` y los checkpoints en `data/agent/state/`.
El dry-run usa su propio checkpoint (`issue-<n>.dry.json`) para no confundir a una corrida real.

### Cómo está organizado el código

El agente ya no vive en un solo archivo gigante: `agent/agent.py` es solo el CLI fino (`argparse` + loop) y toda la lógica está separada por responsabilidad en `agent/guachiman_agent/`. Para entender el flujo completo en 2 minutos, empezá leyendo `agent/guachiman_agent/pipeline.py` (~130 líneas).

```mermaid
flowchart LR
    CLI["agent.py<br/>CLI (argparse + loop)"] --> PIPE["pipeline.py<br/>receta: procesar_issue y run_cycle"]
    PIPE --> ETAPAS["etapas.py<br/>una función por etapa + rescate"]
    PIPE --> CP["checkpoints.py<br/>state.json, señales, checkpoints"]
    PIPE --> GH["github.py<br/>gh, labels, PRs, vigilar_ci"]
    ETAPAS --> GIT["git_ops.py<br/>ramas agente/, commit, push"]
    ETAPAS --> PRM["prompts.py<br/>prompts, cableado, decisiones"]
    ETAPAS --> AID["aider.py<br/>Aider, tokens, validación resumen"]
    ETAPAS --> POST["postproceso.py<br/>rutas, gofmt, CRLF, diff -w"]
    ETAPAS --> VER["verificacion.py<br/>gofmt -l, vet, test, build, alcance"]
    ETAPAS --> LIMP["limpieza.py<br/>borrar simbolos nuevos sin uso"]
    ETAPAS --> REP["reporte.py<br/>Markdown en data/agent/runs/"]
    ETAPAS --> GH
    CFG["config.py<br/>env, Config, redact, log, run"] -.-> PIPE
    CFG -.-> ETAPAS
```

| Archivo | Responsabilidad |
|---|---|
| `agent/agent.py` | CLI fino (`--once`, `--dry-run`, `--issue`, `--restart`, `--decision`, `--list-models`) y loop. |
| `agent/guachiman_agent/pipeline.py` | Receta corta y legible de arriba a abajo: `procesar_issue` y `run_cycle`. |
| `agent/guachiman_agent/etapas.py` | Una función por etapa (`reclamar`, `preparar_rama`, `implementar`, `aplicar_decisiones`, `verificar`, `publicar`, `rescatar`). |
| `agent/guachiman_agent/config.py` | Variables de entorno, `Config`, `redact`, `log`, `Deadline` y `run`. |
| `agent/guachiman_agent/checkpoints.py` | `state.json`, señales (`SIGTERM`/`SIGINT`) y checkpoints atómicos en `data/agent/state/`. |
| `agent/guachiman_agent/git_ops.py` | Clonado, ramas `agente/`, guardas de seguridad, `commit_cambios` y `push_rama`. |
| `agent/guachiman_agent/postproceso.py` | Saneamiento de rutas basura, `gofmt -w`, espacios finales, CRLF/LF y `git diff -w`. |
| `agent/guachiman_agent/prompts.py` | `build_prompt`, `build_fix_prompt`, `build_decision_prompt`, cableado por área y decisiones de Samuel. |
| `agent/guachiman_agent/aider.py` | Invocación de Aider, parseo de tokens/costo y validación del resumen del PR. |
| `agent/guachiman_agent/limpieza.py` | Borrado determinístico de símbolos Go nuevos sin uso, decisión borrar/cablear y controles posteriores. |
| `agent/guachiman_agent/verificacion.py` | `gofmt -l`, `go vet`, `go test` (flaky + `AGENT_KNOWN_ENV_FAILURES`), `go build`, smoke y alcance Go. |
| `agent/guachiman_agent/github.py` | Interacción con `gh`: labels, plantilla de PR, tope `MAX_OPEN_PRS` y `vigilar_ci`. |
| `agent/guachiman_agent/reporte.py` | Genera el reporte Markdown de cada corrida en `data/agent/runs/`. |
| `agent/guachiman_agent/trazas.py` | Trazas opcionales hacia Arize Phoenix: span raíz por corrida, spans por etapa y por llamada a Aider. |
| `agent/guachiman_agent/candado.py` | Candado global de corridas (`data/agent/run.lock`) y carpeta de trabajo propia por issue (`data/agent/work/issue-<n>`). |
| `agent/guachiman_agent/aider_otel.py` | Arranque de Aider con el instrumentador de litellm, para ver sus llamadas al LLM dentro de la traza. |

### Cómo leer una run

Al terminar **cada** corrida (real, `--dry-run` o interrumpida en rescate), el agente escribe un reporte en:

```
data/agent/runs/issue-<n>-<YYYYMMDD-HHMMSS>.md
```

La ruta exacta también aparece en el resumen final que imprime el contenedor. Cada reporte incluye:

- **Encabezado:** número y título del issue, modo (`real` / `dry-run`), duración total, rama, link del PR (si quedó en borrador, el motivo exacto) y estado final.
- **Línea de tiempo de etapas:** tabla con inicio, duración y resultado de cada etapa (`reclamar`, `preparar_rama`, `implementar`/`aplicar_decisiones`, `verificar`, `publicar`, `rescate`).
- **Llamadas al LLM / Aider:** etapa, modelo usado, duración y tokens/costo parseados del log de Aider (`n/d` si el proveedor no los informa).
- **Archivos tocados**, **Verificación** (cada check OK/FALLO, tests *flaky*, fallos conocidos de entorno y alcance Go), **Acciones de post-proceso** (`gofmt`, espacios finales, CRLF/LF, rutas saneadas, Markdown restaurado, limpieza de simbolos sin uso y cableado pedido), **PRs reemplazados** (si cerró PRs anteriores del mismo issue), **Decisiones de Samuel aplicadas** y **enlaces a los logs crudos** (`data/agent/logs/`).


### Ver las runs en Phoenix

[Arize Phoenix](https://github.com/Arize-ai/phoenix) es una herramienta **open source** de observabilidad
para apps con LLM. Acá corre **en tu Mac, dentro de Docker**: no usa la nube de Arize ni pide cuenta.
Muestra cada corrida del agente como una **traza**: un árbol de pasos (*spans*) con su duración,
y dentro de cada llamada a Aider, las llamadas reales al LLM con su prompt, su respuesta y sus tokens.

```mermaid
flowchart LR
    subgraph agente["contenedor agent"]
        RUN["corrida issue #N<br/>(span raíz)"] --> ET["etapa: implementar<br/>(span por etapa)"]
        ET --> AID["aider: implementacion<br/>(span por llamada a Aider)"]
        AID -. "lanza" .-> SUB["proceso Aider<br/>aider_otel + instrumentador litellm"]
    end
    SUB -- "completion (LLM)" --> PROXY["proxy 4Geeks"]
    RUN -- "OTLP HTTP<br/>phoenix:6006/v1/traces" --> PHX["contenedor phoenix<br/>(perfil phoenix)"]
    SUB -- "OTLP HTTP" --> PHX
    PHX --> UI["navegador de la Mac<br/>http://localhost:6006"]
    RUN -. "link a la traza" .-> REP["data/agent/runs/issue-N-*.md"]
```

**1. Levantar Phoenix** (solo cuando lo quieras usar; sin el perfil `phoenix` no arranca):

```bash
cd ~/guachiman9-watcher
docker compose --profile phoenix up -d phoenix
docker compose logs phoenix | tail -n 5     # tiene que decir "Phoenix is up and running"
```

**2. Prender las trazas del agente**: en `.env`, poné

```bash
AGENT_TRACING=true
```

y reconstruí la imagen del agente una vez (trae las librerías de trazas): `docker compose build agent`.
Después corré el agente como siempre, por ejemplo `docker compose run --rm agent --issue N --dry-run`.
Si Phoenix está apagado o no responde, el agente lo avisa en el log (`trazas: Phoenix no responde...`) y sigue igual, sin trazas.

**3. Abrir la UI**: [http://localhost:6006](http://localhost:6006). Entrá al proyecto **guachiman9-agente**
y a la pestaña **Traces**. Cada fila es una corrida (`corrida issue #N`). El reporte Markdown de la corrida
(`data/agent/runs/`) trae el link directo en **Traza en Phoenix**.

**4. Leer una traza**: hacé clic en una corrida y se abre el árbol:

| Span | Qué muestra |
|---|---|
| `corrida issue #N` | La corrida entera: issue, modelo, modo (real / dry-run), resultado, rama y PR. |
| `etapa: reclamar`, `etapa: implementar`, `etapa: verificar`... | Las mismas etapas y resultados de la línea de tiempo del reporte Markdown. En rojo si terminaron en FALLO o ERROR. |
| `aider: implementacion`, `aider: fix-1`, `aider: decisiones` | Una ejecución de Aider: código de salida, archivos modificados y los tokens/costo que imprime Aider. |
| `completion` | Cada llamada real al LLM dentro de Aider: modelo, mensajes de entrada, respuesta, tokens y costo (si el proveedor lo informa). |

Para clase, lo interesante es abrir un `completion` y ver exactamente qué prompt recibió el modelo
(incluye el mapa del repo y los archivos en contexto) y qué diff devolvió.

**Cómo llegan las llamadas de Aider**: Aider corre como subproceso, así que el agente no puede
instrumentarlo desde afuera. Con las trazas prendidas, el agente lanza `python -m guachiman_agent.aider_otel`
en vez de `aider`. Ese módulo activa el instrumentador de litellm dentro del proceso de Aider y le pasa,
por variable de entorno (`traceparent`), el span padre. Con las trazas apagadas se llama a `aider` como siempre.

**Privacidad**: las trazas guardan prompts y respuestas del LLM en `data/phoenix/` (queda en tu Mac y no se sube a GitHub).
La UI solo escucha en `127.0.0.1`.

**Apagar Phoenix** (las trazas quedan guardadas en `data/phoenix/`):

```bash
docker compose --profile phoenix stop phoenix
```

Variables: `AGENT_TRACING` (`false` por defecto), `PHOENIX_COLLECTOR_ENDPOINT` (vacío = `http://phoenix:6006/v1/traces`;
si la definís sin definir `AGENT_TRACING`, también prende las trazas), `PHOENIX_PROJECT_NAME` (`guachiman9-agente`)
y `PHOENIX_UI_URL` (`http://localhost:6006`, solo para el link del reporte).

### Una corrida a la vez: candado y carpeta por issue

El servicio `agent` (polling) y una corrida manual `docker compose run --rm agent --issue N`
comparten el volumen `./data`. El 26/12/2026 una corrida manual de #195 entró mientras el
polling trabajaba #176, y archivos de #176 terminaron en el PR de #195. Para que no vuelva a pasar
hay dos defensas, en `agent/guachiman_agent/candado.py`:

1. **Candado global** en `data/agent/run.lock`, con `flock` del sistema operativo. Se toma al
   empezar cada ciclo, antes de recuperar cortes o vigilar el CI, y se suelta al terminar.
   - Una corrida manual (`--issue N`) **espera** y lo cuenta en el log:
     `candado: hay otra corrida del agente en curso (PID ..., issue #176 ...); espero a que termine`.
   - El polling (el loop o `--once` sin `--issue`) **saltea el ciclo** y prueba en la próxima vuelta.
   - Si el proceso que tenía el candado muere, el sistema lo suelta solo. Si el archivo quedó con
     datos de un dueño viejo (PID muerto o más de `ISSUE_TIMEOUT_MINUTES` + 30 min), se toma igual y
     se avisa. Si el candado parece viejo pero sigue tomado, se avisa y **no** se lo saca a la fuerza.
   - En el archivo queda quién lo tiene (PID, contenedor, hora, issue), solo para los logs.
2. **Una carpeta por issue**: `data/agent/work/issue-<n>` es un clon propio. Aunque alguien se
   saltee el candado, dos issues no comparten archivos ni índice de git. Elegimos clones separados
   y no `git worktree` porque el worktree comparte el `.git` del clon principal y lo deja como
   archivo, lo que obligaría a cambiar varias partes del agente. La primera vez, el clon del issue
   se copia del clon viejo compartido `data/agent/repo` si existe (rápido, sin bajar de GitHub) y
   después se actualiza con `git fetch`. El clon viejo ya no se usa para trabajar; se puede borrar
   cuando no haga falta.

```mermaid
flowchart TD
    M["corrida manual<br/>--issue N"] --> L{"¿candado<br/>run.lock libre?"}
    P["polling<br/>cada 15 min"] --> L
    L -->|sí| W["carpeta propia<br/>data/agent/work/issue-N"]
    L -->|"no, manual"| E["espera y avisa en el log"] --> L
    L -->|"no, polling"| S["saltea el ciclo"]
    W --> I["procesar el issue"]
```

### Decisiones de diseño y límites

- **Un issue a la vez, garantizado por un candado.** Es más fácil de seguir (para aprender y para depurar), no compite
  por CPU/RAM con el watcher y el nightly en una Mac de 16 GB, y evita que dos ramas del
  agente choquen entre sí.
- **Topes de costo.** `MAX_ISSUES_PER_DAY` (3) limita cuántos issues arranca por día.
  `ISSUE_TIMEOUT_MINUTES` (45) corta un issue que se cuelga; cada llamada a Aider tiene
  además `AIDER_TIMEOUT_MINUTES` (15). Los reintentos están acotados: 2 arreglos locales
  y 2 arreglos de CI.
- **No reintenta solo lo que falló.** Un issue con `agente:fallo` se saltea hasta que alguien
  saque ese label. Así un issue difícil no gasta tokens una y otra vez. Si el contenedor se
  corta a mitad de un issue, al volver lo **retoma desde el checkpoint**; solo si no hay
  checkpoint lo marca como fallido.
- **Siempre algo para revisar.** El agente sube el trabajo apenas existe y, si la verificación
  falla, igual abre el PR pero **en borrador**, explicando qué falló. Así nada queda solo en la Mac.
- **Aider no commitea solo** (`--no-auto-commits`): el agente decide cuándo commitear. Hace commits
  WIP apenas hay cambios y deja afuera los archivos que Aider crea (`.aider*`).
- **Reglas de seguridad.** Nunca pushea a `main`, nunca hace force-push, solo trabaja y
  pushea ramas con prefijo `agente/`, y nunca escribe secretos en logs ni comentarios
  (los tapa antes). La clave del proxy se le pasa a Aider por variable de entorno, no como
  argumento.
- **El PR no se mergea solo.** Siempre lo revisa una persona.

### Configuración (`.env`)

```
# Clave del proxy de 4Geeks
OPENAI_API_KEY=
# Modelo, con prefijo openai/ (ver --list-models)
AGENT_MODEL=openai/<modelo>
# Opcional: por defecto https://llm.4geeks.ai (se le agrega /v1 si falta)
# OPENAI_API_BASE=https://llm.4geeks.ai
```

Opcionales: `MAX_ISSUES_PER_DAY` (3), `MAX_OPEN_PRS` (5: tope de PRs abiertos en el repo antes de tomar un issue nuevo),
`AGENT_COMMENTS` (`false` por defecto: respeta la regla de no comentar en GitHub; poner `true` si se quieren comentarios),
`AGENT_KNOWN_ENV_FAILURES` (`TestHeadlessDemoFinishes` por defecto: tests conocidos que fallan solo en el contenedor; el CI decide),
`ISSUE_TIMEOUT_MINUTES` (45), `AIDER_TIMEOUT_MINUTES` (15), `MAX_FIX_ITERATIONS` (2), `MAX_CI_ATTEMPTS` (2),
`AGENT_SMOKE` (true: corre el smoke test local), `AGENT_EDIT_FORMAT` (`diff` por defecto: usa bloques SEARCH/REPLACE en vez de `whole`).
`POLL_MINUTES`, `ACTIVE_HOURS`, `TZ_NAME` y `REPO` se comparten con el watcher.

**Token (`GH_TOKEN`)** fine-grained, solo para `los-lloroncitos/guachiman9`, con:
Contents **Read and write**, Pull requests **Read and write**, Issues **Read and write**,
Actions **Read** (y Metadata Read). El token actual del watcher es de solo lectura:
hay que ampliarlo o usar uno nuevo. El push usa `gh` como credential helper de git.

⚠️ Los tokens de 4Geeks son para mentoría: confirmá que se pueden usar para esto.

### Desplegar en la Mac mini

```bash
cd ~/guachiman9-watcher
docker compose up -d --build agent
docker compose logs -f agent
```

Probar antes de dejarlo en loop:

```bash
cd ~/guachiman9-watcher
# ver qué modelos ofrece el proxy y elegir AGENT_MODEL
docker compose run --rm agent --list-models
# trabajar un issue solo en local: sin push, sin PR, sin labels ni comentarios
docker compose run --rm agent --issue N --dry-run
# un ciclo real y salir
docker compose run --rm agent --once
# un issue real: retoma desde el checkpoint si quedó a medias
docker compose run --rm agent --issue N
# descartar el checkpoint y empezar ese issue de cero
docker compose run --rm agent --issue N --restart
# pasar decisiones vinculantes de Samuel (también lee data/agent/decisiones/issue-<N>.md).
# Si ya hay un PR abierto para ese issue (ej. #287 para #195), continúa sobre la misma rama y lo actualiza:
docker compose run --rm agent --issue 195 \
  --decision "audio.music apagada por defecto (MusicEnabled() devuelve false sin override), quitar TODO(Samuel), documentar en la tabla de flags del README y cablear en cmd/client/audio"
```

`--dry-run` deja la rama `agente/<n>-<slug>` y los commits en `data/agent/work/issue-<n>` para revisarlos,
y al final imprime `DRY RUN: no se hizo push ni PR` junto con lo que hubiera hecho.

Al terminar cualquier corrida, mirá el resumen al final de la salida o en el log:

```bash
tail -n 40 data/agent/logs/agente-$(date +%Y%m%d).log
cat data/agent/state/issue-N.json
```

### Cómo marcan issues Roger o Tito

Ponen el label **`agente`** en un issue abierto, chico y bien descripto. El agente lo toma
en la próxima vuelta (hasta 15 minutos, en horario activo). Los demás labels los maneja él:

| Label | Quién lo pone | Significa |
|---|---|---|
| `agente` | Roger o Tito | Este issue es para el agente |
| `agente:en-curso` | el agente | Lo está desarrollando. Si hay checkpoint, la próxima corrida lo retoma |
| `agente:pr-abierto` | el agente | Ya abrió un PR |
| `agente:fallo` | el agente | No quedó listo. Si hubo cambios, hay un PR borrador para revisar; si no, un comentario con el motivo. Para reintentar, sacar este label |

```bash
gh issue edit N -R los-lloroncitos/guachiman9 --add-label agente
```

### Pasos mecánicos pedidos en decisiones (sin modelo)

Aider solo edita el contenido de archivos. No puede borrar un archivo del repo, cambiar el modo
ejecutable que guarda git (100644/100755) ni reescribir el cuerpo del PR. En el PR #291 tres pedidos
de Tito quedaron sin hacer por eso. Ahora una decisión puede pedir **pasos mecánicos** que el pipeline
ejecuta él mismo (`agent/guachiman_agent/mecanicos.py`), tanto con `--decision` como desde la cola.

Formato (prefijo al principio de la decisión):

| Decisión | Qué hace el pipeline |
|---|---|
| `borrar: <ruta>` | `git rm <ruta>` |
| `ejecutable: <ruta>` | `git update-index --chmod=+x <ruta>` y comprueba que quede 100755 |
| `cuerpo-pr: <markdown>` | `gh pr edit <PR> --body-file <archivo>` con el cuerpo entero pedido (agrega `Closes #<issue>` si falta) |

También reconoce frases libres comunes y las convierte en pasos mecánicos, sin pasarlas a Aider:
`Borrar <ruta> ...` al principio de la decisión, y `chmod +x <ruta>` o `update-index --chmod=+x <ruta>`.
El resto de las decisiones sigue siendo texto libre para Aider.

```mermaid
flowchart TD
    D["decisiones (--decision o cola)"] --> C{"¿prefijo borrar:/ejecutable:/cuerpo-pr:<br/>o frase libre reconocida?"}
    C -->|no| A["Aider: texto libre"]
    C -->|sí, archivos| V{"¿ruta dentro del repo<br/>y archivo existe?"}
    V -->|sí| M1["antes de Aider: git rm /<br/>update-index --chmod=+x + commit"]
    V -->|no| F["registrar FALLO en el reporte"]
    A --> M2["después de Aider: repetir borrar/ejecutable<br/>por si el modelo lo deshizo"]
    M1 --> M2
    M2 --> P["verificar + publicar/actualizar el PR"]
    P --> B{"¿hay cuerpo-pr?"}
    B -->|sí| W["gh pr edit --body-file<br/>(el pipeline no vuelve a meter<br/>'Decisiones de Samuel aplicadas')"]
    B -->|no| Z["fin"]
    W --> Z
    F --> I["PR en borrador: trabajo incompleto<br/>+ label agente:fallo"]
```

- Las rutas se validan: relativas, dentro del repo, sin `..` ni `.git`. Para `ejecutable`, el archivo tiene que existir en la rama.
- Si un paso mecánico falla, queda como `FALLO` en el reporte de la corrida (sección «Pasos mecánicos»), el PR pasa a borrador como trabajo incompleto y el issue recibe `agente:fallo`.
- Si solo hay decisiones mecánicas sobre un PR existente, no se llama a Aider.
- Cuando hay una decisión `cuerpo-pr`, el cuerpo generado no incluye la sección «Decisiones de Samuel aplicadas», y si el PR no toca archivos `.go` tampoco pone los pasos genéricos de `go test` / `go run ./cmd/client`. Después se reemplaza por el cuerpo pedido.

### Cola de decisiones de Tito (feedback automático)

Antes, cuando Tito revisaba un PR del agente y pedía cambios, alguien tenía que copiar sus
decisiones a mano en `docker compose run --rm agent --issue N --decision "..."`. Ahora ese
feedback viaja solo por una **cola en Upstash Redis** (API REST por HTTPS, sin abrir puertos en la Mac).

```mermaid
sequenceDiagram
    participant T as Tito (revisor)
    participant N as Notis (bot)
    participant Q as Cola Upstash Redis
    participant A as Agente (Mac mini, cada 15 min)
    participant P as PR en GitHub
    participant V as Vigilante
    T->>N: revisa el PR y manda decisiones + SHA revisado
    N->>Q: tools/encolar_decisiones.py (g9:decisiones:<issue>)
    A->>Q: lee la cola antes de buscar issues nuevos
    alt head del PR distinto del SHA revisado o entrada vieja
        A->>Q: descarta y anota en g9:descartes
    else la próxima ronda supera el tope duro (6)
        A->>P: label agente:fallo en el issue, no corre
        A->>Q: descarta y anota en g9:descartes
    else supera el tope blando (3) sin progreso ni OK de Samuel
        A->>A: pausa: deja la entrada en la cola y avisa una sola vez
        A->>A: sigue con otros issues
    else entrada válida (hasta el blando, o con progreso, o con OK de Samuel)
        A->>Q: INCR g9:rondas:<pr> y anota las decisiones en g9:rondas_hist:<pr>
        A->>P: corre igual que --issue N --decision ... y pushea
        A->>Q: saca la entrada solo si la corrida terminó
        V->>N: evento agent_pr_review (SHA nuevo)
        N->>T: pide revisión
    end
```

Reglas de la cola (ver `agent/guachiman_agent/cola_decisiones.py`):

- Cada entrada es un JSON `{issue, pr, sha_revisado, decisiones[], autor, creado}` en la lista `g9:decisiones:<issue>`.
- **SHA revisado:** si el head actual del PR ya no es el commit que revisó Tito (o el PR se cerró), la entrada
  está vieja: se descarta con un log, porque Tito va a revisar el commit nuevo.
- **Tope de rondas en dos niveles (r12):** hay un tope blando (`AGENT_RONDAS_BLANDO=3`) y uno duro
  (`AGENT_RONDAS_DURO=6`). El contador `g9:rondas:<pr>` sube antes de cada ronda automática, y cada ronda anota
  cuántas decisiones tuvo en `g9:rondas_hist:<pr>`. Siendo N la ronda que le tocaría a la entrada:

  | Ronda N | Qué hace el agente |
  |---|---|
  | N ≤ 3 (blando) | Corre sola, como antes. |
  | 3 < N ≤ 6 | Corre sola **solo si hay progreso** (la entrada trae menos decisiones que la ronda anterior) **o si Samuel dio el OK** (`aprobado_samuel: true`, que se pone al encolar con `--aprobado-samuel`). |
  | 3 < N ≤ 6, sin progreso ni OK | **Pausa:** no falla ni descarta. Deja la entrada en la cola, escribe una vez `pausado: ronda N supera el tope blando sin progreso; espera OK de Samuel`, deja un reporte `pausa-cola-*.md` en `data/agent/runs/` y sigue con otros issues. |
  | N > 6 (duro) | No corre otra ronda, pone `agente:fallo` en el issue y deja la entrada en el registro de descartes (`g9:descartes` y `data/agent/cola_descartes.jsonl`). Así una persona decide cómo seguir. |

  ```mermaid
  flowchart TD
      E[Entrada de la cola] --> N{Ronda N = rondas hechas + 1}
      N -->|N mayor que 6| F[agente:fallo y descarte]
      N -->|N hasta 3| R[Corre la ronda]
      N -->|N entre 4 y 6| P{Menos decisiones que la ronda anterior o OK de Samuel?}
      P -->|sí| R
      P -->|no| S[Pausada: espera OK de Samuel y sigue con otros issues]
      S -.->|se reencola con --aprobado-samuel| R
  ```

  Compatibilidad: si solo está definida la variable vieja `AGENT_MAX_RONDAS_AUTO`, se usa como tope blando.
  Si el tope duro quedara por debajo del blando, se sube hasta igualarlo. Si no hay historial de la ronda
  anterior (rondas corridas antes de r12), no se puede afirmar que hubo progreso, así que se pausa salvo OK.
  Para destrabar una entrada pausada se vuelven a encolar las mismas decisiones con `--aprobado-samuel`:
  la entrada nueva reemplaza a la vieja.
- **Candado:** la cola se atiende dentro del ciclo de polling, que ya tiene el candado global, así que nunca
  corre a la vez que otra corrida. Las corridas manuales (`--issue`) no tocan la cola.
- **Sin credenciales:** si faltan `UPSTASH_REDIS_REST_URL` o `UPSTASH_REDIS_REST_TOKEN`, la cola queda apagada
  con un log y el ciclo sigue como siempre.
- El reporte de cada corrida (`data/agent/runs/`) dice si vino de la cola y qué ronda automática fue.

Para encolar desde el box (las credenciales viven en `secrets/upstash.env`, que nunca se sube):

```bash
python3 tools/encolar_decisiones.py --issue 185 --pr 291 --sha 179adb8 --decision "..." --decision "..."
python3 tools/encolar_decisiones.py --ver --issue 185 --pr 291 --sha 179adb8   # ver pendientes, rondas e historial
python3 tools/encolar_decisiones.py --issue 203 --pr 292 --sha 80a9fc5 --decision "..." --aprobado-samuel   # OK de Samuel
```

Al encolar, la herramienta dice qué ronda será esa entrada y si va a correr sola, a pausarse
(necesita `--aprobado-samuel`) o a chocar con el tope duro.

### Terminar el PR solo: diff mínimo, capturas y salir de borrador (r13)

Antes, si el agente detectaba un cambio visual, abría el PR en borrador con "Pendiente de capturas"
y una persona tenía que sacar las capturas con `scripts/pr-shots.sh`, limpiar cambios de espacios,
completar la plantilla y sacarlo de borrador. Pasó en el PR #292 (issue #203). Desde r13 el agente
hace esos pasos fijos al final de cada corrida que deja un PR, también después de cada ronda de la
cola de decisiones.

```mermaid
flowchart TD
    A["etapa_publicar: push y PR<br/>(borrador si hay cambio visual u otro pendiente)"] --> B["pasos mecánicos<br/>(cuerpo-pr si una decisión lo pidió)"]
    B --> C["1. Diff mínimo: en cada .go modificado,<br/>restaurar desde la base los hunks que solo<br/>cambian espacios o líneas en blanco"]
    C --> D{"¿gofmt, vet, test<br/>y build siguen OK?"}
    D -->|no| E["deshacer la limpieza"]
    D -->|sí| F["commit y push de la limpieza"]
    E --> G
    F --> G{"¿cambio visual?"}
    G -->|no| J
    G -->|sí| H["2. Elegir 1 a 3 escenarios de hudshot<br/>(los que agrega o toca el diff; si no, los más parecidos al issue)<br/>y capturarlos bajo xvfb"]
    H --> I{"3. Control: ¿la captura cambia respecto<br/>de la base? (mismo escenario, o el más<br/>parecido si es nuevo)"}
    I -->|no o falla la captura| K["queda en borrador<br/>con el motivo exacto"]
    I -->|sí| U["subir con scripts/pr-shots.sh<br/>a la rama pr-shots"]
    U --> J["4. Reescribir el cuerpo con la plantilla<br/>del PR, con las capturas incrustadas"]
    J --> L["5. Esperar el CI del head<br/>(hasta AGENT_TERMINAR_CI_MIN, 20 min)"]
    L --> M{"¿CI verde y sin pendientes?"}
    M -->|sí| N["gh pr ready: sale de borrador"]
    M -->|no| K
```

- **Diff mínimo** (`diff_minimo.py`): alinea la base y la versión actual con `difflib` y mira cada bloque
  cambiado. Si el bloque desaparece al ignorar espacios (`-w`) y líneas en blanco (`--ignore-blank-lines`),
  vuelve a como estaba en la base. Después corre gofmt y la verificación; si algo se rompe, deshace la limpieza.
  En #292 deja `gameplay.go` igual que el arreglo manual (`843aa22`).
- **Escenarios** (`capturas.py`): lee `go run ./cmd/hudshot -list`. Primero usa los escenarios cuyo
  `Name: "..."` agrega el diff, después los que el diff toca, y si no hay ninguno, los que más se parecen
  al título del issue y a los archivos tocados. Máximo 3.
- **Control de la captura**: en #292 el escenario `steer-notice` existía pero `DrawHUDShot` no dibujaba el
  aviso. El agente renderiza también los escenarios desde `origin/main` en un worktree aparte. Si el escenario
  ya existía, lo compara con el mismo escenario en la base; si es nuevo, con el escenario de la base más parecido.
  Si cambian menos de `AGENT_CAPTURA_MIN_PIXELES` (4000) píxeles, la captura no muestra el cambio: queda en
  borrador y el cuerpo explica por qué. En #292 el escenario roto daba 0 píxeles y el arreglado 6157.
- **Plantilla**: el cuerpo se reescribe con las secciones de `.github/pull_request_template.md` y las capturas
  en "Capturas / clip". Si una decisión pidió un cuerpo con `cuerpo-pr:`, se respeta ese texto y solo se
  cambian las capturas.
- **Salir de borrador**: espera el CI del head. Sale de borrador solo si está verde y no queda ningún pendiente
  (verificación en rojo, capturas fallidas o que no muestran el cambio, alcance incompleto, formato, decisiones
  abiertas o pasos mecánicos fallidos). Si el CI queda en rojo o no termina a tiempo, queda en borrador con el motivo.
  Nunca mergea y no comenta.
- Las capturas tardan unos 3 minutos por PR con cambio visual (hay que renderizar la base completa para comparar).

Variables nuevas (todas opcionales, con estos valores por defecto):

| Variable | Default | Qué hace |
|---|---|---|
| `AGENT_TERMINAR_PR` | `true` | Prende la etapa final. En `false`, el agente se comporta como r12. |
| `AGENT_DIFF_MINIMO` | `true` | Limpieza de hunks de solo espacios. |
| `AGENT_CAPTURAS` | `true` | Capturas automáticas. En `false`, un cambio visual queda en borrador por falta de capturas. |
| `AGENT_CAPTURAS_MAX` | `3` | Máximo de capturas por PR (1 a 3). |
| `AGENT_CAPTURA_MIN_PIXELES` | `4000` | Píxeles distintos mínimos contra la base para aceptar una captura. |
| `AGENT_TERMINAR_CI_MIN` | `CI_WAIT_MINUTES` (20) | Espera máxima del CI antes de decidir. |

### Rondas de decisiones sin cambios (r13.2)

En la ronda 1 del PR #295 el modelo contestó con un resumen en prosa de los cambios, sin ningún bloque
SEARCH/REPLACE. Aider no modificó nada ("Aider termino [decisiones]: 0 archivo(s) modificado(s)"), pero la
rama del PR ya tenía commits, así que el agente siguió como si hubiera trabajado: verificó, pusheó la misma
rama, terminó el PR y sacó las decisiones de la cola. Además gastó una de las rondas automáticas, y el log
decía "decisiones de Samuel" aunque el autor era Tito.

Desde r13.2:

- **Un reintento exigiendo ediciones:** si la etapa de decisiones, la implementación o un arreglo termina con
  0 archivos modificados, Aider se llama **una vez más** con el mismo prompt más una instrucción que exige
  editar los archivos con bloques SEARCH/REPLACE y no limitarse a describir los cambios.
- **Si el reintento tampoco edita nada** (etapa de decisiones): no hay push, no corre la etapa de terminar el
  PR, la ronda no cuenta (se deshace el INCR de g9:rondas:<pr> y se saca su anotación del historial) y la
  entrada **queda en la cola**. El resultado de la corrida es decisiones_sin_cambios, que no pone
  agente:fallo, y queda escrito en el log y en el reporte de la corrida.
- **Corte contra loops:** cada corrida vacía suma en g9:sincambios:<pr> (JSON con la huella de la entrada y
  la cantidad de veces). Tras 2 corridas seguidas sin cambios de la misma entrada, se pausa igual que la
  pausa del tope blando: deja un reporte pausa-cola-*-sin-cambios-*.md en data/agent/runs/, avisa una sola
  vez y sigue con otros issues. Para reintentar se vuelven a encolar las decisiones: la entrada nueva
  reemplaza a la vieja.
- **Autor real:** los logs de la ronda nombran al autor de la entrada de la cola (por ejemplo Tito), no siempre a Samuel.

### Archivos temporales del agente (r13.3)

En el PR #296, /tmp quedó de solo lectura durante el smoke test. El script no pudo borrar los cuadros
grabados y después fallaron `go vet ./...` y la finalización del PR. El agente además le pidió a Aider
que corrigiera el código del juego por ese error.

Desde r13.3, cada ciclo crea una carpeta temporal en `data/agent/tmp/`. Python, Go, Aider y los
tests la usan mediante `TMPDIR`, `TMP`, `TEMP` y `GOTMPDIR`. La verificación guarda ahí sus binarios
y las imágenes del smoke test, y ejecuta una copia adaptada de `scripts/ci-smoke.sh` sin modificar el repo.
Cada verificación borra su carpeta al terminar, y cada ciclo borra la suya incluso si ocurre un error o un corte.
Si el proceso se termina a la fuerza, el siguiente ciclo real borra los restos de ciclos anteriores.

Si la verificación detecta un sistema de archivos de solo lectura o falta de espacio, el PR queda en borrador
y el agente no le pide a Aider cambios de código por ese problema. Esto no evita que se llene el disco de la Mac:
si el volumen de datos no tiene espacio, hay que liberar espacio antes de volver a ejecutar el agente.
Para instalar este cambio hay que reconstruir la imagen del agente (`docker compose up -d --build agent`).

### Ajustes del backlog de enero (r13.4)

Cuatro ajustes aprobados por Samuel para los issues de enero. El código nuevo está en
`agent/guachiman_agent/ajustes_r134.py`.

```mermaid
flowchart TD
    A["Aider implementa o aplica decisiones"] --> B["verificar: gofmt -l, go vet ./...,<br/>go test ./..., go build y smoke"]
    B --> C{"¿el issue tiene sección<br/>'Archivos probables'?"}
    C -->|no| E
    C -->|sí| D{"¿el diff toca solo esos archivos<br/>o sus _test.go vecinos?"}
    D -->|no| F["revertir lo que está fuera de alcance<br/>y pedirle el arreglo a Aider"]
    D -->|sí| E["limpieza de símbolos sin uso y gofmt final"]
    F --> G{"¿quedan intentos<br/>de arreglo?"}
    G -->|sí| B
    G -->|no| X["NO hay push ni PR nuevo.<br/>agente:fallo. Si ya hay PR,<br/>nota en su cuerpo"]
    E --> H["puerta antes del push:<br/>alcance + go vet ./... + go test<br/>de los paquetes tocados"]
    H -->|falla| G
    H -->|OK| P["push y abrir o actualizar el PR"]
    P --> T["terminar: diff mínimo<br/>(salvo issue de formato), capturas, CI"]
    T --> Q{"¿el diff mínimo cambió algo?"}
    Q -->|sí| R["puerta antes del push otra vez"]
    R -->|falla| U["deshacer el diff mínimo, sin push"]
    R -->|OK| V["push del diff mínimo"]
```

1. **Issue de formato (gofmt).** El diff mínimo (r13) y la limpieza de ruido de formato revertían los
   cambios que eran solo espacios. Si el issue pide justamente formatear, eso borraba el trabajo.
   Ahora esas dos limpiezas no tocan nada cuando el issue es de formato. Se detecta de dos maneras:
   - por label: `agente:formato` o `formato`;
   - por título: empieza con `chore(style)` o contiene `gofmt` (sin importar mayúsculas).
2. **Clon por issue (#287).** Ya estaba desde antes en `candado.py`: `usar_carpeta_del_issue` hace que
   cada issue trabaje en `data/agent/work/issue-<n>`, y `git_ops.ensure_clone` crea ese clon (copiando
   el clon compartido viejo si existe). Lo cubre `test_cada_issue_usa_su_propia_carpeta`.
3. **Verificar antes de cada push.** Antes, el commit WIP se subía apenas terminaba Aider, antes de
   verificar. Ahora `guardar_wip` solo commitea en el clon local del issue. Justo antes del push de
   `etapa_publicar` (primera apertura y rondas de decisiones) y del push del diff mínimo en la etapa
   de terminar, corre la **puerta antes del push**: alcance de archivos, `go vet ./...` y `go test` de
   los paquetes de los `.go` tocados. Si falla, usa los intentos de arreglo que queden en la ronda
   (`MAX_FIX_ITERATIONS`) pasándole la salida a Aider. Si sigue fallando, **no se pushea**: el issue
   recibe `agente:fallo` y se le saca `agente:en-curso`. En una ronda de decisiones, el PR queda como
   estaba en GitHub y se agrega una nota al final de su cuerpo. El arreglo de CI (`arreglar_ci`)
   tampoco sube un intento que no pasa la puerta. Los errores de disco o de solo lectura (r13.3) siguen
   sin pedirle cambios de código a Aider.
   - Cambio de comportamiento: antes, una verificación fallida abría un PR en borrador con el código
     roto. Ahora no hay push ni PR nuevo en ese caso.
4. **Alcance de archivos.** Si la spec del issue tiene una sección "Archivos probables" (encabezado
   markdown, línea en negrita o `Archivos probables:`, con o sin tildes), se leen las rutas de su lista,
   entre backticks o en texto plano. Después de verificar, si el diff toca otro archivo, se registra en
   el log, se revierte ese archivo a como estaba en la base (o se borra si era nuevo) y se le pide a
   Aider que lo corrija si quedan intentos. Se permiten los `_test.go` vecinos de un archivo listado
   (misma carpeta y mismo nombre) y los tests que la spec liste. Si la spec no tiene la sección, no se
   controla y queda escrito en el log.

### Pruebas

```bash
cd agent && python3 -m unittest -v test_agent   # sin red: simula gh, git, go y aider
cd .. && python3 -m unittest test_watcher
```

## Licencia

MIT. Copyright (c) 2026 Samuel Ignacio Carmona Rodriguez. Ver [LICENSE](LICENSE).
