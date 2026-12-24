# Novedades

## Sin publicar

- **Reviewer en `fragua run`:** con la CI en verde, otro modelo revisa el PR sin ver nada de lo que hizo el Coder: el issue, el cambio, los controles y la CI, y puede leer y buscar en la versión anterior del repo. Publica una review de comentario con hallazgos por línea (archivo, línea, severidad, categoría) y nunca aprueba. Si bloquea, el Coder corrige con el mismo contador que la CI; los riesgos quedan anotados para quien decide. Se configura en el rol `reviewer` de `routing_rules.yaml`: no puede usar el mismo modelo que el Coder salvo con `adversarial: true`, y solo puede tener herramientas de lectura (`leer`, `listar`, `buscar`). Si tu configuración es de antes, agregale `tools: [leer, listar, buscar]` al rol `reviewer` para que pueda leer el repo. `reviewer.max_steps` en `global_policies.yaml` limita las llamadas por revisión (30).
- **Nivel de riesgo (`fragua/risk-level`):** al final de cada PR, Fragua calcula el nivel con reglas fijas sobre los controles, la CI, el Reviewer y los archivos que toca, y lo publica como un check con cada motivo. Los riesgos del Reviewer solo pueden subirlo. Por ahora todo PR queda en Nivel 2: necesita tu aprobación. Las zonas que una persona tiene que mirar siempre se declaran en `.fragua/sensitive.yaml`.
- **Integración en `fragua run`:** cuando aprueba el PR alguien de `allowed_users`, Fragua lo integra con squash, de a uno por repo. Antes lo pone al día con la rama principal, lo verifica y espera la CI. La aprobación vale para el diff que se vio (`git patch-id`): actualizar con la rama principal no la invalida, cambiar el código sí. El PR deja de ser borrador al publicarse el paquete de decisión. Si el PR se integra o se cierra por fuera de Fragua, el issue sigue ese camino. Si la rama principal tiene merge queue, Fragua pone el PR en la cola; si sale de ella, cuenta como una corrección y lo vuelve a intentar.
- **Paquete de decisión:** al final de cada PR, Fragua comenta en el PR todo lo necesario para decidir: el nivel y sus motivos (las reglas y las señales por separado), qué cambia, qué dijeron los controles, la CI y el Reviewer, cómo se deshace y cuánto costó el issue.
- **`fragua evals measure --role reviewer`:** mide al modelo del Reviewer con 10 cambios a la tienda de ejemplo, 6 con un bug sembrado y 4 sanos: cuántos bugs frena y cuántos cambios sanos frena de más. Si ya tenías el dataset de ejemplo en `~/.fragua`, borralo y se vuelve a crear con estos casos.
- **Controles de Fragua:** cada propuesta pasa por controles fijos, sin la IA. En `fragua run` se publican como checks en cada commit del PR, y en `fragua try` van al informe.
  - `fragua/test-diff` avisa si el cambio modifica o borra comprobaciones de tests que ya existían.
  - `fragua/dependencies` exige versiones exactas en las dependencias que se agregan o cambian, y que se actualice el lockfile si el repo lo usa. Lee `requirements*.txt`, `pyproject.toml` (también Poetry y grupos de dependencias), `setup.cfg` y los `package.json` del repo.
  - `fragua/new-dependencies` lista las dependencias que se agregan o actualizan y consulta sus vulnerabilidades conocidas en OSV (solo viajan nombres y versiones). Sin vulnerabilidades queda neutro; con alguna, falla. Todavía no revisa nombres parecidos a paquetes conocidos, antigüedad, mantenedores ni licencia.
  - `fragua/coverage` va a medir qué parte de las líneas de código cambiadas corren los tests, con un mínimo del 80 % (`controls.min_diff_coverage` en `global_policies.yaml`, o `min_diff_coverage` por repo en `repos.yaml`). Todavía no se mide en ningún lenguaje: queda en "no aplica" y lo dice.
  - **Código generado:** si el repo declara archivos generados en `.fragua/codegen.yaml`, el Coder cambia su fuente y Fragua corre el generador en un contenedor limpio, suma a la propuesta los archivos que cambiaron y vuelve a correr los tests. `fragua/codegen` comprueba que coincidan con su fuente; si no, o si el generador falla, falla.
  - Si un control falla, el Coder lo corrige antes de esperar la CI, dentro de `coder.max_pr_retries`. Si no puede, el issue queda en `needs-human-decision` con lo que marcó.

## 0.3.0

Fragua ahora trabaja sola en GitHub: toma los issues que marcás, abre un PR en borrador y lo sigue hasta que la CI pasa, sin integrar nunca.

- **`fragua app create`:** crea tu propia GitHub App desde el navegador, con permisos mínimos y sin permiso para cambiar la CI. Es la identidad con la que Fragua va a escribir en GitHub. `fragua app show` comprueba su clave.
- `fragua connect` dice si la App está instalada en el repo y qué protecciones le faltan a su rama principal.
- **`fragua run`:** mientras está abierto, toma de a uno los issues marcados con `ready-for-dev` por las personas de `allowed_users`, los pasa a `in-progress` y el Coder los trabaja. Si la propuesta pasa los tests, abre un PR en borrador con `Closes #n` y un commit firmado por GitHub, y espera la CI del repo: si falla, la repite una vez por si es un test inestable, y si sigue fallando el Coder la corrige con el log, hasta `coder.max_pr_retries` veces; si no, o si toca migraciones o datos, deja el issue en `needs-human-decision` con el motivo. Respeta el kill switch y el presupuesto, y consultar sin cambios no gasta cuota de GitHub.
- **`fragua run` retoma lo que quedó a medias:** con Ctrl+C guarda por dónde iba y deja el issue en `paused`; al volver a arrancar lo retoma antes que los issues nuevos, también si la terminal se cerró de golpe. Reusa el PR abierto, lo pone al día con la rama principal y lo verifica antes de seguir. Al arrancar borra los contenedores que haya dejado una corrida anterior.
- **El avance guardado vence:** si tiene más de 14 días o la rama principal cambió mucho donde tocaba, Fragua lo archiva, lo avisa en el issue con un enlace al PR y empieza de nuevo desde el issue; `fragua summary` lo muestra. Se borra cuando el issue se cierra o a los 30 días, y los archivados a los 90 (`checkpoints` en `global_policies.yaml`). Si el issue se cerró mientras Fragua estaba detenida, no lo sigue.
- **`fragua run` borra sus ramas viejas al arrancar:** las `agent/...` sin un PR abierto, si todos sus commits son de la App.
- **`fragua mode set owner/repo normal`:** deja que Fragua escriba en GitHub en ese repo, si la App está instalada.
- `fragua connect --allow usuario` suma quién puede marcar issues. En un repo personal, de entrada es su dueño.
- **`fragua discard`:** marca una propuesta como descartada, sin borrar nada, y `fragua proposals` la muestra así. Se deshace con `--undo`.
- La ayuda de los comandos y los errores al escribirlos mal salen en castellano.
- `fragua budget status` y los avisos de presupuesto nombran los niveles y su estado en castellano.

Para actualizar: `uv tool install --force git+https://github.com/ryardin/fragua@v0.3.0`. Para usar `fragua run`, creá tu App con `fragua app create`.

## 0.2.0

- **`fragua proposals`:** lista las propuestas guardadas y dice si cada una está aplicada, pendiente o desactualizada respecto del código actual del repo.
- **Repos sin tests:** `fragua connect` propone comprobar que el código compile, el agente no agrega tests si el issue no los pide y el informe avisa que la verificación fue limitada.
- **Tests que prueban el arreglo:** si el agente agrega o cambia tests, Fragua los corre sobre el código original y avisa si pasan igual.
- **Cuenta sin saldo:** si el proveedor rechaza el pedido por falta de crédito o de cuota, Fragua lo dice en palabras simples y no reintenta en vano.
- **La medición usa [fragua-tienda](https://github.com/ryardin/fragua-tienda),** un repo público con tests propios. La copia incluida sigue disponible con `--example local`.
- **Perfiles de lenguaje:** todo lo que depende del lenguaje de un repo está en un perfil por lenguaje (Python y Node). Sumar uno no exige tocar el resto.
- La explicación del agente sale en el idioma del issue.
- `fragua connect` muestra el comando de tests detectado y se acepta con Enter. Si se responde "y" o "sí", avisa en vez de guardarlo como comando.
- Menos avisos falsos de texto sospechoso en el código, como `print(secrets.token_hex())`.
- El README explica cómo cargar la clave en la terminal y qué hacer si no se reconoce `fragua`.

Para actualizar: `uv tool install --force git+https://github.com/ryardin/fragua@v0.2.0`.

## 0.1.0

Primera versión.

- **Propuestas para un issue** (`fragua try`): un agente lee el código, hace el cambio y lo prueba. Fragua lo verifica en un entorno limpio y entrega el informe y el diff. No escribe en GitHub.
- **Aislamiento:** el código de los repos corre en contenedores descartables, sin red, credenciales ni acceso a tus archivos.
- **Repos de Python y Node,** públicos o privados, con detección del comando de tests.
- **Modelo a elección:** Claude, Gemini, OpenAI, OpenRouter, Groq, Mistral, Ollama y servidores compatibles con OpenAI.
- **Límites de gasto** por issue, día, repo e instancia, comprobados antes de cada llamada al modelo.
- **Medición** (`fragua evals measure`): cuántos issues resuelve un modelo y a qué costo.

Limitaciones conocidas:

- El agente puede equivocarse al explicar su cambio: revisá el diff.
- La explicación puede no salir en el idioma del issue.
- Algunas dependencias y tests no funcionan en el sandbox: están en el [README](README.md#cómo-se-instalan-las-dependencias).
