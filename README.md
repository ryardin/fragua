# Fragua

Fábrica de software para descargar y usar con tus propios repos de GitHub: agentes de IA que proponen y ejecutan, con gobierno determinista que decide qué pasa.

**Estado:** en construcción. Ya podés crear tu configuración, poner límites de gasto, usar el kill switch y correr evaluaciones. Todavía no incluye agentes ni escribe en GitHub.

## Qué es de la fábrica y qué es tuyo

| Parte | Dónde vive |
| :--- | :--- |
| Código de la fábrica | Este repo: `src/sf/`, igual para todos |
| Tu configuración: repos, límites de gasto, modelos | Un repo tuyo, `sf-config`, creado con `sf init` |
| Tus casos de evaluación | Un repo tuyo, `sf-evals`; para empezar, `sf evals example` |
| Los proyectos que opera la fábrica | Tus repos de GitHub, registrados en `repos.yaml` de tu `sf-config` |

## Primeros pasos

Requiere Python 3.13, git y [uv](https://docs.astral.sh/uv/) (`python -m pip install --user uv`; si no queda en el PATH, usar `python -m uv`).

```sh
git clone https://github.com/ryardin/fragua
uv tool install ./fragua
sf init mi-config            # tu configuración
sf evals example mis-evals   # casos de ejemplo, sin repos tuyos
```

Completá en `mi-config` tus repos, límites de gasto y modelos: los montos y modelos que trae son de ejemplo. Después validá, commiteá y publicá el primer tag:

```sh
sf config validate mi-config
git -C mi-config add -A
git -C mi-config commit -m "Configuración inicial"
git -C mi-config rev-parse HEAD      # usar este SHA abajo
sf evals run --config-repo mi-config --config-ref <sha> --dataset mis-evals
sf evals gate --config-repo mi-config --candidate <sha>
git -C mi-config tag v0.1.0
sf mode status --config-repo mi-config --config-ref v0.1.0
```

Los evals corren los comandos de cada caso en tu máquina, sin sandbox: usá solo casos de confianza.

## Uso

Toda instancia arranca desde un tag de tu `sf-config`.

| Comando | Qué hace |
| :--- | :--- |
| `sf init <carpeta>` | Crea tu `sf-config` |
| `sf config validate <carpeta>` | Valida la configuración |
| `sf config show` | Carga la configuración de un tag |
| `sf mode status` | Muestra el kill switch y el modo de cada repo |
| `sf mode kill` / `sf mode resume` | Detiene toda escritura / la habilita de nuevo |
| `sf mode drill` | Hace el simulacro mensual del kill switch |
| `sf budget status --repo owner/repo` | Muestra gasto, límite y remanente por nivel |
| `sf summary` | Resumen diario de costo y avisos |
| `sf evals example <carpeta>` | Crea el dataset de ejemplo |
| `sf evals run` | Corre los evals y guarda el reporte |
| `sf evals gate` / `sf evals check-gate` | Compara con la línea base / exige un gate exitoso para un SHA |

Opciones comunes, también como variables de entorno: `--config-repo` (`SF_CONFIG_REPO`), `--state-dir` (`SF_STATE_DIR`) y `--remote` (`SF_CONFIG_REMOTE`). Para que el flag `kill_switch` llegue desde GitHub hay que definir el remoto (por ejemplo `origin`); sin él se lee la rama local.

¿Querés modificar Fragua? Mirá [CONTRIBUTING.md](CONTRIBUTING.md).
