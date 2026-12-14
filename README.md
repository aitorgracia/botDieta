# Bot de Dieta — Telegram

Bot personal de Telegram para seguimiento de peso, medidas corporales, adherencia y planificación nutricional diaria. Funciona en local (sin servicios externos ni IA), usa SQLite y está pensado para ejecutarse en Docker/Raspberry Pi.

## Funcionalidades actuales

### Peso
- Registro diario enviando un número (ej. `96.2`).
- Si ya existe un peso ese día, el bot pide confirmación antes de sustituirlo (no duplica registros del mismo día).
- Recalcula medias semanales ISO (Europe/Madrid) de forma idempotente.
- El cierre semanal no depende de pesar el domingo y no borra pesos diarios.
- Conserva histórico indefinidamente (sin purga automática).
- No se inventan semanas vacías con `0 kg`.

### Medidas corporales (`/medidas`)
- Registro guiado por conversación (una medida por mensaje).
- Medidas disponibles: abdomen (ombligo), cintura, cadera, pecho, brazo, muslo, cuello (cm, decimales con punto o coma).
- Permite omitir medidas (se guardan como `NULL`, nunca como `0`).
- Resumen antes de guardar con confirmar/corregir/cancelar.
- Consulta último registro e histórico.
- Edición y borrado (con confirmación).
- Configuración de qué medidas se registran.
- Recordatorio semanal de medidas (sustituye al antiguo recordatorio de fotos).

### Progreso (`/progreso`)
- Gráficas PNG (Pillow, sin backend interactivo) para:
  - peso diario
  - media móvil 7 días
  - medias semanales
  - medidas corporales
- Periodos: 30/90/180 días o histórico completo.
- Incluye valor inicial, último, variación absoluta y porcentual.
- No inventa valores intermedios ni representa ausentes como cero.

### Nutrición / menús
- Menú diario (comida + cena) desde `diet.json`, con comidas fijas.
- Macros calculadas desde ingredientes (catálogo por 100 g).
- Selección determinista por puntuación con restricciones de variedad/frecuencia.
- Botones inline para cambiar comida/cena/ambas, confirmar y ver comidas fijas.
- Comandos: `/dieta`, `/menu`, `/comer`, `/cena`, `/recetas`, `/macros`, `/historial`.
- Valida combinaciones comida+cena contra tolerancias configuradas.
- Si no hay solución válida, lo indica explícitamente (no amplía tolerancias ni modifica el catálogo automáticamente).

### Adherencia (`/adherencia`)
- Registro diario: cumplido / algunos cambios / no cumplido.
- Comandos:
  - `/adherencia` (muestra estado de hoy y botones)
  - `/adherencia ayer` (o `YYYY-MM-DD`)
  - `/adherencia cumplido|cambios|no` (también `ayer`/fecha + estado)
  - `/adherencia resumen` (últimos 7 días)
  - `/adherencia on|off` (activa/desactiva pregunta diaria automática)
- Permite corregir respuestas anteriores.
- Persistencia en SQLite (`diet_adherence`), distingue sin respuesta vs incumplimiento.
- La confirmación del menú planificado no cuenta como consumo real.

### Ajuste calórico dinámico (`/ajuste`)
- Evaluación basada en tendencia de peso (medias móviles 7 días) y ventana mínima configurable (por defecto 21 días).
- Requiere registros suficientes y confirmación explícita del usuario antes de aplicar cambios.
- Tiene en cuenta adherencia registrada y evolución de abdomen (guardarraíles).
- Si está habilitado y procede, propone reducción del 5% de kcal aplicando la bajada solo a carbohidratos (proteína/grasa se mantienen).
- Respeta límite calórico inferior (`adjustment.min_kcal_limit`, obligatorio para habilitar).
- No aplica siguiente ajuste hasta que pasa el intervalo mínimo configurado.
- Guarda historial de ajustes en SQLite y permite revertir (`/ajuste revertir`).

### Informe semanal automático
- Envía resumen semanal (lunes) con:
  - media semana anterior/actual y variación
  - días con pesaje
  - tendencia de peso
  - últimas medidas y variación vs registro anterior (con fechas)
  - objetivos nutricionales vigentes
  - adherencia (solo si hay datos reales)

## Comandos

- `/semana` — pesos de la semana actual y media provisional
- `/historico` — medias semanales cerradas
- `/borrar` — borra el último peso registrado
- `/backup` — envía `dieta.db`
- `/avisos on|off` — activa/desactiva avisos diarios
- `/ajuste` — evaluar/proponer ajuste calórico (o `revertir`)
- `/medidas` — registrar/consultar/editar/eliminar/configurar medidas
- `/progreso` — gráficas de progreso
- `/adherencia` — registrar cumplimiento diario
- `/dieta` `/menu` `/comer` `/cena` `/recetas` `/macros` `/historial`

## Estructura del proyecto

```text
botDieta/
├── main.py            # Entrada, handlers y scheduler
├── handlers.py        # Comandos/callbacks Telegram
├── db.py              # SQLite + migraciones
├── diet.py            # Lógica nutricional y selección de menús
├── diet.json          # Configuración nutricional (personalizable)
├── progress_chart.py  # Render de gráficas PNG (Pillow)
├── tests/             # Tests unitarios
└── dieta.db           # Base de datos local (no versionar)
```

## Configuración

### Variables de entorno (`.env`)
- `BOT_TOKEN`
- `ALLOWED_USER_ID`

### `diet.json`
Contiene objetivos, tolerancias, catálogo de alimentos, recetas, reglas de selección y configuración de ajuste (`adjustment`).

Para habilitar el ajuste dinámico:
1. Define un límite inferior explícito en `adjustment.min_kcal_limit`.
2. Pon `adjustment.enabled` en `true`.

El bot no modifica tu `diet.json` automáticamente al aplicar ajustes; guarda la configuración efectiva en SQLite.

## Base de datos y migraciones

- Migraciones automáticas, idempotentes y no destructivas en `init_db()`.
- Conserva `dieta.db` existente.
- Añade tablas para medidas (`body_measurements`) y adherencia (`diet_adherence`).
- Consolida duplicados históricos de peso por fecha (mantiene el último registro).

## Ejecución local

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python main.py
```

## Docker

```bash
docker build -t bot-dieta .
docker run -d --name bot-dieta --restart unless-stopped --env-file .env -v $(pwd):/app bot-dieta
```

## Tests

```bash
./venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```
