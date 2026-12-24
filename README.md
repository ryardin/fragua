# Fragua

Fábrica de software para descargar y usar con tus propios repos de GitHub: agentes de IA que proponen y ejecutan, con gobierno determinista que decide qué pasa.

**Estado:** versión 0.3. Conectás un repo y Fragua propone cambios probados, aislados de tu máquina y con límites de gasto. Con `fragua try` elegís un issue y el cambio lo aplicás vos. Con `fragua run`, Fragua toma los issues que marcás y abre un PR con una GitHub App tuya. Solo lo integra si lo aprobás vos.

Con Claude Opus 5.5 resolvió los 20 [issues de ejemplo](#probar-qué-tan-bien-resuelve-un-modelo), por unos 0,05 USD cada uno, y en los 20 agregó tests que fallan sin el arreglo. Son chicos, de un solo archivo: en tu repo puede resolver menos y costar más.

## Primeros pasos

Requiere Python 3.13, git y [uv](https://docs.astral.sh/uv/) (`python -m pip install --user uv`; si no queda en el PATH, usar `python -m uv`).

```sh
uv tool install git+https://github.com/ryardin/fragua@v0.3.0
fragua init                  # crea tu configuración
fragua doctor                # comprueba que Docker esté listo
fragua connect owner/repo    # conecta un repo, solo para lectura
fragua test owner/repo       # corre sus tests, aislados de tu máquina
fragua model check           # comprueba el acceso al modelo de IA, sin gastar
fragua try owner/repo#12     # propone un cambio para ese issue (usa el modelo: tiene costo)
```

Si después la terminal no reconoce `fragua`, ejecutá `uv tool update-shell` y abrí otra terminal.

Para que Fragua abra los PRs sola, seguí con [Tu GitHub App](#tu-github-app) y [Que Fragua tome issues sola](#que-fragua-tome-issues-sola).

Para probarlo sin un repo propio, usá la tienda de ejemplo: `fragua connect ryardin/fragua-tienda` y `fragua try ryardin/fragua-tienda#7`.

`connect` baja una copia del repo y detecta cómo se corren sus tests. Te muestra el comando: apretá Enter para usarlo o escribí otro. Por ahora reconoce proyectos de Python y de Node. No ejecuta código del repo ni modifica nada en GitHub.

Los límites de gasto que trae la configuración son de ejemplo: revisalos antes de usarlos.

Para actualizar, instalá la versión nueva con `--force`. Las novedades están en [CHANGELOG.md](CHANGELOG.md) y tu versión, en `fragua --version`.

### Qué hace `fragua try`

1. Lee el issue con sus comentarios y actualiza la copia del código.
2. Corre los tests antes de tocar nada, para saber cuáles ya fallaban.
3. El agente lee el código, hace el cambio y lo prueba en el contenedor.
4. Fragua verifica el resultado en otro contenedor limpio. Si falla, el agente corrige hasta 2 veces.
5. Si el agente agregó o cambió tests, Fragua los corre sobre el código original: si pasan igual, avisa que no prueban el arreglo.
6. Revisa el cambio con sus controles: si modifica comprobaciones de tests que ya existían, si las dependencias nuevas o cambiadas quedan fijadas y, si el repo declara código generado, lo regenera y comprueba que coincida. El resultado va en la sección "Controles" del informe.

Al final muestra el cambio, el resultado de los tests, los intentos y el costo, y guarda el informe y el diff. Para probarlo en tu carpeta de trabajo, usá el `git apply` que te indica.

`fragua proposals` lista las propuestas guardadas, de la más nueva a la más vieja. Compara cada cambio con el código actual del repo y dice si está **aplicada** (el código ya lo tiene), **pendiente** (se puede aplicar) o **desactualizada** (el código cambió: conviene volver a correr `fragua try`).

Si una propuesta no te sirve, `fragua discard owner/repo#12` la marca como **descartada**: no se borra nada y `fragua proposals` la sigue mostrando, con esa marca. Si el issue tiene más de una propuesta, indicá cuál con la carpeta que muestra `fragua proposals`. Para deshacerlo, agregá `--undo`.

Revisá siempre el cambio: que los tests pasen no garantiza que resuelva el issue. Si el repo no tiene tests, `fragua connect` propone comprobar solo que el código de Python compile, y el informe avisa que la verificación fue limitada; podés indicar otro comando con `--test-command`. Si el repo es público, cualquiera puede escribir en sus issues; el informe avisa cuando un texto parece dar órdenes a la IA, pero puede no detectarlo.

El agente no puede modificar los workflows de GitHub ni la carpeta `.fragua/` del repo. La cantidad de correcciones y de pasos se ajusta en `global_policies.yaml`, en `coder`.

### Docker

El código de tus repos corre siempre en un contenedor descartable, sin acceso a tus archivos, tus credenciales ni la red. Para eso hace falta [Docker](https://docs.docker.com/get-started/get-docker/):

- **Linux:** Docker Engine.
- **Windows:** Docker Desktop y WSL. Si falta WSL, ejecutá `wsl --install --no-distribution` como administrador y reiniciá.
- **Mac:** Docker Desktop.

Docker Desktop requiere una suscripción paga en empresas grandes: revisá [sus condiciones](https://docs.docker.com/subscription/desktop-license/). `fragua init` y `fragua connect` funcionan sin Docker.

La primera vez, Fragua arma una imagen de unos 2 GB por stack. Puede tardar unos minutos.

### Cómo se instalan las dependencias

Antes de correr los tests, Fragua descarga las dependencias con acceso solo al registro oficial de paquetes (PyPI o npm). En ese paso no entra el código del repo ni se ejecutan scripts de instalación. Después corta la red.

Se aceptan `uv.lock`, `poetry.lock`, `requirements*.txt` y las dependencias declaradas en `pyproject.toml` o `setup.cfg`; en Node, npm, pnpm y Yarn. Por ahora no funcionan:

- Los paquetes de Python sin versión ya construida (*wheel*) y los de Node que necesitan su script de instalación.
- Las dependencias que vienen de otro lado, como un repo git o un registro privado.
- Los proyectos que no son compatibles con Python 3.13 o Node 24.
- Los tests que necesitan red u otros servicios, como una base de datos.

### Modelo de IA

Fragua trabaja con la IA que elijas, usando tu propia cuenta. De fábrica viene con Claude Opus 5.5, que es con la que se desarrolla. Estos proveedores ya vienen incluidos:

| Proveedor | Variable de entorno con tu clave |
| :--- | :--- |
| `anthropic` (Claude) | `ANTHROPIC_API_KEY`, o iniciar sesión con `ant auth login` |
| `gemini` | `GEMINI_API_KEY` |
| `openai` | `OPENAI_API_KEY` |
| `openrouter` | `OPENROUTER_API_KEY` |
| `groq` | `GROQ_API_KEY` |
| `mistral` | `MISTRAL_API_KEY` |
| `ollama`, en tu máquina | Sin clave ni costo |

Para cargar la clave solo en la terminal en que vas a usar Fragua, sin que quede guardada en disco ni en el historial:

```powershell
# PowerShell (Windows)
$env:ANTHROPIC_API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host 'Clave' -AsSecureString)).Password
```

```sh
# Linux o Mac
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
```

Pegá la clave cuando te la pida: no se ve mientras la escribís. Con otro proveedor, cambiá el nombre de la variable.

Para cambiar de modelo, indicá su precio por millón de tokens, que figura en la página del proveedor:

```sh
fragua model use gemini/gemini-helium --input-price 1.50 --output-price 7.50
fragua model check --role coder    # comprueba la clave y el modelo, sin gastar
```

- **Si la clave falta, quedó mal pegada o el proveedor la rechaza,** `fragua model check` te dice qué pasó y qué hacer, sin mostrarla.
- **El modelo tiene que poder usar herramientas** (*tool calling* o *function calling*). La calidad de las propuestas depende mucho del modelo: los chicos, como los que entran en una PC común, suelen fallar.
- **Límites de gasto:** antes de cada llamada, Fragua calcula su costo máximo con los precios que indicaste y no la hace si supera alguno de tus límites. Esos precios no se actualizan solos. Poné también un límite en la cuenta del proveedor.
- **Planes gratuitos:** indicá `--input-price 0 --output-price 0`. Suelen permitir pocas llamadas o pocos tokens por minuto y por día, y cada issue necesita varias llamadas. Si el proveedor rechaza el pedido por su tamaño, bajá `max_output_tokens` en `routing_rules.yaml`. Algunos proveedores usan lo que les enviás para mejorar sus productos, como el [plan gratuito de Gemini](https://ai.google.dev/gemini-api/terms): revisá las condiciones antes de usarlos con código privado.
- **Ollama:** ampliá la memoria de conversación con `OLLAMA_CONTEXT_LENGTH` (por ejemplo, 32768). Si queda corta, el modelo pierde el principio del pedido sin avisar.
- **Otros servidores:** sirve cualquiera compatible con la API Chat Completions de OpenAI. Se declara en `providers`, en `routing_rules.yaml`.

Los agentes envían al proveedor el pedido y las partes del código que necesiten. Fragua no guarda las claves ni las pasa al contenedor donde corre el código.

### Probar qué tan bien resuelve un modelo

`fragua evals measure` le da al modelo del Coder los 20 issues de [fragua-tienda](https://github.com/ryardin/fragua-tienda), una tienda de ejemplo con errores conocidos y tests propios, y cuenta cuántos resuelve:

```sh
fragua evals measure --max-usd 1 --cases 3    # una prueba corta, con los 3 primeros
fragua evals measure --max-usd 5              # los 20; los ya hechos no se repiten
```

- **Cuenta como resuelto** si pasa los tests del proyecto y además otros que el modelo no ve.
- **Siempre la misma versión:** baja el repo de GitHub en un commit fijo. Con `--example local` usa una copia incluida en Fragua, sin tests propios y sin bajar nada.
- El informe dice también en cuántas propuestas los tests nuevos fallan sin el arreglo, o sea, si lo prueban.
- **`--max-usd` es el tope de toda la medición.** Los límites de tu configuración también valen. Si el modelo es gratuito, no hace falta.
- **Si se corta** por la cuota del proveedor, la conexión o Ctrl+C, repetí el mismo comando: sigue desde el último issue terminado.
- **Si avanza lento,** la pantalla dice si el proveedor frenó los pedidos o si el modelo tarda en responder.
- **Para comparar modelos,** elegí otro con `fragua model use` y medí de nuevo. Cada medición se guarda aparte, en `~/.fragua/measurements/`, con su informe y los cambios propuestos.

Los issues de ejemplo son chicos: sirven para comparar modelos, no para saber cuántos resolvería en tu repo. Para eso, pasá tus propios casos con `--dataset`.

**El Reviewer se mide aparte,** con `--role reviewer`: revisa 10 cambios chicos a la misma tienda, 6 con un bug sembrado y 4 sanos, igual que en `fragua run` (el pedido, el cambio y la tienda para leer).

```sh
fragua evals measure --role reviewer --max-usd 2
```

- **Detectar** es frenar el cambio con un bloqueo en el archivo del bug. El informe lista el motivo de cada bloqueo, para que veas si acertó la razón.
- **Falso positivo** es frenar un cambio sano: le cuesta al Coder un reintento.
- Si una revisión no llega a un dictamen, cuenta como que no frenó.
- Medí de nuevo cada vez que cambies el modelo del Reviewer o su configuración: es otra medición y se guarda aparte.

### Repos privados

Creá en GitHub un [token de acceso *fine-grained*](https://github.com/settings/personal-access-tokens/new) limitado a ese repo, con permiso de **solo lectura** sobre *Contents* e *Issues*, y guardalo en la variable de entorno `FRAGUA_GITHUB_TOKEN`. Fragua no lo escribe en disco.

### Tu GitHub App

Para escribir en GitHub, Fragua usa una GitHub App tuya, no tu cuenta. Así los PRs no salen a tu nombre y podés aprobarlos vos. `fragua connect` comprueba que esté instalada en el repo y qué protecciones tiene su rama principal, y `fragua run` la usa para escribir.

```bash
fragua app create              # en tu cuenta; --org mi-org para una organización
```

Se abre el navegador con la App ya armada: confirmá en GitHub y después instalala en los repos donde va a trabajar Fragua. La App pide escribir contenido, pull requests, issues y checks, y leer Actions. No pide permiso para cambiar los workflows de CI ni la configuración del repo. Su clave privada queda en `~/.fragua/secrets/`, legible solo por tu usuario. `fragua app show` comprueba que GitHub la acepta.

### Que Fragua tome issues sola

Con el repo conectado y la App instalada, pasá el repo a modo normal y dejá `fragua run` abierto:

```bash
fragua mode set owner/repo normal    # comprueba la App, crea las labels y muestra qué le falta a la rama
fragua run                           # mira GitHub cada minuto; Ctrl+C para detenerlo
```

Marcá un issue con la label `ready-for-dev` y Fragua lo toma: le pone `in-progress` y el Coder lo trabaja igual que en `fragua try`, con el mismo límite de gasto. Después:

- **Si la propuesta pasa los tests**, Fragua abre un PR en borrador desde la rama `agent/<número>-<título>`, con el informe y `Closes #<número>`, y espera la CI del repo sobre ese commit:
  - **Si pasa, o si el repo no tiene CI**, revisa el **Reviewer**: otro modelo, que ve el issue, el cambio y el resultado de los controles y la CI, pero nada de lo que hizo el Coder. Puede leer y buscar en la versión del repo anterior al cambio; no ejecuta ni cambia nada. Publica una review de comentario en el PR, con comentarios en las líneas que señala. Nunca aprueba: la aprobación de un modelo no cuenta.
    - **Si bloquea**, el Coder corrige lo que señaló en un commit nuevo, con las mismas correcciones que la CI, y la CI y el Reviewer vuelven a revisar.
    - **Si no bloquea**, pasa el issue a `needs-human-approval`, con los riesgos que marcó, si marcó alguno. Lo saca de borrador para que lo revises. Si lo aprobás en GitHub, Fragua lo integra (ver abajo). Si el Reviewer no pudo revisar (por ejemplo, sin presupuesto), lo dice en el issue.
  - **Si falla**, la vuelve a correr una vez con un commit vacío, por si es un test inestable. Si esa vez pasa, lo avisa en el issue.
  - **Si falla de nuevo**, el Coder lee el log de lo que falló y corrige su propuesta en un commit nuevo del PR. Entre la CI, los controles y el Reviewer, lo intenta hasta 2 veces (`coder.max_pr_retries` en `global_policies.yaml`), dentro del mismo límite de gasto del issue.
  - **Si no lo logra, se agota el presupuesto o la CI no termina en una hora** (`--ci-timeout`), deja el issue en `needs-human-decision` con los checks que fallaron y la historia de las correcciones.
- **Si no lo logra**, comenta el informe en el issue y lo pasa a `needs-human-decision`.
- **En cada commit del PR, Fragua publica sus propios controles** como checks, que podés marcar como obligatorios en la protección de la rama:
  - **`fragua/test-diff`:** avisa si el cambio modifica o borra comprobaciones de tests que ya existían, por si se relajaron para que pasen. Queda neutro: no frena, pero conviene mirarlo.
  - **`fragua/dependencies`:** si el cambio agrega o cambia dependencias, cada una tiene que pedir una versión exacta y, si el repo usa lockfile, el lockfile también tiene que cambiar. Si no, falla y el Coder lo corrige antes de esperar la CI, con las mismas correcciones que la CI.
  - **`fragua/new-dependencies`:** lista cada dependencia que el cambio agrega o actualiza y busca sus vulnerabilidades conocidas en [OSV](https://osv.dev). A OSV solo viajan nombres de paquetes y versiones, nunca código. Si no hay vulnerabilidades queda neutro, para que una persona revise que sean las correctas; si las hay, falla y el Coder elige otra versión. Todavía no revisa nombres parecidos a paquetes conocidos, antigüedad, mantenedores ni licencia.
  - **`fragua/codegen`:** si el repo declara código generado (ver abajo), comprueba que coincida con lo que produce su fuente. Si no coincide o el generador falla, el check falla y el Coder lo corrige.
  - **`fragua/coverage`:** qué parte de las líneas de código cambiadas corren los tests. Todavía no se mide en ningún lenguaje: por ahora queda en "no aplica" y lo dice. Cuando se mida, por debajo del 80 % (`controls.min_diff_coverage` en `global_policies.yaml`, o `min_diff_coverage` por repo en `repos.yaml`) va a fallar y el Coder va a agregar los tests que falten.
  - **`fragua/risk-level`:** el nivel de riesgo del PR, calculado con reglas fijas sobre lo anterior, la CI, el Reviewer y los archivos que toca, sin un modelo de por medio. El check lista cada regla que disparó y, aparte, cada riesgo del Reviewer que lo subió. Los riesgos del Reviewer solo pueden subir el nivel. Nivel 2 significa que necesita tu aprobación. Por ahora todo PR queda en Nivel 2, porque ningún repo cumple todavía los requisitos para operar con menos supervisión. Si algo obligatorio falló, el check falla: el PR queda bloqueado.
- **Paquete de decisión:** al terminar, Fragua deja en el PR un comentario con lo que necesitás para aprobarlo o rechazarlo: el nivel, qué issue resuelve, qué archivos cambia (con las líneas agregadas y quitadas), las reglas que exigen una persona y, aparte, las señales que subieron el nivel, qué dijeron los controles, la CI y el Reviewer, cómo se deshace después de integrarlo y cuánto se gastó en el issue, sumando todas sus corridas.
- **Integración:** mientras `fragua run` está abierto, mira los PRs que esperan tu aprobación.
  - **Cuenta la aprobación de quienes están en `allowed_users`.** Si alguien de esa lista pidió cambios, no integra aunque otro haya aprobado.
  - **La aprobación vale para el código que viste.** Fragua compara el diff propio del PR en el commit que aprobaste con el de ahora (`git patch-id`). Si la rama solo se actualizó con la principal, la aprobación sigue valiendo. Si cambió el código, Fragua lo dice en el PR y espera que lo apruebes de nuevo.
  - **Integra de a un PR por repo.** Si la rama principal avanzó, primero pone el PR al día, lo verifica y espera la CI sobre ese commit. Si algo falla, el Coder lo corrige como siempre y hace falta aprobar de nuevo. Integra con squash: un commit por issue en la rama principal. GitHub solo lo integra si el PR sigue en el commit que Fragua verificó.
  - **Si la rama principal tiene merge queue**, Fragua pone el PR en la cola en vez de integrarlo, siempre que la punta siga en el commit que verificó. La cola lo prueba junto con lo que entra antes y lo integra con el método que tenga configurado. Si sale de la cola (falla esa verificación, un conflicto), cuenta como una corrección: Fragua lo pone al día, lo verifica y, si la aprobación sigue valiendo, lo vuelve a poner en la cola; si no quedan correcciones, lo deja a una persona. GitHub solo ofrece la merge queue en repos de organizaciones.
  - **Al terminar** borra la rama del PR y pasa el issue a `done`. Si GitHub no deja integrar (por ejemplo, el repo no admite squash), lo dice y deja el issue a una persona.
  - **Si integrás o cerrás el PR vos**, Fragua lo nota: integrado, el issue pasa a `done`; cerrado sin integrar, queda para una persona.
- **Si el cambio toca migraciones, archivos `.sql` o datos de prueba**, no abre PR: la propuesta queda en tu máquina (`fragua proposals`) y el issue pasa a `needs-human-decision`.

**Código generado.** Si el repo tiene archivos que salen de un comando (un cliente de una API, código a partir de un esquema), declaralos en `.fragua/codegen.yaml`:

```yaml
schema_version: 1
command: make api          # corre en el contenedor, sin red, con las dependencias instaladas
outputs: ["src/api/**"]    # los archivos que produce
```

El Coder no edita esos archivos: cambia su fuente. Al terminar, Fragua corre el comando en un contenedor limpio, suma a la propuesta los archivos generados que cambiaron y vuelve a correr los tests. Solo toma del contenedor los archivos declarados, hasta 1 MB cada uno.

**Zonas sensibles.** Si hay partes del repo que una persona tiene que mirar siempre (pagos, permisos), declaralas en `.fragua/sensitive.yaml`. Un PR que las toque lo dice en `fragua/risk-level`:

```yaml
schema_version: 1
paths: ["pagos/**", "src/auth/*.py"]
```

Fragua lee la lista del repo antes del cambio, así que un PR no puede sacarse de ella. Un cambio a la CI, a la infraestructura (`Dockerfile`, Terraform, `deploy/`) o a `.fragua/` también lo marca.

El commit lo crea GitHub a nombre de tu App, así que queda firmado. Cada propuesta también queda guardada en `~/.fragua/proposals/`, como las de `try`.

- **Quién puede marcar issues:** solo los usuarios de `allowed_users` en tu configuración. En un repo de tu cuenta personal, `fragua connect` te agrega a vos. En uno de una organización, sumá a cada persona con `fragua connect owner/repo --allow usuario`. Si alguien más pone la label, Fragua la ignora y te avisa.
- **De a un issue por vez,** en el orden en que se marcaron.
- **No toma trabajo** si el kill switch está activo o se agotó el presupuesto, y te dice por qué.
- **Si algo falla de su lado** (Docker, el modelo, la red), avisa en el issue sin dar detalles de tu máquina y lo pasa a `needs-human-decision`. El detalle queda en la terminal.
- **Consultar no gasta tu cuota de GitHub** cuando no hay cambios.
- **Si lo detenés con Ctrl+C a mitad de un issue,** Fragua guarda por dónde iba y le pone `paused`. La próxima vez que corras `fragua run`, lo retoma antes que los issues nuevos. Si la terminal se cerró de golpe, lo retoma a los pocos minutos de volver a arrancar.
- **Al retomar,** el Coder sigue con su cambio a medias. Si ya había un PR, Fragua lo usa en vez de abrir otro: lo pone al día con la rama principal y lo verifica antes de seguir esperando la CI. Si el cambio ya no aplica o deja de pasar los tests, el Coder lo corrige, y eso cuenta como una de las correcciones. Si mientras tanto alguien cerró o integró el PR, Fragua no lo toca.
- **Si el avance guardado quedó viejo** (más de 14 días, o la rama principal tiene más de 20 commits nuevos en los archivos que cambiaba), Fragua lo archiva, lo avisa en el issue y empieza de nuevo desde el issue. `fragua summary` muestra los que archivó en el día. Si alguien cerró el issue mientras tanto, no lo sigue.
- **Al arrancar,** borra los contenedores que haya dejado una corrida que terminó de golpe y las ramas `agent/...` que ya no sirven: las que no tienen un PR abierto, si todos sus commits son de tu App. También borra el avance guardado de los issues que se cerraron y, a los 30 días, el resto (los archivados, a los 90). Los plazos están en `checkpoints`, en `global_policies.yaml`.
- `fragua mode set` crea en el repo las labels que usa Fragua: `ready-for-dev`, `in-progress`, `needs-human-decision`, `needs-human-approval`, `paused`, `done` y `ready-for-spec`.

## Dónde queda cada cosa

Fragua guarda tus datos en tu carpeta de usuario, separados del programa. Podés actualizarla o desinstalarla sin perderlos. Las carpetas donde ya trabajás no se tocan.

| Carpeta | Contenido |
| :--- | :--- |
| `~/.fragua/config/` | Tu configuración: repos conectados, límites de gasto y modelos. Es un repo git, y cada cambio se usa una vez commiteado |
| `~/.fragua/repos/owner__repo/` | La copia del código que usa Fragua |
| `~/.fragua/proposals/` | Las propuestas de `fragua try` y `fragua run`: informe, diff y sus datos |
| `~/.fragua/measurements/` | Las mediciones de `fragua evals measure` |
| `~/.fragua/example-dataset-github/` | Los issues de ejemplo con los que mide (`example-dataset/` con `--example local`) |
| `~/.fragua/state/` | Historial, costos, kill switch y qué issue trabaja Fragua |
| `~/.fragua/secrets/` | La clave de tu GitHub App |

En Windows, `~` es `C:\Users\<usuario>`. Para usar otra ubicación, definí la variable `FRAGUA_HOME`.

## Uso

Fragua usa la última versión commiteada de tu configuración. Con `--config-ref` podés fijarla a un tag.

| Comando | Qué hace |
| :--- | :--- |
| `fragua init` | Crea tu configuración |
| `fragua connect owner/repo` | Conecta un repo o actualiza su copia |
| `fragua app create` | Crea tu GitHub App |
| `fragua app show` | Muestra tu GitHub App y comprueba su clave |
| `fragua mode set owner/repo normal` | Deja que Fragua escriba en GitHub en ese repo |
| `fragua run` | Toma de a uno los issues marcados con `ready-for-dev` y abre un PR en borrador con la propuesta |
| `fragua doctor` | Comprueba Docker y el aislamiento |
| `fragua test owner/repo` | Corre los tests de un repo conectado dentro del sandbox |
| `fragua try owner/repo#12` | Propone y prueba un cambio para un issue |
| `fragua proposals [owner/repo]` | Lista las propuestas guardadas y si el código ya las tiene |
| `fragua discard owner/repo#12` | Marca una propuesta como descartada, sin borrarla |
| `fragua config validate <carpeta>` | Valida la configuración |
| `fragua config show` | Muestra la configuración en uso |
| `fragua model use proveedor/modelo` | Cambia el modelo de IA |
| `fragua model check` | Comprueba la credencial y los modelos, sin gastar |
| `fragua mode status` | Muestra el kill switch y el modo de cada repo |
| `fragua mode kill` / `fragua mode resume` | Detiene toda escritura / la habilita de nuevo |
| `fragua mode drill` | Hace el simulacro mensual del kill switch |
| `fragua budget status --repo owner/repo` | Muestra gasto, límite y remanente por nivel |
| `fragua summary` | Resumen diario de costo y avisos |
| `fragua evals example <carpeta>` | Crea el dataset de ejemplo |
| `fragua evals measure` | Mide cuántos issues resuelve el modelo del Coder, o cuántos bugs frena el del Reviewer |
| `fragua evals run` | Corre los evals y guarda el reporte |
| `fragua evals gate` / `fragua evals check-gate` | Compara con la línea base / exige un gate exitoso para un SHA |

`fragua evals run` corre los comandos de cada caso en tu máquina, sin sandbox: usá solo casos de confianza.

Opciones comunes, también como variables de entorno: `--config-repo` (`FRAGUA_CONFIG_REPO`), `--state-dir` (`FRAGUA_STATE_DIR`) y `--remote` (`FRAGUA_CONFIG_REMOTE`). Para que el flag `kill_switch` llegue desde GitHub hay que definir el remoto (por ejemplo `origin`); sin él se lee la rama local.

¿Querés modificar Fragua? Mirá [CONTRIBUTING.md](CONTRIBUTING.md).

## Licencia

[Apache 2.0](LICENSE): podés usar, modificar y distribuir Fragua, también con fines comerciales, si conservás los avisos de licencia.
