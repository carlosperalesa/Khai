# Manual Técnico y Arquitectura de Khai

## Evolución a Córtex Agéntico Fluido (5 Pilares) — 22 de diciembre de 2026 (en implementación)

Arquitectura objetivo aprobada: **Núcleo Zero-Trust + Córtex Agéntico Fluido**. Se preservan intactos los invariantes duros (workers `--network none`, secretos/red/OAuth exclusivos en `Voice`, revisión AST+LLM de `Pixy` y `Journal` transaccional en SQLite) y se amplía la autonomía de razonamiento del LLM en 5 pilares:

1. **Identidad versionada y Gobernanza Root de Pixy:** `data/mind/identity.yaml` usa la etiqueta canónica `<pixy>` (en lugar de `<PIXy>`). `<CORE_RULES>` queda bloqueado frente a cambios desde Pixy; `<PERSONALITY>`, `<pixy>` y `<LEARNING>` admiten actualización atómica con historial `identity_revisions` y rollback vía aprobación `y/n` de Pixy. Tanto Khai como Pixy operan sin emojis. `Pixy.direct_response()` incorpora `<pixy>` en su propia voz.
2. **Memoria curada transparente (`USER.md` + `MEMORY.md` + FTS5):** `app/mind/curated_memory.py` mantiene `data/mind/USER.md` y `data/mind/MEMORY.md` con respaldo transaccional `memory_revisions`, rollback, presupuesto acotado de contexto, sincronización bidireccional con `user_profile` y consulta unificada `search_memory` sobre `episode_notes_fts`.
3. **Bucle acotado de razonamiento en `Mind`:** hasta 4 pasos de solo lectura (`inspect_capabilities`, `search_memory`, `get_recent_tasks`, `get_task_status`, `inspect_senses`) antes de responder o emitir una herramienta de acción (`start_task`, `connect_oauth`, `revise_task`, `report_issue`, etc.).
4. **Diagnóstico LLM-First en `Heart`:** investigación activa acotada sobre `Senses`/`CoreEyes` (`inspect_task`, `inspect_journal`, `inspect_logs`, `inspect_skill`, `inspect_capabilities`) tras las guardas deterministas inmutables, incluyendo detección de `owner_review_loop`, manteniendo fallback determinista si el LLM falla.
5. **Anti-bucle `owner_feedback`, prioridad de `/p` y `connect_oauth`:** todo mensaje `/p` se despacha siempre a Pixy antes de evaluar `WAITING_FEEDBACK`/`owner_feedback`; las peticiones de conexión OAuth y preferencias globales no quedan secuestradas por `revise_task` sobre tareas `UNVERIFIED`; `Coordinator` detiene la auto-extensión de presupuesto tras ≥ 2 `owner_reviews` consecutivos con el mismo conjunto de `services`.
6. **Modularización de `Coordinator` (`app/mind/coordination/`):** `app/mind/coordinator.py` queda como fachada compacta (~370 líneas) que compone `presentation.py`, `conversation_mixin.py`, `replies_mixin.py`, `recipes_mixin.py` y `state_machine_mixin.py`.

## Reparación y reinicio selectivo — 4 de noviembre de 2026

- **Estado operativo vigente:** correcciones desplegadas con migraciones y datos conservados. La purga fue bloqueada por revisión automática; el propietario eligió ejecución manual posterior. El [procedimiento manual](HISTORY_RESET_MANUAL.md) distingue reconstrucción de bases, borrado de respaldos y restos de Docker fuera de su alcance. High no estuvo disponible por capacidad Spot; no se acredita aceptación integral de creación y recuperación con el proveedor actual.
- **Causa previa a una propuesta:** si inferencia o catálogo fallan antes de devolver datos, ActionPlanner propaga el error original. Solo una respuesta recibida puede originar PlannerContractError y su evidencia privada; un rechazo de contenido del proveedor conserva LLMContentRejected para Heart.
- **Evidencia de aceptación:** la revisión final pasó 432 pruebas y 39 subpruebas en Windows y Linux. En producción, la búsqueda sintética cerró con cobertura, revisión explícita y una experiencia Dreams ligada a su única ejecución; el rechazo de creación dejó una experiencia routing sin run. Las pruebas automatizadas y la lectura aislada no sustituyen la aceptación conversacional pendiente de creación y recuperación.
- **Identidad del despliegue:** código 1525aae contrastado por SHA-256 entre checkout y contenedor, con la conservación del rechazo comprobada en el contenedor activo. GCP confirmó ausencia de VM de inferencia al cierre. La comprobación de estado productivo mantiene los hashes de identidad y artefactos; no aplica la herramienta de purga.
- **Autoridad por entrega:** los botones internos usan `label/value`. Las propuestas conversacionales de recuperación comienzan en `pending_delivery`; el acuse durable activa la decisión y sus 900 segundos de vigencia. La activación se reconcilia desde outbox/preguntas sin reenviar ni ampliar términos. Una respuesta explícita sigue siendo necesaria para habilitar una orden. Los timeouts de transporte no se reintentan automáticamente.
- **Contratos y evidencia:** el planificador valida identificadores y bindings con Pydantic y conserva rechazos privados mediante ModelDiagnostics. Heart distingue indisponibilidad de inferencia, rechazo del proveedor, fallo del Core y causa desconocida; estos hallazgos no conceden una remediación de skill por defecto. Una evolución fija tarea, skill, versión, hash y requisitos, conservando la revisión y autoridad de Pixy.
- **Verificación:** cobertura semántica y postcondiciones son independientes. Un resultado indeterminado permanece UNVERIFIED y puede reevaluarse sin repetir sus efectos. La cobertura satisfecha se reutiliza únicamente para el mismo hash de evidencia; VERIFYING vuelve a comprobarla antes de completar o promover.
- **Procedencia:** el manifiesto de primitivas pertenece al despliegue. `skill_origins` distingue primitive/generated/legacy y enlaza derivadas. Los nombres reservados de búsqueda y documentos se protegen incluso si una versión antigua no acredita su origen. Solo hashes incluidos en el manifiesto obtienen la clasificación de primitiva. Hand no sobrescribe, borra ni restaura estas identidades; puede construir una derivada con identidad propia. Las plantillas de proveedores residen en configuración declarativa, no en listas del Core.
- **Proveedores:** la sugerencia del LLM no equivale a elección del usuario. Se exige mención en el mensaje original, una selección explícita para el objetivo o una preferencia aprobada. La resolución precede al planificador y al selector. No hay fallback automático que convierta una búsqueda instalada en cobertura suficiente.
- **Purga offline:** `python -m scripts.reset_history --data-dir <ruta-absoluta>/data --dry-run` inventaría; `--validate` reconstruye temporalmente bases saneadas; `--apply` exige escritores detenidos y elimina historia y respaldos. La reconstrucción preserva el esquema y los ledgers de migración de cada propietario, sus índices, FTS y triggers de inmutabilidad; las migraciones posteriores se aplican al arrancar. Las tablas no incluidas expresamente en conservación quedan vacías. Se verifican integridad, relaciones y hashes antes de sustituir archivos.
- **Conservación:** identidad, secretos, certificados, dependencias, preferencias, reglas, catálogo, archivos de versiones y aprobaciones técnicas. Las experiencias anteriores se conservan como estadísticas depuradas sin transcripciones ni recibos; los contadores heredados quedan separados de los nuevos criterios de promoción. La aprobación retenida se identifica como tal; no se inventa un run que sustituya recibos borrados. Se eliminan backups de data y del directorio backups del proyecto; no existe rollback del historial tras esta operación.
- **Telegram:** Voice obtiene identificadores conocidos solo del chat privado del propietario y solicita borrado en lotes de hasta 100. Distingue ventana temporal, errores y aceptación del lote; esa aceptación no demuestra cada eliminación. El borrado precede a la purga SQLite. El corte almacenado evita reactivar mensajes y botones anteriores; las actualizaciones pendientes de Telegram también se descartan al reinstalar el webhook.
- **Contexto Docker:** se excluyen backups externos, archivos tgz/tar.gz, bases, directorios de credenciales y logs históricos. La purga se ejecuta desde el host, donde puede verificar y eliminar también backups fuera de data; el contenedor administrativo no monta ese directorio. Las imágenes antiguas y cachés permanecen conservadas por la decisión vigente del propietario; su limpieza inventariada queda pendiente y no la realiza reset_history.
- **Validación:** suites completas aprobadas en Python 3.12 y en imagen Linux/Python 3.10 derivada de la imagen final, con requirements-dev completos y sin red ni datos productivos. pytest se limita a tests para excluir cachés y archivos de trabajo. La aceptación del servidor distingue pruebas aisladas, ejecuciones reales y entregas Telegram; sus recibos y limitaciones se registran en CHECKPOINT.

Este documento consolida la arquitectura integral del sistema Khai, sus contratos, órganos especializados, almacenamiento transaccional, seguridad, decisiones de arquitectura (ADRs), procedimientos de operaciones, la infraestructura híbrida acelerada (Brain) y la arquitectura canónica de pruebas.

> [!NOTE]
> Para el registro histórico de despliegues, validaciones y cambios autorizados en producción, consultar [`CHECKPOINT.md`](../CHECKPOINT.md) y [`docs/VALIDATION.md`](./VALIDATION.md).

---

## 1. Visión General y Flujo de Órganos

Khai opera mediante órganos especializados con responsabilidades y límites estrictos:

```text
                  +-------------------------------------------------+
                  |               Usuario (Telegram)                |
                  +-----------------------+-------------------------+
                                          |
                                          v
                                +-------------------+
                                |       Voice       | (Red externa, secretos, webhooks)
                                +---------+---------+
                                          |
                                          v
                                +-------------------+
                                |   Mind / Brain    | (Intención, capacidad, razonamiento,
                                +---------+---------+  modos VM y fallback a Nano)
                                          |
                     +--------------------+--------------------+
                     |                                         |
                     v                                         v
           +-------------------+                     +-------------------+
           |       Pixy        | (Gobernanza)        |       Hand        | (Creación y ejecución)
           +---------+---------+                     +---------+---------+
                     |                                         |
                     |         +-------------------+           |
                     +-------->|       Heart       |<----------+
                               |   (Diagnóstico)   |
                               +---------+---------+
                                         |
                                         v
                               +-------------------+
                               |      Dreams       | (Aprendizaje y notas de episodios)
                               +-------------------+
```

### Roles y Responsabilidades:
- **Mind / Brain:** Mind interpreta el lenguaje natural extrayendo la intención (`Intent`), la capacidad requerida y el proveedor opcional. Incorpora **Brain** (`app/mind/brain/`), que actúa como la fachada unificada de razonamiento, selección de modelos, controlador de infraestructura VM Spot (`ModelController`) y orquestador del fallback inmediato a Nano con selección interactiva.
- **Hand:** Ciclo activo de herramientas persistente; investiga, genera código, valida esquemas y ejecuta órdenes en contenedores seguros.
- **Pixy:** Custodia de gobernanza, autoridad, secretos y contratos; solicita confirmación binaria (`y`/`n`) y emite `DecisionReceipt`.
- **Heart:** Diagnóstico objetivo de fallos reiterados apoyado en telemetría real, lectura de logs deduplicados y consulta estrictamente de **solo lectura** del código fuente interno (`app/**/*.py`, sin acceso a secretos ni escritura) vía `CoreEyes`, entregando diagnósticos y propuestas concretas para validación de Pixy y del propietario. Las consultas sobre transiciones de modelo no se vinculan a una tarea arbitraria; sin telemetría correlacionada se informa evidencia insuficiente sin generar un plan de reparación ajeno.

La recuperación de tareas distingue postcondiciones verificadas, entrega de una respuesta conversacional confirmada y evidencia insuficiente. La entrega no verifica la calidad de la respuesta. Las plantillas de Hand son propuestas no aprobadas y el lector de Voice acepta solo URLs explícitas del propietario, con límites y contenido no confiable. El diseño pendiente de continuidad con nano está en `docs/MODEL_TRANSITIONS.md`.

La skill `skills/web-search` llama a `brave_search.search` mediante Voice y devuelve resultados estructurados. Incluye SkillSpec, código sin dependencias y descriptor para Brave Search API. Voice resuelve `BRAVE_SEARCH_API_KEY` y la envía mediante `X-Subscription-Token`; el worker no recibe el secreto. Fue activada en producción el 31 de octubre tras revisión de Pixy y una ejecución aislada con recibo real; las actualizaciones futuras requieren repetir revisión, autorización y verificación.

La investigación de infraestructura de Hand usa `config/research.yaml` mediante `ResearchSearch` y el transporte existente de `ExternalGateway`: DNS público fijado, TLS, límites de tiempo, tamaño y frecuencia. El proveedor se declara en configuración; no se sustituyen proveedores al fallar. No modifica la inferencia de nano ni las preferencias de búsqueda del usuario. El candidato anterior de Google y su plantilla de descriptor fueron retirados del código local; los registros históricos de producción permanecen pendientes de migración.
- **Voice:** Concentrador único de conectividad externa con verificación TLS estricta, DNS pineado, resolución multihoming con priorización IPv4 y tolerancia a fallos de ruta IPv6, y aislamiento absoluto de secretos (`secrets.env`).
- **Dreams:** Conserva episodios de ejecuciones verificadas, fallos accionables y recuperaciones de Heart. El registro automático usa distilación determinista; la destilación semántica con LLM y la consolidación de episodios solo se ejecutan bajo demanda con `/dream`. Las promociones a `MEMORY.md`, `USER.md` o `rules` requieren revisión y aprobación vía Pixy.
- **Scheduler Durable (`app/kernel/scheduler.py`):** Gestiona recordatorios puntuales/recurrentes (`kind='reminder'`) y tareas programadas (`kind='task'`, `effect='read'|'write'`) en `control.sqlite3` sin depender de `cron` del SO, impulsado por `Coordinator.run()` y entregando avisos idempotentes por `VoiceMailbox` (con botones `10 min`, `30 min`, `1 hr`, `Otro`, `Listo`, envío garantizado ante *misfire* indicando atraso, confirmación explícita en cada disparo para `effect='write'` y aprobación `y/n` vía Pixy para alta frecuencia `< 1 h`).

### 1.1. Capa de Humanización y Experiencia de Usuario: Mind como Wrapper
Mind opera como la capa cognitiva y el envoltorio humano (*Human Interface Wrapper*) bidireccional entre la maquinaria técnica determinista de Khai (Heart, Hand, Workers y Skills) y el usuario:

```text
Usuario (Lenguaje Natural Humano)
   ▲                       │
   │ [Respuesta Empática]  │ [Solicitud Conversacional]
   │                       ▼
┌──────────────────────────────────────────────┐
│             MIND / BRAIN WRAPPER             │
│  - Inbound: Deducción contextual y perfil    │
│  - Outbound: Síntesis fluida y humana        │
│  - Incidentes: report_issue hacia Heart      │
└──────────────────────────────────────────────┘
   ▲                       │
   │ [Datos Estructurados] │ [Parámetros Inyectados]
   │                       ▼
Órganos Técnicos y Workers Deterministas
(Ejecuta código,            (Diagnósticos, auditorías,
 recipes y APIs)             red y seguridad)
```

1. **Inbound Wrapper (Ingreso y Deducción Contextual):**
   - Controla las preferencias y el perfil persistente del usuario (`user_profile` en `MemoryEngine`), incluyendo idioma (`es`), ubicación base (`Santiago, Chile`), sistema métrico (`units: metric`) y zona horaria.
   - En el enrutamiento y planificación de recetas (`ActionPlanner`), infiere y enlaza automáticamente entidades geográficas y preferencias conocidas a los pasos correspondientes, evitando preguntas redundantes al usuario.
   - Si un parámetro obligatorio falta y no existe en el perfil, formula preguntas en español natural y empático (ej. *"¿Podrías indicarme la ciudad para continuar?"*) erradicando consultas técnicas de variables como `¿Qué valores corresponden a city?`.

2. **Outbound Wrapper (Síntesis Humana y Despacho Orgánico):**
   - Transforma resultados crudos de herramientas, códigos de salida y estructuras JSON complejas en respuestas humanas coherentes, empáticas y redactadas con estilo profesional.
   - Aplica el principio de *mínimo hardcoding*: las respuestas no usan plantillas estáticas rígidas; el modelo redacta la explicación basándose en los hechos devueltos.
   - Erradica coletillas mecánicas predecibles (como *"¿Es correcto el resultado completo? Responde y, n..."*). Cuando un resultado es concluyente, lo entrega directamente de forma orgánica.
   - Despacha notificaciones intermedias de cortesía de forma asíncrona cuando una tarea requiere ejecución en segundo plano, evitando la percepción de lentitud o congelamiento.

3. **Canal de Incidentes Cognitivos hacia Heart (`report_issue`):**
   - Si durante la interacción el usuario expresa inconformidad, corrección o frustración respecto a la calidad semántica de una respuesta previa (ej. *"eso no es lo que te pedí"*, *"me diste el clima actual y te pedí el pronóstico"*), Mind no entra en bucle defensivo.
   - Invoca la herramienta `report_issue(complaint, severity="cognitive")` para abrir formalmente un caso de discrepancia cognitiva (`cognitive_discrepancy`) en Heart.
   - Heart audita la discrepancia contrastando la intención original, la evidencia obtenida y la queja del usuario, emitiendo un diagnóstico para evolucionar la receta o ajustar la skill sin requerir reintentos a ciegas.

4. **Interacción Orgánica en Decisiones de Gobernanza:**
   - Para aprobaciones de cambios root o nuevos servicios gestionados por Pixy, el wrapper integra botones táctiles inline (`InlineKeyboardMarkup`) con opciones binarias claras (`Sí, proceder` / `No, cancelar`).
   - Ante respuestas mixtas o clarificaciones durante la aprobación (ej. "sí, y además dame el viento", "¿sabes? ahora prefiero el clima de Valparaíso"), `Coordinator.answer_question` no emite bloqueos mecánicos de "responde sí o no"; ejecuta `revise_goal` adaptando el alcance y actualizando los requerimientos en caliente.

---

## 2. Contratos Canónicos del Sistema

Los contratos se definen como modelos Pydantic inmutables:

- **`Goal` (`app/contracts/goal.py`):** Define el objetivo atómico del usuario.
- **`SkillSpec` (`app/contracts/skill.py`):** Define la especificación formal de una habilidad. El versionado es correlativo de tres dígitos (`.001`, `.002`, etc.) derivado del último registro en SQLite `versions`.
- **`ServiceDescriptor` (`app/contracts/service_descriptor.py`):** Especificación declarativa de servicios externos consumibles por workers.
- **`DecisionReceipt` (`app/contracts/decision.py`):** Comprobante firmado de autorización emitido por Pixy.

---

## 3. Almacenamiento Transaccional Central (`data/control.sqlite3`)

Toda la persistencia transaccional reside en un único almacén SQLite central con aislamiento lógico por repositorios:

- `control_tasks`: Tareas, estado y resultados estructurados.
- `recovery_cases`: Casos de diagnóstico y planes emitidos por Heart.
- `authorizations`: Registros de gobernanza, decisiones y aprobaciones de Pixy.
- `skills`: Catálogo de especificaciones activas.
- `versions`: Historial de versiones y archivos zip inmutables de código.
- `common_journal`: Ciclos, etapas y eventos estructurados del sistema.
- `voice_outbox`: Mensajes salientes hacia el cliente de Telegram.
- `data/voice/secrets.env`: Administrado exclusivamente por Voice.

---

## 4. Límites de Seguridad y Aislamiento

1. **Workers Docker sin Red:** Los contenedores worker se ejecutan con flag `--network none`.
2. **Salida Exclusiva por Voice:** Ningún worker accede a la red; las solicitudes pasan por `khai_gateway.request` hacia la pasarela de Voice.
3. **Gestión de Secretos:** Los secretos nunca se envían al prompt ni a los workers. Voice inyecta tokens en cabeceras HTTP de forma privada.
4. **Gobernanza y Autoridad:** Solo el usuario autorizado (`TELEGRAM_USER_ID`) puede autorizar cambios root o nuevos servicios.

---

## 5. Decisiones Arquitectónicas Canónicas (ADRs)

### ADR-0001: Separar Aprendizaje, Reparación y Evolución
- **Decisión:** Tratar aprendizaje, reparación y evolución como finalidades distintas con criterios de aceptación independientes.
- **Consecuencias:** `COMPLETED`, `RECOVERED` y entrega confirmada representan hechos diferentes. Una reparación genera evidencia pero no demuestra aprendizaje hasta su reutilización exitosa. Dreams propone; no activa reglas ni despliega cambios sin supervisión.

### ADR-0002: Mantener Workers sin Red Directa
- **Decisión:** Mantener deshabilitada la red directa en los workers. Las operaciones externas pasan exclusivamente por Voice mediante servicios declarativos y recibos idempotentes.
- **Consecuencias:** Hand propone descriptores, Pixy autoriza su alcance y Voice registra el transporte. Los secretos permanecen aislados en Voice.

### ADR-0003: Control Store Común en `data/control.sqlite3`
- **Decisión:** Consolidar el estado operacional del Core en `data/control.sqlite3` manteniendo propietarios lógicos por repositorio.
- **Consecuencias:** Esquema estructurado y transaccional único. Migraciones versionadas por componente para prevenir colisiones.

### ADR-0004: Puertos Acotados, Repositorios Lógicos y Recibos
- **Decisión:** Cada órgano interactúa únicamente mediante un puerto formal inyectado en bootstrap con validación estricta de procedencia.
- **Consecuencias:** Desacoplamiento estricto. Los órganos no comparten conexiones SQLite directas entre sí. `trace_id` se reserva para correlación y no confiere autoridad.

### ADR-0005: Capacidades, Proveedores y Transparencia
- **Decisión:** Representar solicitudes bajo la tríada (capacidad, proveedor opcional, objetivo). Proveedores registrados en metadatos y resueltos por orden explícito, preferencia aprobada o consulta.
- **Consecuencias:** Agregar un proveedor nuevo no altera Mind ni Coordinator. Prohibidas las sustituciones silenciosas de servicios.

---

## 6. Operaciones, Despliegue y Ciclo de Vida

### Entorno de Producción:
- **Servidor:** Azure VM (`[AZURE_USER]@[AZURE_SERVER_IP]`, Ubuntu 24.04 aarch64 en `/opt/khai`).
- **Contenedores:**
  - `khai_core` (aplicación principal y webhook HTTPS en `:8443`).
  - `khai_docker_proxy` (controlador seguro del socket de Docker en `:8001`).

### Procedimiento de Despliegue:
La transferencia de secretos actualiza exclusivamente la clave necesaria en `data/voice/secrets.env`, conservando las demás credenciales y sin incluir valores en comandos, Git, logs o imágenes. La imagen excluye `data/` y archivos `.env`. Tras reconstruir el Core, verificar `/health`, SQLite y una operación real del servicio configurado. Una skill candidata solo entra al catálogo después de revisión de Pixy, ejecución aislada y evidencia del resultado.

1. Conectar por SSH a `[AZURE_USER]@[AZURE_SERVER_IP]`.
2. Actualizar código fuente: `cd /opt/khai && git pull origin main`.
3. Reconstruir y reiniciar contenedores: `sudo docker compose up -d --build bot`.
4. Verificar logs de inicio: `sudo docker logs --tail 30 khai_core`.
5. Comprobar integridad del sistema: `make stats` o consulta a `m.heart.check_integrity()`.

### Procedimiento de Purga y Mantenimiento:
- **Limpieza rutinaria:** Ejecutar `make clean` (elimina archivos temporales, logs antiguos y caché preservando `.venv`).
- **Purga de estado:** Se realiza resolviendo rutas absolutas para eliminar exclusivamente SQLite de runtime, borradores y workspaces generados, preservando siempre certificados, identidad y secretos (`secrets.env`).
- **Rollback:** Si un despliegue presenta problemas de arranque, se detiene el contenedor, se hace checkout al commit sano previo en Git, se reconstruye el contenedor y se documenta el incidente con `/p corrige el ultimo error`.

---

## 7. Infraestructura Acelerada de Inferencia y Razonamiento (Brain)

Khai cuenta con una arquitectura híbrida para inferencia local privada de alta velocidad y razonamiento avanzado sin depender exclusivamente de APIs comerciales externas.

### Unificación en Brain (`app/mind/brain/`):
- `Brain` consolida la fachada de razonamiento, selección de modelos, controlador de infraestructura (`ModelController`) y soporte de scripting en un único subsistema cohesivo.
- Se eliminó el directorio raíz obsoleto `/Dolphin/`, consolidando sus herramientas de aprovisionamiento en `app/mind/brain/gcloud-ollama.ps1`.
- Para preservar compatibilidad con código existente, `DolphinController` permanece definido como un alias directo de `ModelController`.

### Topología de Red e Infraestructura:
```text
  Telegram Webhook (:8443) ---> Azure VM (vm-carlosperales, Chile Central)
                                   |
                  Túnel WireGuard privado (UDP 51820)
                  10.200.0.1 (Azure) <-> 10.200.0.2 (GCP) (RTT ~22 ms)
                                   |
                                   v
             Nodo Efímero GCE Spot (us-west1-b, Oregón)
             Disco Persistente Único: dolphin-boot-disk (100 GB pd-balanced, auto-delete=no)
             Ubuntu 24.04 LTS, Ollama (:11434), Drivers NVIDIA L4 (580-server-open-gcp)
```

### Perfiles de Inferencia:
1. **Modo High (`high`):** GCE Spot `g2-standard-8` (8 vCPU, 32 GB RAM + 1x NVIDIA L4 24 GB VRAM). Modelo: `qwen2.5-32b-abliterated` (19 GB, 32B parámetros, ~$550 CLP/hora). Perfil prioritario para razonamiento técnico y generación estructurada.
2. **Modo Mid (`mid`):** GCE Spot `g2-standard-4` (4 vCPU, 16 GB RAM + 1x NVIDIA L4 24 GB VRAM). Modelo: `dolphin3:8b` (~$418 CLP/hora). Respuestas rápidas aceleradas por GPU.
3. **Modo Low (`low`):** GCE Spot `e2-standard-8` (8 vCPU, 32 GB RAM, CPU). Modelo: `dolphin3:8b` (~$152 CLP/hora). Inferencia privada en CPU de respaldo.
4. **Modo Nano (`nano`):** Gemini Cloud API ($0 cómputo GCE). La VM Spot se apaga/elimina conservando el disco persistente en reposo. Modo de coordinación general y fallback.

### Resiliencia y Fallback Inmediato a Nano (Constitución GEMINI.md):
- Exactamente el perfil solicitado por el usuario; sin cascada ciega que consuma presupuesto en VMs secundarias.
- Ante la caída o fallo de un perfil Spot (high, mid, low), Khai conmuta inmediatamente a **Modo Nano (Gemini)** para garantizar la continuidad conversacional sin demoras.
- Mensajería estricta durante transiciones:
  - Al iniciar conexión o cambio de modo: `[Conectando con Modo <nombre>]`
  - Al completar la conexión exitosamente: `[Modo <nombre> conectado]`
  - Al fallar un perfil: `[Modo <nombre> falló por: <motivo>]` (ej. `tiempo de espera agotado`, `spot no disponible`) seguido de `[Modo nano conectado]` y el despliegue interactivo de la botonera (`MODE_SELECTION_BUTTONS`) para que el usuario decida si reintentar o cambiar de modelo.
- Inactividad controlada: temporizador que apaga la VM tras 10 minutos sin tráfico para minimizar costos.
- Control de presupuestos en GCP con alarmas escalonadas cada $1.000 CLP.

---

## 8. Arquitectura Canónica de Pruebas y Certificación

Toda modificación al código fuente debe ser verificada localmente antes de cualquier despliegue mediante la suite de pruebas unitarias canónicas (`tests/test_*.py`).

**Ejecución estándar única:**
```bash
make test
```
*(Internamente invoca `pytest -q` de forma rápida y determinista).*

El estado vivo de certificación, la bitácora de ejecuciones y el conteo canónico de pruebas se mantienen exclusivamente en [`CHECKPOINT.md`](../CHECKPOINT.md).
