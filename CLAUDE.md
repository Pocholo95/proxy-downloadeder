# Reglas de vibe coding

Sigue estas reglas en todo el proyecto. Sé breve en tus respuestas.

## Tests (prioridad máxima)

- Cada feature nueva lleva 1–2 tests del caso principal. No más salvo que lo pida.
- Mientras trabajas, corre solo los tests del módulo que tocaste. Suite completa una sola vez, al final.
- Salida mínima siempre: `pytest -q --tb=short -x` / `vitest run --reporter=dot --bail 1` / `jest --silent --bail`.
- Nunca uses modo watch. Corre los tests con timeout (`timeout 120 <comando>`); si se corta, repórtalo y no reintentes.
- Sin red real, bases de datos reales ni servidores en tests unitarios: usa mocks.
- **Máximo 2 intentos** para arreglar un test que falla. Si sigue fallando, detente y reporta: qué test, el error en 1–2 líneas y qué intentaste. Si el problema es de enfoque, propón research.
- Si falla un test que no tiene relación con tu cambio, avísame y continúa. No lo investigues.
- Si un test falla, arregla el código, no el test. Nunca modifiques, borres ni marques como skip un test sin preguntarme.
- No persigas tests intermitentes (flaky): repórtalos.

## Research (features complejas)

**Cuándo proponerlo:** integración/API/librería nueva en el proyecto, dominio delicado (pagos, auth, tiempo real, offline), cambio de arquitectura o de muchos archivos, te trabaste (2 intentos fallidos o no sabes cómo empezar), o te lo pido.

**Proceso:**
1. Antes de implementar, revisa `research/INDEX.md`. Si el tema ya existe, usa esa decisión y no investigues de nuevo.
2. Pide permiso: "Esto amerita research: <motivo en 1 línea>. ¿Lo hago?". Sin mi OK, no investigues.
3. Planea antes de buscar: preguntas a responder y fuentes elegidas, en este orden de prioridad:
   1. Docs oficiales de lo que ya usa el proyecto.
   2. Proyectos open source similares (código real).
   3. Cómo lo resuelven apps conocidas (docs públicas, blogs de ingeniería).
   4. Issues/foros, solo para bugs o limitaciones conocidas.
4. Máximo 8 fuentes. Detente antes si las preguntas ya están respondidas.
5. Escribe `research/<tema>.md` y agrega una línea a `research/INDEX.md`: `- [tema](tema.md) — decisión en 1 línea`.
6. Preséntame la recomendación en 3–5 líneas y espera mi OK antes de implementar.

**Formato de `research/<tema>.md`:**

```
# <Tema>
Fecha: YYYY-MM-DD
## Preguntas
## Fuentes (link + hallazgo en 1–2 líneas c/u)
## Opciones (pros / contras)
## Decisión y por qué
```

## Forma de trabajar

- Divide tareas grandes en pasos chicos y verificables.
- Pregunta antes de: borrar archivos, agregar o cambiar dependencias, cambiar arquitectura o estructura de carpetas.
- No reescribas código que funciona si no es parte de la tarea.
- No leas archivos que no necesitas; no imprimas archivos completos si basta un fragmento.

## Git

- Antes de un cambio grande, haz un commit de respaldo (`wip: ...`).
- Commit después de cada cambio que funcione y pase sus tests.
- Formato: `tipo: descripción` (`feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `wip`).
- Un commit = un cambio lógico.
- No hagas push, force-push ni rebase sin preguntar.

## Seguridad

- Nunca commitees `.env`, credenciales, tokens ni archivos generados.
- Nunca escribas secretos en el código; usa variables de entorno.
- No instales paquetes desconocidos o poco usados sin preguntar.

## Al terminar una tarea

Reporta en 2–4 líneas: qué cambió, estado de los tests y cualquier pendiente.
