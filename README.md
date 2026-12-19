# Fragua

Fábrica de software para descargar y usar con tus propios repos de GitHub: agentes de IA que proponen y ejecutan, con gobierno determinista que decide qué pasa.

**Estado:** en construcción. Ya podés conectar tus repos, correr sus tests aislados de tu máquina, poner límites de gasto, usar el kill switch y correr evaluaciones. Todavía no incluye agentes ni escribe en GitHub.

## Primeros pasos

Requiere Python 3.13, git y [uv](https://docs.astral.sh/uv/) (`python -m pip install --user uv`; si no queda en el PATH, usar `python -m uv`).

```sh
uv tool install git+https://github.com/ryardin/fragua
fragua init                  # crea tu configuración
fragua doctor                # comprueba que Docker esté listo
fragua connect owner/repo    # conecta un repo, solo para lectura
fragua test owner/repo       # corre sus tests, aislados de tu máquina
```

`connect` baja una copia del repo, detecta cómo se corren sus tests y te pide que lo confirmes. Por ahora reconoce proyectos de Python y de Node. No ejecuta código del repo ni modifica nada en GitHub.

Los límites de gasto que trae la configuración son de ejemplo: revisalos antes de usarlos.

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

Los agentes van a usar modelos de Anthropic, con tu propia cuenta de la [consola](https://platform.claude.com/), que se paga aparte de una suscripción a Claude. Poné ahí también un límite de gasto. Para dar acceso a Fragua, elegí una opción:

- Iniciar sesión con `ant auth login`, de la [CLI de Anthropic](https://github.com/anthropics/anthropic-cli).
- Crear una clave de API y guardarla en la variable de entorno `ANTHROPIC_API_KEY`.

Fragua no guarda la credencial ni la pasa al contenedor donde corre el código. `fragua model check` comprueba el acceso sin gastar.

Antes de cada llamada, Fragua calcula su costo máximo con los precios de `routing_rules.yaml` y no la hace si supera alguno de tus límites. Esos precios no se actualizan solos.

Para trabajar, los agentes envían al proveedor del modelo el pedido y las partes del código que necesiten.

### Repos privados

Creá en GitHub un [token de acceso *fine-grained*](https://github.com/settings/personal-access-tokens/new) limitado a ese repo, con permiso de **solo lectura** sobre *Contents* e *Issues*, y guardalo en la variable de entorno `FRAGUA_GITHUB_TOKEN`. Fragua no lo escribe en disco.

## Dónde queda cada cosa

Fragua guarda tus datos en tu carpeta de usuario, separados del programa. Podés actualizarla o desinstalarla sin perderlos. Las carpetas donde ya trabajás no se tocan.

| Carpeta | Contenido |
| :--- | :--- |
| `~/.fragua/config/` | Tu configuración: repos conectados, límites de gasto y modelos. Es un repo git, y cada cambio se usa una vez commiteado |
| `~/.fragua/repos/owner__repo/` | La copia del código que usa Fragua |
| `~/.fragua/state/` | Historial, costos y kill switch |

En Windows, `~` es `C:\Users\<usuario>`. Para usar otra ubicación, definí la variable `FRAGUA_HOME`.

## Uso

Fragua usa la última versión commiteada de tu configuración. Con `--config-ref` podés fijarla a un tag.

| Comando | Qué hace |
| :--- | :--- |
| `fragua init` | Crea tu configuración |
| `fragua connect owner/repo` | Conecta un repo o actualiza su copia |
| `fragua doctor` | Comprueba Docker y el aislamiento |
| `fragua test owner/repo` | Corre los tests de un repo conectado dentro del sandbox |
| `fragua config validate <carpeta>` | Valida la configuración |
| `fragua config show` | Muestra la configuración en uso |
| `fragua model check` | Comprueba la credencial y los modelos, sin gastar |
| `fragua mode status` | Muestra el kill switch y el modo de cada repo |
| `fragua mode kill` / `fragua mode resume` | Detiene toda escritura / la habilita de nuevo |
| `fragua mode drill` | Hace el simulacro mensual del kill switch |
| `fragua budget status --repo owner/repo` | Muestra gasto, límite y remanente por nivel |
| `fragua summary` | Resumen diario de costo y avisos |
| `fragua evals example <carpeta>` | Crea el dataset de ejemplo |
| `fragua evals run` | Corre los evals y guarda el reporte |
| `fragua evals gate` / `fragua evals check-gate` | Compara con la línea base / exige un gate exitoso para un SHA |

Los evals corren los comandos de cada caso en tu máquina, sin sandbox: usá solo casos de confianza.

Opciones comunes, también como variables de entorno: `--config-repo` (`FRAGUA_CONFIG_REPO`), `--state-dir` (`FRAGUA_STATE_DIR`) y `--remote` (`FRAGUA_CONFIG_REMOTE`). Para que el flag `kill_switch` llegue desde GitHub hay que definir el remoto (por ejemplo `origin`); sin él se lee la rama local.

¿Querés modificar Fragua? Mirá [CONTRIBUTING.md](CONTRIBUTING.md).
