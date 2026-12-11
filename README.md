# Bot de Dieta — Telegram

Bot de Telegram personal y privado para:
- seguimiento diario de peso,
- cálculo automatizado de medias semanales,
- generación de collages fotográficos de progreso,
- planificación nutricional diaria (comida + cena) con objetivos configurables.

Diseñado para ejecutarse de forma continua en un VPS bajo la zona horaria de Madrid.

## Estructura del proyecto

```text
botDieta/
├── main.py          # Punto de entrada, handlers y tareas programadas (JobQueue)
├── handlers.py      # Handlers de Telegram (peso + nutrición)
├── db.py            # Persistencia SQLite (pesos, histórico, menús diarios)
├── diet.py          # Lógica nutricional: carga/validación diet.json, macros, selección de menú
├── diet.json        # Configuración nutricional (objetivos, alimentos, recetas, reglas)
├── collage.py       # Procesamiento de imágenes y renderizado del collage con Pillow
├── tests/           # Tests unitarios (nutrición + persistencia de menús)
├── requirements.txt # Dependencias
├── .env             # Variables de entorno privadas (NO subir a Git)
└── .env.example     # Plantilla pública de configuración
```

## Funcionalidades

### Peso (existente)
- Registro diario de peso enviando un número (ej. `96.2`).
- Cierre semanal automático al registrar el domingo (media semanal).
- Auto-rellenado histórico de semanas vacías.
- Historial de medias semanales (`/historico`).
- Collage semanal con 3 fotos (frente/perfil/espalda).
- Backup de la base de datos (`/backup`).

### Nutrición (nuevo)
- Objetivos nutricionales configurables en `diet.json`.
- Comidas fijas diarias (desayuno, almuerzo, merienda) configurables.
- Catálogo de recetas de comida/cena con ingredientes en gramos y en crudo.
- Cálculo de macros de recetas a partir de ingredientes (sin macros duplicados manualmente).
- Selección diaria de menú con puntuación (desviación de kcal/proteína/grasas/carbs, variedad, penalización por repetición reciente).
- Restricciones de frecuencia (ej. hígado máximo 1/semana) aplicadas por ingrediente.
- Envío automático diario del menú por Telegram junto al recordatorio de peso (hora configurable, zona horaria `Europe/Madrid`).
- Posibilidad de activar/desactivar avisos diarios con `/avisos on|off` (se guarda en BD).
- Botones inline para cambiar comida/cena/ambas, confirmar menú y ver comidas fijas.
- Persistencia de menú diario (snapshot) para que no cambie al reiniciar ni al consultar varias veces.
- Historial de menús guardados (`/historial`).

## Instalación y configuración

1. Clona el repositorio.
2. Crea y activa entorno virtual:
   ```bash
   python -m venv venv
   source venv/bin/activate  # Linux/macOS
   ```
3. Instala dependencias:
   ```bash
   pip install -r requirements.txt
   ```
4. Configura variables de entorno:
   ```bash
   cp .env.example .env
   ```
   Edita `.env`:
   ```env
   BOT_TOKEN="tu_token_de_telegram_aqui"
   ALLOWED_USER_ID="tu_id_numerico_aqui"
   ```

## Comandos

### Peso
- `96.2` (mensaje de texto): registra el peso del día.
- `/semana`: pesos de la semana en curso y media provisional.
- `/borrar`: elimina el último peso registrado.
- `/historico`: medias de peso de las últimas 12 semanas.
- `/backup`: envía `dieta.db`.
- `/resetfotos`: vacía la cola temporal de fotos.
- `/ping`: comprueba que el bot responde.

### Nutrición
- `/dieta`: muestra objetivos nutricionales y comidas fijas.
- `/menu`: muestra el menú del día (lo genera si no existe).
- `/comer`: muestra la comida recomendada del día.
- `/cena`: muestra la cena recomendada del día.
- `/recetas`: lista el catálogo de recetas.
- `/recetas comida` o `/recetas cena`: filtra por categoría.
- `/recetas <texto>`: busca por id/nombre (si hay una sola coincidencia muestra detalle).
- `/macros`: totales nutricionales del menú del día.
- `/historial`: historial de menús guardados (recomendados/confirmados).
- `/avisos on|off`: activa o desactiva los avisos diarios automáticos (pregunta de peso + menú).

## Configuración nutricional (`diet.json`)

`diet.json` es la fuente de verdad de la planificación nutricional. Todo lo nutricional debe configurarse ahí (no hardcodear en lógica).

### Qué contiene
- `targets`: objetivos diarios (`kcal`, `protein_g`, `fat_g`, `carbs_g`, `steps`).
- `tolerances`: tolerancias para selección (`kcal`, `protein_g`).
- `selection`: pesos de la función de puntuación y penalizaciones (repetición, variedad de proteína, etc.).
- `notification`: hora de envío del menú (`hour`, `minute`) y `timezone`.
- `foods`: catálogo de alimentos con macros por `100 g` (estimaciones editables).
- `fixed_meals`: comidas fijas diarias (ingredientes y cantidades).
- `recipes`: recetas de `lunch` y `dinner` (ingredientes, instrucciones, tags, etc.).
- `frequency_restrictions`: restricciones por ingrediente (ej. hígado 1 vez/semana).

### Cómo modificar objetivos
Edita `targets` en `diet.json`:
```json
"targets": {
  "kcal": 2700,
  "protein_g": 200,
  "fat_g": 80,
  "carbs_g": 295,
  "steps": 7000
}
```

### Cómo añadir un alimento
Añade una entrada en `foods` con `id` estable:
```json
"arroz_integral": {
  "name": "Arroz integral",
  "per_100g": { "kcal": 350, "protein_g": 7.5, "fat_g": 2.5, "carbs_g": 73.0 },
  "notes": "Estimación editable. Peso en crudo."
}
```

### Cómo añadir una receta
Añade la receta en `recipes.lunch` o `recipes.dinner`:
```json
{
  "id": "lunch_nueva_receta",
  "name": "Nombre receta",
  "category": "lunch",
  "ingredients": [
    { "food_id": "arroz_blanco", "grams": 120 },
    { "food_id": "pechuga_pollo", "grams": 200 }
  ],
  "instructions": "Pasos breves...",
  "prep_minutes": 20,
  "tags": ["rapido"]
}
```

Notas:
- Los macros de la receta se calculan automáticamente desde `foods` + cantidades.
- Usa `grams` para gramos en crudo/comestible según el alimento.
- Para unidades (ej. huevos), puedes usar `units` si el alimento define `unit_g` (o definir `unit_g` en el item).
- Para piezas (fruta/plátano) se puede usar `unit` + `unit_g` para peso comestible configurable.

### Cómo cambiar la hora del menú diario
En `diet.json`:
```json
"notification": { "hour": 7, "minute": 30 },
"timezone": "Europe/Madrid"
```
El bot programa el envío automático en esa hora.

## Lógica de selección de menú

1. Calcula macros de comidas fijas.
2. Calcula objetivo restante.
3. Evalúa combinaciones comida+cena.
4. Puntúa por desviación normalizada (kcal/proteína prioritarias; también grasas/carbs).
5. Penaliza recetas recientes y repetición de proteína principal.
6. Favorece variedad de fuentes de proteína.
7. Respeta restricciones de frecuencia (por receta y por ingrediente).
8. Elige aleatoriamente entre las mejores candidatas (`top_candidates`) para evitar repetición excesiva.

Si ninguna combinación cumple tolerancias, el bot selecciona la mejor disponible y muestra la desviación real (no inventa cumplimiento).

## Persistencia y migraciones

- La BD sigue siendo `dieta.db` (SQLite).
- `init_db()` crea tablas nuevas si no existen (`daily_menus`) sin borrar datos existentes.
- Los menús se guardan por `fecha_local` (único) con snapshot de recetas/totales.
- Confirmar un menú marca estado `confirmed` (no implica "consumido").

## Seguimiento de peso (mejora)

Además del histórico semanal existente, el bot muestra una tendencia simple:
- media móvil de 7 días (registros diarios),
- evolución semanal (vs 7 días previos),
- aviso orientativo tras >=21 días con datos suficientes.

No ajusta calorías automáticamente.

## Tests

Ejecutar tests (usa el venv del proyecto si ya tiene dependencias):
```bash
./venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```

Cubren:
- validación/carga de `diet.json`,
- cálculo de macros (comidas fijas y recetas),
- selección con restricciones (hígado semanal),
- cambios de comida/cena manteniendo la otra,
- persistencia de menús y confirmación.

## Despliegue en VPS (systemd)

Ejemplo de servicio:
```ini
[Unit]
Description=Bot de Telegram - Seguimiento de Dieta y Peso
After=network.target

[Service]
Type=simple
User=Aitor
WorkingDirectory=/home/Aitor/Projects/botDieta
ExecStart=/home/Aitor/Projects/botDieta/venv/bin/python main.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Comandos:
```bash
sudo systemctl daemon-reload
sudo systemctl enable botdieta.service
sudo systemctl start botdieta.service
sudo systemctl status botdieta.service
```

## Nota sobre los objetivos actuales y las recetas

Con las recetas y comidas fijas actuales configuradas en `diet.json`, el cálculo automático muestra que **ninguna combinación comida+cena queda dentro de la tolerancia inicial** de `±100 kcal` y `±15 g proteína` respecto a 2700 kcal / 200 g proteína.

- Las mejores combinaciones quedan aprox. en **+90/+130 kcal** y suelen quedar **altas en proteína** (aprox. `+10/+35 g`) según la combinación.
- El bot lo detecta y **muestra la desviación real** en `/menu` y `/macros` (no afirma cumplimiento).

Propuesta (sin aplicar automáticamente): reducir ligeramente carbohidratos en algunas comidas/cenas (por ejemplo -10 g arroz/pasta/cuscús/lentejas secas en comidas y/o -20/30 g patata/boniato o pan/tortilla en algunas cenas) y re-evaluar hasta que varias combinaciones entren en tolerancia. Conviene ajustar según preferencia de saciedad/rendimiento.
