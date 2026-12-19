# Fragua

Fábrica de software para descargar y usar con tus propios repos de GitHub: agentes de IA que proponen y ejecutan, con gobierno determinista que decide qué pasa.

**Estado:** en construcción. Ya podés crear tu configuración, poner límites de gasto, usar el kill switch y correr evaluaciones. Todavía no incluye agentes ni escribe en GitHub.

## Qué es de la fábrica y qué es tuyo

| Parte | Dónde vive |
| :--- | :--- |
| Código de la fábrica | Este repo: `src/fragua/`, igual para todos |
| Tu configuración: repos, límites de gasto, modelos | Un repo tuyo, `fragua-config`, creado con `fragua init` |
| Tus casos de evaluación | Un repo tuyo, `fragua-evals`; para empezar, `fragua evals example` |
| Los proyectos que opera la fábrica | Tus repos de GitHub, registrados en `repos.yaml` de tu `fragua-config` |

## Primeros pasos

Requiere Python 3.13, git y [uv](https://docs.astral.sh/uv/) (`python -m pip install --user uv`; si no queda en el PATH, usar `python -m uv`).

```sh
git clone https://github.com/ryardin/fragua
uv tool install ./fragua
fragua init mi-config            # tu configuración
fragua evals example mis-evals   # casos de ejemplo, sin repos tuyos
```

Completá en `mi-config` tus repos, límites de gasto y modelos: los montos y modelos que trae son de ejemplo. Después validá, commiteá y publicá el primer tag:

```sh
fragua config validate mi-config
git -C mi-config add -A
git -C mi-config commit -m "Configuración inicial"
git -C mi-config rev-parse HEAD      # usar este SHA abajo
fragua evals run --config-repo mi-config --config-ref <sha> --dataset mis-evals
fragua evals gate --config-repo mi-config --candidate <sha>
git -C mi-config tag v0.1.0
fragua mode status --config-repo mi-config --config-ref v0.1.0
```

Los evals corren los comandos de cada caso en tu máquina, sin sandbox: usá solo casos de confianza.

## Uso

Toda instancia arranca desde un tag de tu `fragua-config`.

| Comando | Qué hace |
| :--- | :--- |
| `fragua init <carpeta>` | Crea tu `fragua-config` |
| `fragua config validate <carpeta>` | Valida la configuración |
| `fragua config show` | Carga la configuración de un tag |
| `fragua mode status` | Muestra el kill switch y el modo de cada repo |
| `fragua mode kill` / `fragua mode resume` | Detiene toda escritura / la habilita de nuevo |
| `fragua mode drill` | Hace el simulacro mensual del kill switch |
| `fragua budget status --repo owner/repo` | Muestra gasto, límite y remanente por nivel |
| `fragua summary` | Resumen diario de costo y avisos |
| `fragua evals example <carpeta>` | Crea el dataset de ejemplo |
| `fragua evals run` | Corre los evals y guarda el reporte |
| `fragua evals gate` / `fragua evals check-gate` | Compara con la línea base / exige un gate exitoso para un SHA |

Opciones comunes, también como variables de entorno: `--config-repo` (`FRAGUA_CONFIG_REPO`), `--state-dir` (`FRAGUA_STATE_DIR`) y `--remote` (`FRAGUA_CONFIG_REMOTE`). Para que el flag `kill_switch` llegue desde GitHub hay que definir el remoto (por ejemplo `origin`); sin él se lee la rama local.

¿Querés modificar Fragua? Mirá [CONTRIBUTING.md](CONTRIBUTING.md).
