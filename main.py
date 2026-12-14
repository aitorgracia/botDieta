import asyncio
import logging
import os
from datetime import time
from logging.handlers import TimedRotatingFileHandler

import pytz

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from dotenv import load_dotenv
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

import db
import diet
from handlers import (
    callback_adherencia,
    callback_ajuste,
    callback_medidas,
    callback_menu,
    callback_peso,
    callback_progreso,
    comando_adherencia,
    comando_ajuste,
    comando_avisos,
    comando_backup,
    comando_borrar,
    comando_cena,
    comando_comer,
    comando_dieta,
    comando_help,
    comando_historico,
    comando_historial_menus,
    comando_macros,
    comando_medidas,
    comando_menu,
    comando_ping,
    comando_progreso,
    comando_recetas,
    comando_semana,
    enviar_menu_diario,
    guardar_peso_handler,
    recordatorio_diario,
)

# --- LOGGING AUTOMÁTICO (Rotación diaria a medianoche) ---
handler_rotativo = TimedRotatingFileHandler(
    "bot.log",
    when="midnight",      # Rota exactamente a las 00:00
    interval=1,           # Cada 1 día
    backupCount=7,        # Guarda un histórico de 7 días, el resto se destruye solo
    encoding="utf-8"
)

# Configuramos el formato estándar limpio
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s — %(message)s")
handler_rotativo.setFormatter(formatter)

logging.basicConfig(
    level=logging.INFO,
    handlers=[
        handler_rotativo,
        logging.StreamHandler(),  # Mantiene la salida por consola
    ],
)
logger = logging.getLogger(__name__)


def _resolve_menu_time() -> time:
    """Lee hora de envío del menú desde diet.json; fallback seguro."""
    try:
        cfg = diet.load_config()
        notif = cfg.get("notification", {})
        hour = int(notif.get("hour", 7))
        minute = int(notif.get("minute", 30))
        tz = pytz.timezone(cfg.get("timezone", "Europe/Madrid"))
        return time(hour=hour, minute=minute, tzinfo=tz)
    except Exception as e:
        logger.warning(f"No se pudo leer hora de menú desde diet.json, usando 07:30 Europe/Madrid: {e}")
        return time(hour=7, minute=30, tzinfo=pytz.timezone("Europe/Madrid"))


def main():
    load_dotenv()
    token = os.getenv("BOT_TOKEN")
    allowed_id = int(os.getenv("ALLOWED_USER_ID", "0"))

    if not token:
        logger.critical("BOT_TOKEN no encontrado en .env — abortando.")
        raise SystemExit(1)

    # Inicializar base de datos
    db.init_db()


    app = Application.builder().token(token).build()

    # Comandos existentes (peso)
    app.add_handler(CommandHandler("semana",     comando_semana))
    app.add_handler(CommandHandler("borrar",     comando_borrar))
    app.add_handler(CommandHandler("historico",  comando_historico))
    app.add_handler(CommandHandler("backup",     comando_backup))
    app.add_handler(CommandHandler("help",       comando_help))
    app.add_handler(CommandHandler("ping",       comando_ping))
    app.add_handler(CommandHandler("avisos",     comando_avisos))
    app.add_handler(CommandHandler("ajuste",     comando_ajuste))
    app.add_handler(CommandHandler("medidas",    comando_medidas))
    app.add_handler(CommandHandler("progreso",   comando_progreso))
    app.add_handler(CommandHandler("adherencia", comando_adherencia))

    # Comandos nuevos (nutrición)
    app.add_handler(CommandHandler("dieta",      comando_dieta))
    app.add_handler(CommandHandler("menu",       comando_menu))
    app.add_handler(CommandHandler("comer",      comando_comer))
    app.add_handler(CommandHandler("cena",       comando_cena))
    app.add_handler(CommandHandler("recetas",    comando_recetas))
    app.add_handler(CommandHandler("macros",     comando_macros))
    app.add_handler(CommandHandler("historial",  comando_historial_menus))

    # Callbacks inline
    app.add_handler(CallbackQueryHandler(callback_menu, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(callback_ajuste, pattern=r"^adj:"))
    app.add_handler(CallbackQueryHandler(callback_medidas, pattern=r"^meas:"))
    app.add_handler(CallbackQueryHandler(callback_peso, pattern=r"^peso:"))
    app.add_handler(CallbackQueryHandler(callback_progreso, pattern=r"^prog:"))
    app.add_handler(CallbackQueryHandler(callback_adherencia, pattern=r"^adh:"))

    # Texto (peso / flujos guiados)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, guardar_peso_handler))

    # Tareas programadas (solo si ALLOWED_USER_ID está configurado)
    if allowed_id:
        # Un único job diario: pregunta de peso + menú del día.
        # (La hora se toma de diet.json notification; si falla, fallback 07:30 Europe/Madrid)
        menu_time = _resolve_menu_time()
        app.job_queue.run_daily(
            recordatorio_diario,
            time=menu_time,
            name="recordatorio_diario",
            chat_id=allowed_id,
        )
        logger.info(
            f"Recordatorio diario (peso + menú) activado para user_id={allowed_id} "
            f"a las {menu_time.strftime('%H:%M')} {menu_time.tzinfo}"
        )

    logger.info("Bot iniciado. Esperando mensajes...")
    app.run_polling()


if __name__ == "__main__":
    main()
