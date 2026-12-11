import logging
import os
from datetime import datetime, timedelta

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

import collage as col
import db
import diet

logger = logging.getLogger(__name__)

# Configuraciones globales
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
TZ_MADRID = pytz.timezone("Europe/Madrid")

# --- DECORADOR DE SEGURIDAD ---


def solo_yo(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        user_id = user.id if user else None
        if ALLOWED_USER_ID and user_id != ALLOWED_USER_ID:
            logger.warning(f"Acceso denegado a user_id={user_id}")
            if update.message:
                await update.message.reply_text("⛔ No tienes permiso para usar este bot.")
            elif update.callback_query:
                await update.callback_query.answer("⛔ No tienes permiso.", show_alert=True)
            return
        return await func(update, context)

    return wrapper


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Cambiar comida", callback_data="menu:cambiar_comida"),
                InlineKeyboardButton("Cambiar cena", callback_data="menu:cambiar_cena"),
            ],
            [
                InlineKeyboardButton("Cambiar ambas", callback_data="menu:cambiar_ambas"),
                InlineKeyboardButton("Confirmar menú", callback_data="menu:confirmar"),
            ],
            [InlineKeyboardButton("Ver comidas fijas", callback_data="menu:ver_fijas")],
        ]
    )


def _load_cfg_safe():
    return diet.load_config()


def _selection_from_saved(cfg: dict, menu_row: dict) -> diet.MenuSelection:
    lunch = diet.build_recipe(cfg, menu_row["lunch_snapshot"])
    dinner = diet.build_recipe(cfg, menu_row["dinner_snapshot"])
    fixed = diet.fixed_meals_total(cfg)
    totals = menu_row.get("totals") or {}
    targets = menu_row.get("targets") or {k: float(cfg["targets"][k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")}
    deviations = menu_row.get("deviations") or {}
    total_macros = diet.Macros(
        kcal=float(totals.get("kcal", 0)),
        protein_g=float(totals.get("protein_g", 0)),
        fat_g=float(totals.get("fat_g", 0)),
        carbs_g=float(totals.get("carbs_g", 0)),
    )
    return diet.MenuSelection(
        lunch=lunch,
        dinner=dinner,
        fixed_macros=fixed,
        total_macros=total_macros,
        targets={k: float(v) for k, v in targets.items()},
        score=0.0,
        within_tolerance=bool(menu_row.get("within_tolerance")),
        deviations={k: float(v) for k, v in deviations.items()},
    )


def _menu_status_line(menu_row: dict | None) -> str:
    if not menu_row:
        return ""
    status = menu_row.get("status")
    if status == "confirmed":
        confirmed_at = menu_row.get("confirmed_at") or ""
        return f"\n\n✅ Menú confirmado{f' ({confirmed_at})' if confirmed_at else ''}."
    return "\n\n📝 Menú recomendado (pendiente de confirmar)."


def _format_menu_message(cfg: dict, menu_row: dict) -> str:
    selection = _selection_from_saved(cfg, menu_row)
    text = diet.format_daily_menu(cfg, selection)
    return text + _menu_status_line(menu_row)


def _save_selection(fecha_local: str, cfg: dict, selection: diet.MenuSelection) -> dict:
    return db.guardar_menu_recomendado(
        fecha_local=fecha_local,
        lunch_recipe_id=selection.lunch.id,
        dinner_recipe_id=selection.dinner.id,
        lunch_snapshot=selection.lunch.raw,
        dinner_snapshot=selection.dinner.raw,
        fixed_snapshot={"meals": cfg["fixed_meals"]},
        totals=selection.total_macros.as_dict(),
        targets={k: float(selection.targets[k]) for k in ("kcal", "protein_g", "fat_g", "carbs_g")},
        deviations={k: float(v) for k, v in selection.deviations.items()},
        within_tolerance=selection.within_tolerance,
    )


def _ensure_menu_for_date(fecha_local: str, cfg: dict | None = None) -> tuple[dict, dict]:
    cfg = cfg or _load_cfg_safe()
    existing = db.obtener_menu_por_fecha(fecha_local)
    if existing:
        return cfg, existing

    context_menus = db.obtener_menus_para_contexto(fecha_local, dias_atras=45)
    selection = diet.select_menu(cfg, target_date=datetime.fromisoformat(fecha_local).date(), confirmed_menus=context_menus)
    saved = _save_selection(fecha_local, cfg, selection)
    return cfg, saved


def _regenerate_menu(fecha_local: str, keep_lunch: bool, keep_dinner: bool) -> tuple[dict, dict]:
    cfg = _load_cfg_safe()
    current = db.obtener_menu_por_fecha(fecha_local)
    context_menus = db.obtener_menus_para_contexto(fecha_local, dias_atras=45)

    keep_lunch_id = current["lunch_recipe_id"] if (current and keep_lunch) else None
    keep_dinner_id = current["dinner_recipe_id"] if (current and keep_dinner) else None

    selection = diet.select_menu(
        cfg,
        target_date=datetime.fromisoformat(fecha_local).date(),
        confirmed_menus=context_menus,
        keep_lunch_id=keep_lunch_id,
        keep_dinner_id=keep_dinner_id,
    )
    saved = _save_selection(fecha_local, cfg, selection)
    return cfg, saved


# --- HANDLERS DE MENSAJES Y TEXTO ---


@solo_yo
async def guardar_peso_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    texto = update.message.text.strip()
    try:
        peso = float(texto.replace(",", "."))
        if not (30 < peso < 300):
            raise ValueError()

        db.guardar_peso(peso)
        pesos = db.pesos_semana_actual()
        media = sum(pesos) / len(pesos)

        # Obtenemos el día de la semana según el reloj de Madrid
        ahora = datetime.now(TZ_MADRID)
        es_domingo = ahora.weekday() == 6

        # Tendencia de peso (extra, no intrusiva)
        trend = calcular_tendencia_peso()

        if es_domingo:
            fecha_hoy = ahora.strftime("%Y-%m-%d")
            db.guardar_historico(fecha_hoy, media)

            msg = (
                f"✅ *{peso} kg* guardado.\n\n"
                f"🏁 *¡CIERRE DE SEMANA AUTOMÁTICO!*\n"
                f"📊 Media final guardada: *{media:.2f} kg* ({len(pesos)} días)."
            )
            if trend:
                msg += f"\n\n{trend}"
            msg += "\n\n📸 Ahora envíame las *3 fotos de progreso* seguidas (frente, perfil, espalda) para montar el collage."
            await update.message.reply_text(msg, parse_mode="Markdown")
        else:
            msg = (
                f"✅ *{peso} kg* guardado.\n"
                f"📊 Media provisional de la semana ({len(pesos)} registros): *{media:.2f} kg*"
            )
            if trend:
                msg += f"\n\n{trend}"
            await update.message.reply_text(msg, parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("❌ Número no válido. Envía solo el peso (ej: `96.2`)", parse_mode="Markdown")
    except diet.DietConfigError as e:
        logger.error(f"Error de configuración de dieta: {e}")
        await update.message.reply_text(
            f"⚠️ Peso guardado, pero la configuración de dieta tiene un error: {e}",
        )


@solo_yo
async def recibir_foto_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    foto_file = await update.message.photo[-1].get_file()
    foto_bytes = await foto_file.download_as_bytearray()

    # Guardamos en disco y comprobamos el estado de la cola
    col.guardar_foto(bytes(foto_bytes))
    num_fotos = col.fotos_recibidas()

    if num_fotos < 3:
        await update.message.reply_text(f"📸 Foto guardada ({num_fotos}/3). Mándame la siguiente.")
    else:
        await update.message.reply_text("⏳ ¡Tercera foto recibida! Procesando tu edit semanal...")
        pesos = db.pesos_semana_actual()

        # Si por casualidad procesas las fotos el lunes por retraso, pasamos un fallback de seguridad
        ruta_edit = col.generar_collage(pesos if pesos else [0.0])

        if ruta_edit and os.path.exists(ruta_edit):
            # Usamos 'with' para cerrar correctamente el descriptor del archivo y evitar fugas en el VPS
            with open(ruta_edit, "rb") as foto_archivo:
                await update.message.reply_photo(
                    photo=foto_archivo,
                    caption="🔥 *¡Tu progreso de la semana está listo!*\nLas fotos temporales han sido eliminadas del VPS.",
                    parse_mode="Markdown",
                )
            col.limpiar_fotos()
        else:
            await update.message.reply_text("❌ Error o faltan fotos temporales para generar el collage.")


# --- HANDLERS DE COMANDOS (PESO) ---


@solo_yo
async def comando_semana(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pesos = db.pesos_semana_actual()
    if not pesos:
        await update.message.reply_text("No hay registros esta semana.")
        return
    media = sum(pesos) / len(pesos)
    lista = "\n".join([f"  • {p} kg" for p in pesos])
    trend = calcular_tendencia_peso()
    msg = f"📋 *Pesos de esta semana:*\n{lista}\n\n📉 *Media provisional:* {media:.2f} kg"
    if trend:
        msg += f"\n\n{trend}"
    await update.message.reply_text(msg, parse_mode="Markdown")


@solo_yo
async def comando_historico(update: Update, context: ContextTypes.DEFAULT_TYPE):
    historico = db.obtener_historico(12)
    if not historico:
        await update.message.reply_text("El historial está vacío.")
        return

    lineas = []
    for r in reversed(historico):
        # Si la media es 0.0 significa que es una semana fantasma auto-rellenada
        if r["media_peso"] == 0.0:
            lineas.append(f"  • {r['fecha_cierre']}: ❌ *Sin registros*")
        else:
            lineas.append(f"  • {r['fecha_cierre']}: *{r['media_peso']} kg*")

    trend = calcular_tendencia_peso()
    msg = "📉 *Histórico (últimas semanas):*\n" + "\n".join(lineas)
    if trend:
        msg += f"\n\n{trend}"
    await update.message.reply_text(msg, parse_mode="Markdown")


@solo_yo
async def comando_borrar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    eliminado = db.borrar_ultimo_peso()
    if eliminado:
        await update.message.reply_text(f"🗑️ Último peso registrado ({eliminado} kg) eliminado.")
    else:
        await update.message.reply_text("No hay pesos que borrar.")


@solo_yo
async def comando_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if os.path.exists(db.DB_FILE):
        # Evitamos fugas de descriptores de archivo cerrando el flujo con 'with'
        with open(db.DB_FILE, "rb") as f_db:
            await update.message.reply_document(document=f_db, filename=db.DB_FILE, caption="💾 Copia de seguridad.")
    else:
        await update.message.reply_text("No se encuentra el archivo de base de datos.")


@solo_yo
async def comando_resetfotos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    col.limpiar_fotos()
    await update.message.reply_text("🗑️ Contenedor de fotos temporales vaciado.")


@solo_yo
async def comando_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *Comandos disponibles:*\n\n"
        "📝 *Registro diario*\n"
        "  Envía un número (ej: `96.2`) para guardar tu peso del día\n\n"
        "📋 /semana — Ver pesos de la semana en curso\n"
        "🗑️ /borrar — Elimina el último peso registrado\n"
        "📉 /historico — Medias de peso de las últimas 12 semanas\n"
        "💾 /backup — Recibe el archivo dieta.db\n"
        "🗑️ /resetfotos — Limpia la cola de fotos temporales\n"
        "🏓 /ping — Comprueba el sistema de envio de mensajes\n"
        "🔔 /avisos — Activa/desactiva avisos diarios (peso + menú)\n\n"
        "🥗 *Nutrición*\n"
        "  /dieta — Objetivos y comidas fijas\n"
        "  /menu — Menú del día (comida + cena)\n"
        "  /comer — Comida recomendada de hoy\n"
        "  /cena — Cena recomendada de hoy\n"
        "  /recetas — Consulta el catálogo de recetas\n"
        "  /macros — Totales nutricionales del menú del día\n"
        "  /historial — Historial de menús confirmados\n",
        parse_mode="Markdown",
    )


@solo_yo
async def comando_ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text="🏓 Pong! El bot puede enviarte mensajes.",
    )


@solo_yo
async def comando_avisos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Activa/desactiva avisos diarios (peso + menú)."""
    args = [a.strip().lower() for a in (context.args or []) if a.strip()]
    enabled_now = db.get_daily_notifications_enabled()

    if not args:
        estado = "activados ✅" if enabled_now else "desactivados 🔕"
        await update.message.reply_text(
            f"🔔 Avisos diarios: *{estado}*\n\n"
            "Uso:\n"
            "• `/avisos off` — desactivar recordatorio diario y menú automático\n"
            "• `/avisos on` — volver a activarlos\n",
            parse_mode="Markdown",
        )
        return

    action = args[0]
    if action in {"off", "0", "no", "false", "desactivar", "silenciar"}:
        db.set_daily_notifications_enabled(False)
        await update.message.reply_text("🔕 Avisos diarios desactivados. No enviaré recordatorio de peso ni menú automático hasta que uses `/avisos on`.", parse_mode="Markdown")
        return
    if action in {"on", "1", "si", "sí", "true", "activar"}:
        db.set_daily_notifications_enabled(True)
        await update.message.reply_text("🔔 Avisos diarios activados. Volveré a enviar el recordatorio diario y el menú automático.", parse_mode="Markdown")
        return

    await update.message.reply_text("Uso: `/avisos on` o `/avisos off`", parse_mode="Markdown")


# --- NUTRICIÓN / MENÚS ---


def _hoy_iso() -> str:
    try:
        cfg = diet.load_config()
        return diet.today_local_iso(cfg)
    except Exception:
        return datetime.now(TZ_MADRID).date().isoformat()


@solo_yo
async def comando_dieta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cfg = _load_cfg_safe()
        text = diet.format_targets(cfg) + "\n\n" + diet.format_fixed_meals(cfg)
        await update.message.reply_text(text, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        await update.message.reply_text(
            _format_menu_message(cfg, menu_row),
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")
    except Exception as e:
        logger.exception("Error en /menu")
        await update.message.reply_text(f"❌ No se pudo generar el menú: {e}")


@solo_yo
async def comando_comer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        await update.message.reply_text(diet.format_recipe_block(cfg, sel.lunch, "Comida"), parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_cena(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        await update.message.reply_text(diet.format_recipe_block(cfg, sel.dinner, "Cena"), parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_macros(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        fecha = _hoy_iso()
        cfg, menu_row = _ensure_menu_for_date(fecha)
        sel = _selection_from_saved(cfg, menu_row)
        fixed = diet.fixed_meals_total(cfg)
        text = (
            "**Macros del menú de hoy**\n\n"
            f"Comidas fijas: {diet.format_macros_line(fixed)}\n"
            f"Comida: {diet.format_macros_line(sel.lunch.macros)}\n"
            f"Cena: {diet.format_macros_line(sel.dinner.macros)}\n\n"
            f"{diet.format_totals(sel, cfg)}"
        )
        await update.message.reply_text(text, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_recetas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cfg = _load_cfg_safe()
        args = [a.strip().lower() for a in (context.args or []) if a.strip()]
        # Optional filter: /recetas comida|cena|all or recipe id/name fragment
        cat = None
        query = None
        for a in args:
            if a in {"comida", "lunch", "comidas"}:
                cat = "lunch"
            elif a in {"cena", "dinner", "cenas"}:
                cat = "dinner"
            else:
                query = a

        recipes = []
        for c in ([cat] if cat else ["lunch", "dinner"]):
            for r in cfg["recipes"][c]:
                recipes.append(r)

        if query:
            recipes = [r for r in recipes if query in r["id"].lower() or query in r["name"].lower()]

        if not recipes:
            await update.message.reply_text("No se encontraron recetas con ese filtro.")
            return

        # If a single recipe matches, show full detail
        if len(recipes) == 1:
            recipe = diet.build_recipe(cfg, recipes[0])
            text = diet.format_recipe_block(cfg, recipe, "Comida" if recipe.category == "lunch" else "Cena")
            text += f"\nID: `{recipe.id}`"
            await update.message.reply_text(text, parse_mode="Markdown")
            return

        lines = ["**Catálogo de recetas**", "Usa `/recetas comida`, `/recetas cena` o `/recetas <texto>` para filtrar.", ""]
        current_cat = None
        for r in recipes:
            if r["category"] != current_cat:
                current_cat = r["category"]
                lines.append("**Comidas**" if current_cat == "lunch" else "**Cenas**")
            recipe = diet.build_recipe(cfg, r)
            lines.append(f"- `{r['id']}`: {r['name']} ({recipe.macros.kcal:.0f} kcal, P {recipe.macros.protein_g:.0f}g)")
        # Telegram message limit safety
        msg = "\n".join(lines)
        if len(msg) > 3800:
            msg = msg[:3800] + "\n\n… (filtra con /recetas para ver más detalle)"
        await update.message.reply_text(msg, parse_mode="Markdown")
    except diet.DietConfigError as e:
        await update.message.reply_text(f"❌ Error en diet.json: {e}")


@solo_yo
async def comando_historial_menus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /historial -> menus confirmados (nuevo). Mantiene /historico para pesos.
    rows = db.obtener_historial_menus(limite=14)
    if not rows:
        await update.message.reply_text("No hay menús guardados todavía. Usa /menu para generar el de hoy.")
        return
    lines = ["**Historial de menús (últimos 14 días)**", ""]
    for row in rows:
        status = "✅" if row.get("status") == "confirmed" else "📝"
        lunch = (row.get("lunch_snapshot") or {}).get("name", row.get("lunch_recipe_id"))
        dinner = (row.get("dinner_snapshot") or {}).get("name", row.get("dinner_recipe_id"))
        totals = row.get("totals") or {}
        kcal = totals.get("kcal")
        prot = totals.get("protein_g")
        kcal_txt = f"{float(kcal):.0f} kcal" if kcal is not None else "?"
        prot_txt = f"P {float(prot):.0f}g" if prot is not None else "P ?"
        lines.append(f"{status} *{row['fecha_local']}*: {lunch} / {dinner} ({kcal_txt}, {prot_txt})")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


@solo_yo
async def callback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not data.startswith("menu:"):
        return

    action = data.split(":", 1)[1]
    fecha = _hoy_iso()

    try:
        cfg = _load_cfg_safe()
        if action == "ver_fijas":
            await query.message.reply_text(diet.format_fixed_meals(cfg), parse_mode="Markdown")
            return

        if action == "confirmar":
            # Ensure menu exists before confirming
            _cfg, existing = _ensure_menu_for_date(fecha, cfg)
            confirmed = db.confirmar_menu(fecha)
            if not confirmed:
                await query.message.reply_text("No hay menú para confirmar hoy.")
                return
            await query.edit_message_text(_format_menu_message(cfg, confirmed), parse_mode="Markdown", reply_markup=_menu_keyboard())
            await query.answer("Menú confirmado")
            return

        if action == "cambiar_comida":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=False, keep_dinner=True)
        elif action == "cambiar_cena":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=True, keep_dinner=False)
        elif action == "cambiar_ambas":
            cfg, saved = _regenerate_menu(fecha, keep_lunch=False, keep_dinner=False)
        else:
            await query.answer("Acción no reconocida", show_alert=True)
            return

        await query.edit_message_text(_format_menu_message(cfg, saved), parse_mode="Markdown", reply_markup=_menu_keyboard())
    except diet.DietConfigError as e:
        logger.error(f"Error diet.json en callback: {e}")
        await query.message.reply_text(f"❌ Error en diet.json: {e}")
    except Exception as e:
        logger.exception("Error en callback de menú")
        try:
            await query.message.reply_text(f"❌ No se pudo actualizar el menú: {e}")
        except Exception:
            pass


# --- TAREAS DE CONTEXTO / CRON ---


async def recordatorio_diario(context: ContextTypes.DEFAULT_TYPE):
    """Recordatorio diario: pregunta de peso + menú del día (si avisos activos)."""
    if not db.get_daily_notifications_enabled():
        logger.info("Recordatorio diario omitido: avisos diarios desactivados.")
        return

    hoy_date = datetime.now(TZ_MADRID).date()
    hoy = hoy_date.strftime("%Y-%m-%d")
    es_domingo = hoy_date.weekday() == 6

    with db.get_conn() as conn:
        ya_pesado = conn.execute("SELECT 1 FROM pesos WHERE fecha = ?", (hoy,)).fetchone()

    # 1) Pregunta de peso (solo si falta el peso de hoy)
    if not ya_pesado:
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text="⏰ ¡Recuerda pesarte hoy! Envíame el número cuando puedas.",
        )

    # 2) Menú diario (todos los días, además del recordatorio de peso)
    try:
        cfg = diet.load_config()
        fecha = diet.today_local_iso(cfg)
        cfg, menu_row = _ensure_menu_for_date(fecha, cfg)
        text = _format_menu_message(cfg, menu_row)
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
        logger.info(f"Menú diario enviado para {fecha}")
    except diet.DietConfigError as e:
        logger.error(f"No se pudo enviar menú diario: error en diet.json: {e}")
        try:
            await context.bot.send_message(
                chat_id=context.job.chat_id,
                text=f"⚠️ No se pudo enviar el menú diario porque diet.json tiene un error: {e}",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Error enviando menú diario")

    # 3) Aviso de fotos los domingos
    if es_domingo:
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text="📸 *¡Dia de fotos!*, envia las 3 fotos despues del peso para hacer el collage",
            parse_mode="Markdown",
        )


async def enviar_menu_diario(context: ContextTypes.DEFAULT_TYPE):
    """Compatibilidad: envía solo el menú diario si los avisos están activos."""
    if not db.get_daily_notifications_enabled():
        logger.info("Envío de menú omitido: avisos diarios desactivados.")
        return
    try:
        cfg = diet.load_config()
        fecha = diet.today_local_iso(cfg)
        cfg, menu_row = _ensure_menu_for_date(fecha, cfg)
        text = _format_menu_message(cfg, menu_row)
        await context.bot.send_message(
            chat_id=context.job.chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=_menu_keyboard(),
        )
        logger.info(f"Menú diario enviado para {fecha}")
    except diet.DietConfigError as e:
        logger.error(f"No se pudo enviar menú diario: error en diet.json: {e}")
        try:
            await context.bot.send_message(
                chat_id=context.job.chat_id,
                text=f"⚠️ No se pudo enviar el menú diario porque diet.json tiene un error: {e}",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("Error enviando menú diario")


# --- TENDENCIA DE PESO ---


def calcular_tendencia_peso() -> str | None:
    """Devuelve un texto corto con tendencia de peso, o None si no hay datos suficientes."""
    puntos = db.obtener_pesos_diarios_ordenados(limit_days=60)
    if len(puntos) < 2:
        return None

    # Media móvil 7 días (sobre últimos 7 registros diarios disponibles)
    ultimos_7 = puntos[-7:]
    media_7 = sum(p["peso"] for p in ultimos_7) / len(ultimos_7)

    # Evolución semanal: comparar media 7 días actual vs 7 días anteriores si hay datos
    prev_7 = puntos[-14:-7] if len(puntos) >= 14 else []
    linea = f"📈 *Tendencia peso (7 días)*: {media_7:.2f} kg"
    if prev_7:
        media_prev = sum(p["peso"] for p in prev_7) / len(prev_7)
        delta = media_7 - media_prev
        direccion = "bajando" if delta < -0.05 else ("subiendo" if delta > 0.05 else "estable")
        linea += f" ({direccion}, {delta:+.2f} kg vs semana anterior)"

    # Revisión nutricional tras >=21 días de datos suficientes (al menos 10 registros en 21 días)
    recientes_21 = [p for p in puntos if p["fecha"] >= (datetime.now(TZ_MADRID).date() - timedelta(days=20)).isoformat()]
    if len(recientes_21) >= 10 and len(puntos) >= 21 and prev_7:
        # ritmo semanal estimado con medias de 7 días
        delta_semana = media_7 - (sum(p["peso"] for p in prev_7) / len(prev_7))
        if delta_semana < -0.7:
            linea += "\n⚠️ Ritmo de pérdida alto (>0.7 kg/semana). Revisa adherencia y considera revisar calorías si se mantiene."
        elif delta_semana > -0.2 and delta_semana < 0.2:
            linea += "\nℹ️ Peso estable. Si el objetivo es definición, revisa la adherencia antes de cambiar calorías."
        elif delta_semana > 0.2:
            linea += "\nℹ️ Tendencia al alza. Revisa adherencia/fin de semana; si persiste 2-3 semanas, valora revisar calorías."
        else:
            linea += "\n✅ Ritmo de pérdida dentro del rango orientativo (0.3-0.5 kg/semana aprox.)."
        linea += "\n_No se ajustan calorías automáticamente; usa esta info como revisión._"
    elif len(puntos) >= 7:
        # poca info para revisión fuerte
        pass

    return linea
