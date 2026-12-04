# Despliegue automatico verificado (prueba de conexion GitHub -> Render, 12-oct-2026)
# -*- coding: utf-8 -*-
"""
MAX 2.0 — Agente Inmobiliario de Acierta Max (ZMG)
===================================================
Webhook de Wati + Agente Claude con herramientas:
  - Busca propiedades en EasyBroker (venta y renta)
  - Envía fichas con foto por WhatsApp
  - Califica al cliente (Querer-Poder-Cómo-Cuándo-Dónde)
  - Registra leads en Google Sheets con folio ACIERTA-XXXX
  - Enruta correctamente RENTAS (corrige el pendiente conocido)

Despliegue: Render (Flask + gunicorn). Ver GUIA_IMPLEMENTACION.md
Variables de entorno requeridas:
  ANTHROPIC_API_KEY, EASYBROKER_API_KEY, WATI_API_KEY, WATI_BASE_URL,
  GOOGLE_CREDS_JSON (opcional), SHEET_ID (opcional),
  HUMAN_HANDOFF_NUMBER (opcional, tu WhatsApp para escalamiento)
"""

import os
import io
import math
import json
import time
import random
import datetime
import threading
import re
import unicodedata
import requests
from urllib.parse import quote
from flask import Flask, request, jsonify

# ------------------------------------------------------------------
# CONFIGURACIÓN (todo por variables de entorno — nunca en el código)
# ------------------------------------------------------------------
ANTHROPIC_API_KEY   = os.environ["ANTHROPIC_API_KEY"]
EASYBROKER_API_KEY  = os.environ["EASYBROKER_API_KEY"]
WATI_API_KEY        = os.environ["WATI_API_KEY"]
WATI_BASE_URL       = os.environ["WATI_BASE_URL"].rstrip("/")  # ej. https://live-mt-server.wati.io/437629
GOOGLE_CREDS_JSON   = os.environ.get("GOOGLE_CREDS_JSON") or os.environ.get("GOOGLE_CREDENTIALS", "")
SHEET_ID            = os.environ.get("SHEET_ID", "")
if "/d/" in SHEET_ID:  # tolerancia: si pegaron la URL completa, extraer el ID
    SHEET_ID = SHEET_ID.split("/d/")[1].split("/")[0]
HUMAN_HANDOFF       = os.environ.get("HUMAN_HANDOFF_NUMBER", "")
GMAIL_USER          = os.environ.get("GMAIL_USER", "")
GMAIL_PASS          = os.environ.get("GMAIL_PASS", "")
# Servidor de correo de salida. Por omisión Gmail; para el correo propio de
# acierta.com.mx (cPanel) usar MAIL_SMTP_HOST=mail.acierta.com.mx y el puerto
# que indique cPanel (465 con SSL o 587 con STARTTLS). GMAIL_USER/GMAIL_PASS
# guardan el correo completo y su contraseña, sea Gmail o el dominio propio.
MAIL_SMTP_HOST      = os.environ.get("MAIL_SMTP_HOST", "smtp.gmail.com")
MAIL_SMTP_PORT      = int(os.environ.get("MAIL_SMTP_PORT", "465") or 465)

def _smtp_conexion(timeout=30):
    """Abre la conexión SMTP ya autenticada, con SSL (465) o STARTTLS (587)."""
    import smtplib, ssl
    if MAIL_SMTP_PORT == 465:
        s = smtplib.SMTP_SSL(MAIL_SMTP_HOST, MAIL_SMTP_PORT, timeout=timeout, context=ssl.create_default_context())
    else:
        s = smtplib.SMTP(MAIL_SMTP_HOST, MAIL_SMTP_PORT, timeout=timeout)
        s.ehlo(); s.starttls(context=ssl.create_default_context()); s.ehlo()
    s.login(GMAIL_USER, GMAIL_PASS)
    return s

# ------------------------------------------------------------------
# EQUIPO DE VENDEDORES — rotacion round-robin
# Javier recibe copia de TODOS los leads siempre.
# Los demas reciben solo el que les toco en turno.
# ------------------------------------------------------------------
VENDEDORES = [
    {"nombre": "Javier Mendoza",  "phone": os.environ.get("VENDEDOR_JAVIER",  "3325773277")},
    {"nombre": "Ubaldo Mendez",   "phone": os.environ.get("VENDEDOR_UBALDO",  "3319128128")},
    {"nombre": "Leticia Enriquez","phone": os.environ.get("VENDEDOR_LETICIA", "3316183775")},
    {"nombre": "Gloria Navarro",  "phone": os.environ.get("VENDEDOR_GLORIA",  "3331270050")},
    {"nombre": "Paola Valencia",  "phone": os.environ.get("VENDEDOR_PAOLA",   "3338998750")},
    # dic-2026: coach con TERRITORIO propio. Atiende sola su plaza: no entra al reparto de la ZMG
    # (ni turnos ni cascada) y todo cliente de su plaza le llega directo, con copia a Javier.
    {"nombre": "Rocío Ivonne Rivera", "phone": os.environ.get("VENDEDOR_ROCIO", "3112274910"), "territorio": "Tepic"},
]
JAVIER_PHONE = VENDEDORES[0]["phone"]  # siempre recibe copia de todo
COACHES_TERRITORIO = {v["territorio"]: v for v in VENDEDORES if v.get("territorio")}
_TEL_TERRITORIALES = {v["phone"][-10:] for v in VENDEDORES if v.get("territorio")}
_VENDEDORES_ZMG = [v for v in VENDEDORES if not v.get("territorio")]


def _territorio_de(*textos):
    """'Tepic' si algún texto (municipio, zona, búsqueda, título o liga) habla de Tepic; si no, ''."""
    for t in textos:
        if t and "tepic" in str(t).lower():
            return "Tepic" if "Tepic" in COACHES_TERRITORIO else ""
    return ""
_TURNO_LOCK = threading.Lock()
_turno_actual = [0]  # indice en VENDEDORES, compartido entre threads

def _siguiente_vendedor():
    """Retorna el vendedor al que le toca este lead (round-robin).
    IMPORTANTE: no usa un contador en memoria -- ese contador se reinicia
    a cero en cada redeploy de Render (bug real: durante una sesión con
    muchos redeploys, SIEMPRE volvía a tocarle a Javier). En vez de eso,
    lee el último vendedor asignado en el Sheet CRM AIDA y regresa el
    siguiente en la lista -- así el turno sobrevive a cualquier reinicio."""
    ultimo_nombre = None
    try:
        sh = _crm_sheet()
        valores = sh.get_all_values()
        if len(valores) > 1:
            idx_vendedor = CRM_COLUMNAS.index("VENDEDOR")
            # Recorre de abajo hacia arriba buscando la última fila con
            # un nombre de vendedor válido (por si la última fila está
            # incompleta o a medio escribir).
            for fila in reversed(valores[1:]):
                if idx_vendedor < len(fila) and fila[idx_vendedor].strip():
                    ultimo_nombre = fila[idx_vendedor].strip()
                    break
    except Exception as e:
        print(f"[MAX-ROTACION] No se pudo leer el último vendedor del Sheet: {e}", flush=True)

    if ultimo_nombre:
        nombres = [v["nombre"] for v in _VENDEDORES_ZMG]
        if ultimo_nombre in nombres:
            siguiente_idx = (nombres.index(ultimo_nombre) + 1) % len(_VENDEDORES_ZMG)
            return _VENDEDORES_ZMG[siguiente_idx]
    # Sin historial legible (arranque en limpio) -- empieza en el primero.
    return VENDEDORES[0]

# ------------------------------------------------------------------
# CRM AIDA — Atencion / Interes / Deseo / Accion
# Un solo Sheet ("CRM AIDA") es la fuente de verdad de en qué fase va
# cada cliente, quién lo lleva, y qué falta. Javier lo puede ver y
# editar directamente en cualquier momento -- esa ES su supervisión.
# ------------------------------------------------------------------
CRM_HOJA = "CRM AIDA"
CRM_COLUMNAS = ["FOLIO", "FASE", "TELEFONO_CLIENTE", "NOMBRE_CLIENTE",
                "VENDEDOR", "VENDEDOR_PHONE", "PROPIEDADES",
                "CONTACTO_CLIENTE", "CONTACTO_ORIGINADOR", "FECHA_HORA_CITA",
                "VISITA_RESULTADO", "OPERACION", "DOCUMENTACION",
                "CONCLUIDO", "CREADO", "ULTIMA_ACCION", "PROXIMO_SEGUIMIENTO_TS",
                "VISITA_ACTIVA", "ULTIMA_UBICACION_TS", "ALERTA_ENVIADA",
                "CARPETA_CLIENTE_URL", "INTENTOS_SEGUIMIENTO", "CHAT_COMPLETO",
                "ESCALADO_A_JAVIER", "ULTIMA_RESPUESTA_VENDEDOR",
                # Checklist de visita (originador) -- pedido por Javier 2026-09-29
                "ORIGINADOR_NOMBRE", "ORIGINADOR_TEL", "ORIGINADOR_COMISION",
                "ORIGINADOR_PUNTUAL", "ORIGINADOR_INFO_OK", "ORIGINADOR_FICHA_OK",
                "ORIGINADOR_EXTRANOS",
                # Checklist de visita (cliente) y acuerdos
                "CLIENTE_CAPACIDAD", "CLIENTE_OBLIGADO_SOLIDARIO", "CLIENTE_INTERES",
                "VISITA_ACUERDOS"]
INTENTOS_ANTES_DE_ESCALAR = 2  # ~5 horas de silencio (3h + 2h) antes de avisarte a ti
SEGURIDAD_HOJA = "Seguridad Vendedores"
SEGURIDAD_COLUMNAS = ["FOLIO_CRM", "VENDEDOR", "VENDEDOR_PHONE", "FECHA_HORA",
                      "LATITUD", "LONGITUD"]
MINUTOS_ENTRE_UBICACION = 30  # cadencia pedida al vendedor
MINUTOS_TOLERANCIA_ALERTA = 45  # margen antes de avisar a Javier (30 + colchón)

# ------------------------------------------------------------------
# REFERENCIAS A BETTY — responsable de crédito. Cuando un cliente va a
# necesitar crédito bancario y/o Infonavit, se le avisa que sus datos se
# comparten con Betty, se le pide a ella que lo contacte, y se da
# seguimiento a AMBOS lados (Betty y, si hace falta, recordar al cliente)
# hasta que quede contactado -- con copia a Javier siempre.
# ------------------------------------------------------------------
BETTY_HOJA = "Referencias Betty"
BETTY_COLUMNAS = ["FOLIO", "TELEFONO_CLIENTE", "NOMBRE_CLIENTE", "NECESIDAD",
                  "CONTACTO_BETTY", "CREADO", "ULTIMA_ACCION",
                  "PROXIMO_SEGUIMIENTO_TS", "CONCLUIDO", "INTENTOS_SEGUIMIENTO",
                  "ESCALADO_A_JAVIER"]

def _betty_sheet():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    libro = gspread.authorize(creds).open_by_key(SHEET_ID)
    try:
        return libro.worksheet(BETTY_HOJA)
    except Exception:
        sh = libro.add_worksheet(title=BETTY_HOJA, rows=2000, cols=len(BETTY_COLUMNAS))
        sh.append_row(BETTY_COLUMNAS)
        return sh

def referir_a_betty(phone_cliente, nombre_cliente, necesidad):
    """Registra la referencia y avisa a Betty (con copia a Javier).
    `necesidad` describe brevemente qué busca el cliente: 'crédito
    bancario', 'Infonavit', 'Cofinavit', etc."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return {"referido": False, "motivo": "Sheets no configurado"}
    try:
        sh = _betty_sheet()
        n = len(sh.get_all_values())
        folio_betty = f"BETTY-{n:04d}"
        proximo = time.time() + (3 * 3600)  # primer check-in a Betty: 3 horas
        sh.append_row([folio_betty, phone_cliente, nombre_cliente, necesidad,
                       "Pendiente", hora_gdl(), hora_gdl(), str(proximo), "No", "0", "No"])
        msg_betty = (
            f"🏦 NUEVO CLIENTE PARA CRÉDITO — {folio_betty}\n\n"
            f"Cliente: {nombre_cliente}\n"
            f"WhatsApp: {phone_cliente}\n"
            f"Necesita: {necesidad}\n\n"
            f"Por favor contáctalo. En unas horas te pregunto si ya lo lograste."
        )
        wati_send_text(BETTY_PHONE, msg_betty)
        if JAVIER_PERSONAL:
            wati_send_text(JAVIER_PERSONAL,
                f"📋 COPIA — Se refirió a {nombre_cliente} ({phone_cliente}) con Betty "
                f"para {necesidad}. Folio: {folio_betty}")
        return {"referido": True, "folio_betty": folio_betty}
    except Exception as e:
        return {"referido": False, "motivo": str(e)[:200]}

def _betty_buscar_pendiente(texto=""):
    """Igual que con vendedores: si Betty tiene un solo caso activo, es
    ese; si tiene varios, usa el folio si lo menciona; si no lo
    menciona, regresa ambiguo en vez de adivinar."""
    sh = _betty_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return None, None, []
    headers = valores[0]
    activos = []
    for idx in range(len(valores) - 1, 0, -1):
        fila = dict(zip(headers, valores[idx] + [""] * (len(headers) - len(valores[idx]))))
        if fila.get("CONCLUIDO") != "Si":
            activos.append((idx + 1, fila))
    if not activos:
        return None, None, []
    m = re.search(r"BETTY-\d{4}", (texto or "").upper())
    if m:
        for fila_num, fila in activos:
            if fila.get("FOLIO") == m.group(0):
                return fila_num, fila, activos
    if len(activos) == 1:
        return activos[0][0], activos[0][1], activos
    return None, None, activos

def betty_procesar_respuesta(texto):
    """Parser determinístico de la respuesta de Betty a un check-in."""
    fila_num, registro, activos = _betty_buscar_pendiente(texto)
    if not activos:
        return False
    if not registro:
        lista = "\n".join(f"• {f.get('FOLIO')} — {f.get('NOMBRE_CLIENTE')}" for _, f in activos)
        wati_send_text(BETTY_PHONE,
            f"Tienes más de un caso pendiente, ¿a cuál te refieres? Contéstame con el folio:\n{lista}")
        return True
    sh = _betty_sheet()
    col = {h: i + 1 for i, h in enumerate(BETTY_COLUMNAS)}
    sh.update_cell(fila_num, col["INTENTOS_SEGUIMIENTO"], "0")
    sh.update_cell(fila_num, col["ESCALADO_A_JAVIER"], "No")
    t = texto.strip().lower()

    if any(p in t for p in ["si", "sí", "ya", "listo", "contactado", "lo contacté", "la contacté"]):
        sh.update_cell(fila_num, col["CONTACTO_BETTY"], "Si")
        sh.update_cell(fila_num, col["CONCLUIDO"], "Si")
        sh.update_cell(fila_num, col["ULTIMA_ACCION"], hora_gdl())
        wati_send_text(BETTY_PHONE, "Perfecto, gracias por confirmar 🙌")
        if JAVIER_PERSONAL:
            wati_send_text(JAVIER_PERSONAL,
                f"✅ Betty ya contactó a {registro.get('NOMBRE_CLIENTE')} ({registro.get('FOLIO')})")
        return True
    if any(p in t for p in ["no", "no he podido", "aún no", "todavía no"]):
        sh.update_cell(fila_num, col["CONTACTO_BETTY"], "No")
        sh.update_cell(fila_num, col["ULTIMA_ACCION"], hora_gdl())
        proximo = time.time() + (2 * 3600)
        sh.update_cell(fila_num, col["PROXIMO_SEGUIMIENTO_TS"], str(proximo))
        wati_send_text(BETTY_PHONE, "Entendido, te pregunto de nuevo en un rato. Gracias 👍")
        return True
    return False

def _betty_revisar_seguimientos():
    """Corre en el mismo ciclo de 1 hora que el resto del CRM."""
    sh = _betty_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return
    headers = valores[0]
    col = {h: i + 1 for i, h in enumerate(headers)}
    ahora = time.time()
    for idx in range(1, len(valores)):
        fila = dict(zip(headers, valores[idx] + [""] * (len(headers) - len(valores[idx]))))
        if fila.get("CONCLUIDO") == "Si":
            continue
        try:
            proximo = float(fila.get("PROXIMO_SEGUIMIENTO_TS") or 0)
        except ValueError:
            continue
        try:
            intentos = int(fila.get("INTENTOS_SEGUIMIENTO") or 0)
        except ValueError:
            intentos = 0
        if intentos >= INTENTOS_ANTES_DE_ESCALAR:
            if fila.get("ESCALADO_A_JAVIER") != "Si":  # solo se avisa UNA vez
                if JAVIER_PERSONAL:
                    notificar_interno(
                        JAVIER_PERSONAL,
                        f"⚠️ Betty no atendió sobre {fila.get('NOMBRE_CLIENTE')} ({fila.get('FOLIO')}). "
                        f"Por favor interven directamente.",
                        resumen_para_plantilla=(f"Betty no atendió | "
                            f"Cliente: {fila.get('NOMBRE_CLIENTE')} | Necesidad: {fila.get('NECESIDAD')} | "
                            f"Folio: {fila.get('FOLIO')}"),
                        template_name="seguimiento_lead")
                sh.update_cell(idx + 1, col["ESCALADO_A_JAVIER"], "Si")
            continue
        if proximo and ahora >= proximo:
            notificar_interno(
                BETTY_PHONE,
                f"Hola! Seguimiento {fila.get('FOLIO')} — ¿ya contactaste a "
                f"{fila.get('NOMBRE_CLIENTE')} para lo de crédito? (sí/no)",
                resumen_para_plantilla=(f"Cliente: {fila.get('NOMBRE_CLIENTE')} | "
                    f"Necesidad: {fila.get('NECESIDAD')} | Intento #{intentos + 1} | "
                    f"Folio: {fila.get('FOLIO')}"),
                template_name="seguimiento_lead")
            sh.update_cell(idx + 1, col["PROXIMO_SEGUIMIENTO_TS"], str(ahora + 2 * 3600))
            sh.update_cell(idx + 1, col["INTENTOS_SEGUIMIENTO"], str(intentos + 1))

def _crm_sheet():
    """Abre (o crea, con encabezados) la pestaña CRM AIDA. Si ya existía
    con menos columnas de las que ahora tiene CRM_COLUMNAS (columnas
    agregadas después), extiende el encabezado físico -- puramente
    cosmético para que se vea bien al revisar el Sheet a mano, ya que
    _crm_fila_a_dict ya no depende de este encabezado para funcionar."""
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    libro = gspread.authorize(creds).open_by_key(SHEET_ID)
    try:
        sh = libro.worksheet(CRM_HOJA)
        encabezado_actual = sh.row_values(1)
        if len(encabezado_actual) < len(CRM_COLUMNAS):
            sh.update(f"A1", [CRM_COLUMNAS])
        return sh
    except gspread.WorksheetNotFound:
        sh = libro.add_worksheet(title=CRM_HOJA, rows=2000, cols=len(CRM_COLUMNAS))
        sh.append_row(CRM_COLUMNAS)
        return sh

def _crm_fila_a_dict(headers, fila):
    """IMPORTANTE: ignora `headers` (la fila 1 real del Sheet) y usa
    siempre CRM_COLUMNAS -- el Sheet "CRM AIDA" ya existía antes de que
    se agregaran columnas nuevas (ESCALADO_A_JAVIER, etc.) al código, y
    su encabezado físico nunca se actualizó. Si se lee con el encabezado
    real, esas columnas nuevas simplemente no aparecen en el dict nunca
    (esto causó un bug real en producción: la alerta de "vendedor no
    atendió" se repetía cada hora sin parar, porque ESCALADO_A_JAVIER
    jamás se encontraba al leer, sin importar que sí se hubiera guardado
    "Si" en la celda). Se mantiene el parámetro `headers` sin usar para
    no tener que tocar las 4 llamadas existentes."""
    return {CRM_COLUMNAS[i]: (fila[i] if i < len(fila) else "")
            for i in range(len(CRM_COLUMNAS))}

def _resumen_propiedades_para_plantilla(propiedades, max_chars=250):
    """Texto compacto 'Título (EB-XXXX)' por propiedad, para meter en el
    único parámetro de la plantilla 'notificacion_lead' -- el vendedor
    necesita el código EB para buscar al originador, así que SIEMPRE debe
    ir aquí, no solo en el mensaje normal que puede fallar."""
    partes = []
    for p in propiedades:
        titulo = (p.get("titulo") or "Propiedad").strip()
        codigo = p.get("codigo_eb") or "sin código"
        partes.append(f"{titulo} ({codigo})")
    texto = "; ".join(partes)
    if len(texto) > max_chars:
        texto = texto[:max_chars - 3] + "..."
    return texto


def _intentar_asignar_vendedor_automatico(phone, operacion_hint=""):
    """Dispara la asignación real de vendedor + arranque del CRM AIDA
    SOLO cuando se cumplen las 3 condiciones que definió Javier:
      1. Ya se sabe el nombre del cliente
      2. Ya se tiene su teléfono (siempre lo tenemos, es WhatsApp)
      3. Ya se le mandó AL MENOS una ficha (puede ser la primera que preguntó)
    Es seguro llamarla varias veces (desde registrar_lead, desde
    enviar_ficha, desde enviar_ficha_liga) -- solo actúa la primera vez
    que las 3 condiciones ya se cumplen, gracias a la bandera CRM_INICIADO."""
    m = memoria_leer(phone)
    if m.get("CRM_INICIADO") == "Si":
        return  # ya se asignó antes, no se repite
    nombre = m.get("NOMBRE", "")
    ficha_codigo = m.get("PRIMERA_FICHA_CODIGO", "")
    ficha_liga = m.get("PRIMERA_FICHA_LIGA", "")
    if not (nombre and (ficha_codigo or ficha_liga)):
        return  # todavía falta el nombre o la primera ficha

    propiedades = [{
        "codigo_eb": ficha_codigo,
        "titulo": m.get("PRIMERA_FICHA_TITULO", ""),
        "liga": ficha_liga,
    }]
    resultado = crm_crear_registro(phone, nombre, propiedades,
                                   operacion=operacion_hint or m.get("OPERACION", ""))
    if resultado.get("creado"):
        memoria_guardar(phone, CRM_INICIADO="Si")
        # Aviso EXPLÍCITO a Javier de qué vendedor quedó asignado -- esto es
        # aparte de la copia general del chat que ya recibe de cada mensaje.
        if JAVIER_PERSONAL:
            estado_notif = ("Ya se le mandó el chat completo y la ficha al vendedor."
                            if resultado.get("notificacion_enviada")
                            else "⚠️ OJO: el mensaje al vendedor NO se pudo entregar "
                                 "(probablemente no tiene sesión abierta de WhatsApp con "
                                 "Acierta Max) -- avísale tú directamente.")
            notificar_interno(
                JAVIER_PERSONAL,
                f"✅ ASIGNACIÓN AUTOMÁTICA — {resultado.get('folio_crm')}\n\n"
                f"Cliente: {nombre} ({phone})\n"
                f"Vendedor asignado: {resultado.get('vendedor')}\n\n"
                f"{estado_notif}",
                resumen_para_plantilla=(f"Cliente: {nombre} | WA: {phone} | "
                    f"Vendedor: {resultado.get('vendedor')} | "
                    f"Ficha: {_resumen_propiedades_para_plantilla(propiedades)} | "
                    f"Folio: {resultado.get('folio_crm')}"))


def _crm_buscar_activo_por_cliente(phone_cliente):
    """A diferencia de _crm_buscar_por_vendedor_pendiente (busca por
    vendedor), esta busca por TELÉFONO DEL CLIENTE -- para saber si ya
    tiene un expediente abierto antes de crear uno nuevo y duplicarlo."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return None, None
    headers = valores[0]
    for idx in range(len(valores) - 1, 0, -1):
        fila = _crm_fila_a_dict(headers, valores[idx])
        if fila.get("TELEFONO_CLIENTE") == phone_cliente and fila.get("CONCLUIDO") != "Si":
            return idx + 1, fila
    return None, None


def _msg_vendedor_web(folio_crm, nombre, phone, perfil, carpeta_url=""):
    """Aviso al vendedor cuando el cliente llega por el camino web (acierta.pro).
    A diferencia del flujo por WhatsApp, aquí NO hay chat ni ficha: el perfil
    viene de lo que el cliente contestó en el formulario."""
    lineas = [f"🆕 NUEVO CLIENTE ASIGNADO (desde acierta.pro) — {folio_crm}", "",
              f"Cliente: {nombre} ({phone})"]
    if perfil.get("email"):
        lineas.append(f"Correo: {perfil['email']}")
    lineas.append(f"Quiere: {perfil.get('resumen', '')}")
    if perfil.get("zona"):
        lineas.append(f"Zona: {perfil['zona']}")
    if perfil.get("cuando"):
        lineas.append(f"Para cuándo: {perfil['cuando']}")
    lineas += ["", "📋 Por favor:",
               "1. Escríbele por WhatsApp hoy para presentarte (él/ella aceptó que Acierta Max lo contacte).",
               "2. Confirma zona, presupuesto y forma de pago.",
               "3. Registra tu avance aquí mismo."]
    if carpeta_url:
        lineas += ["", f"📁 Expediente del cliente: {carpeta_url}"]
    lineas += ["", "En 3 horas te voy a preguntar cómo vas. Cualquier duda, contesta aquí mismo."]
    return "\n".join(lineas)


def crm_crear_registro(phone_cliente, nombre_cliente, propiedades, operacion="", perfil_web=None, vendedor_preferido=None, busca=""):
    """Arranca el expediente CRM AIDA de un cliente que ya calificó
    propiedades y quiere avanzar a visita. Reutiliza el MISMO vendedor
    que se le asignó desde el primer contacto (registrar_lead) -- nunca
    rifa uno distinto, para que sea una sola persona la que lleve al
    cliente de principio a fin. Le manda las fichas + claves EB, y
    programa el primer seguimiento a 3 horas. `propiedades` es una lista
    de dicts {codigo_eb, titulo, liga}.

    Si el cliente YA tiene un expediente activo (ej. se creó automático
    con su primera ficha, y ahora confirma visita a más propiedades),
    se ACTUALIZA ese mismo expediente en vez de crear uno duplicado."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return {"creado": False, "motivo": "Sheets no configurado"}
    try:
        sh = _crm_sheet()
        fila_existente, registro_existente = _crm_buscar_activo_por_cliente(phone_cliente)
        if fila_existente:
            col = {h: i + 1 for i, h in enumerate(CRM_COLUMNAS)}
            nuevas_propiedades = "; ".join(
                f"{p.get('codigo_eb','')}|{p.get('liga','')}" for p in propiedades)
            propiedades_actuales = registro_existente.get("PROPIEDADES", "")
            # Solo cuenta como novedad una clave que el expediente aún no tenía: si es la
            # misma propiedad (un reintento de WhatsApp o el cliente repitiendo), no se
            # vuelve a avisar al coach ni a Javier.
            _ya = {x.split("|")[0].strip().upper() for x in propiedades_actuales.split(";") if x.strip()}
            propiedades = [p for p in propiedades if (p.get("codigo_eb") or "").strip().upper() not in _ya]
            if not propiedades:
                sh.update_cell(fila_existente, col["CHAT_COMPLETO"], _formatear_chat_para_vendedor(phone_cliente))
                return {"creado": True, "folio_crm": registro_existente.get("FOLIO"), "vendedor": registro_existente.get("VENDEDOR"),
                        "actualizado": False, "sin_novedad": True, "notificacion_enviada": False}
            nuevas_propiedades = "; ".join(f"{p.get('codigo_eb','')}|{p.get('liga','')}" for p in propiedades)
            combinado = (propiedades_actuales + "; " + nuevas_propiedades).strip("; ")
            sh.update_cell(fila_existente, col["PROPIEDADES"], combinado)
            sh.update_cell(fila_existente, col["ULTIMA_ACCION"], hora_gdl())
            sh.update_cell(fila_existente, col["CHAT_COMPLETO"],
                           _formatear_chat_para_vendedor(phone_cliente))
            vendedor_phone = registro_existente.get("VENDEDOR_PHONE")
            vendedor_nombre = registro_existente.get("VENDEDOR")
            lista_texto = "\n".join(
                f"• {p.get('titulo','(sin título)')} — {p.get('codigo_eb','')} — {p.get('liga','')}"
                for p in propiedades)
            ok_msg = notificar_interno(
                vendedor_phone,
                f"➕ MÁS PROPIEDADES DE INTERÉS — {registro_existente.get('FOLIO')}\n\n"
                f"El cliente {nombre_cliente} también quiere ver:\n{lista_texto}",
                resumen_para_plantilla=(f"Cliente: {nombre_cliente} | WA: {phone_cliente} | "
                    f"Ficha: {_resumen_propiedades_para_plantilla(propiedades)} | "
                    f"Folio: {registro_existente.get('FOLIO')}"))
            for p in propiedades:
                if p.get("liga"):
                    try:
                        enviar_ficha_liga(vendedor_phone, p["liga"])
                    except Exception:
                        pass
            # Antes esta rama (la que toma iniciar_recorrido_crm cuando el
            # cliente confirma visita DESPUÉS de la asignación automática)
            # nunca avisaba a Javier de forma explícita -- solo la rama de
            # creación nueva lo hacía. Se pareja el comportamiento aquí.
            if JAVIER_PERSONAL:
                estado_notif = ("Ya se le avisó al vendedor." if ok_msg else
                                "⚠️ El aviso normal al vendedor falló, pero se mandó por "
                                "plantilla de respaldo si esa también estaba disponible.")
                notificar_interno(
                    JAVIER_PERSONAL,
                    f"➕ CLIENTE CONFIRMÓ VISITA — {registro_existente.get('FOLIO')}\n\n"
                    f"Cliente: {nombre_cliente} ({phone_cliente})\n"
                    f"Vendedor: {vendedor_nombre}\n"
                    f"Propiedades:\n{lista_texto}\n\n{estado_notif}",
                    resumen_para_plantilla=(f"Cliente: {nombre_cliente} | WA: {phone_cliente} | "
                        f"Vendedor: {vendedor_nombre} | "
                        f"Ficha: {_resumen_propiedades_para_plantilla(propiedades)} | "
                        f"Folio: {registro_existente.get('FOLIO')}"))
            return {"creado": True, "folio_crm": registro_existente.get("FOLIO"),
                    "vendedor": vendedor_nombre, "actualizado": True,
                    "notificacion_enviada": bool(ok_msg)}

        m = memoria_leer(phone_cliente)
        vendedor_phone_previo = m.get("VENDEDOR_ASIGNADO_PHONE")
        vendedor_nombre_previo = m.get("VENDEDOR_ASIGNADO")
        # Si el cliente dijo que ya conoce a un coach específico, se respeta
        # eso por encima de cualquier otra cosa (incluso si ya tenía uno
        # distinto asignado de antes) -- pidió a esa persona, se le da.
        preferido = next((v for v in VENDEDORES if vendedor_preferido and v["nombre"].lower() == vendedor_preferido.strip().lower()), None)
        _asignacion_nueva = False
        if preferido:
            vendedor = preferido
            memoria_guardar(phone_cliente, VENDEDOR_ASIGNADO=vendedor["nombre"], VENDEDOR_ASIGNADO_PHONE=vendedor["phone"])
        elif vendedor_phone_previo and vendedor_nombre_previo:
            vendedor = {"nombre": vendedor_nombre_previo, "phone": vendedor_phone_previo}
        else:
            # No debería pasar (registrar_lead ya asigna a todo contacto),
            # pero si por alguna razón no hay uno guardado, se asigna aquí
            # como respaldo en vez de fallar.
            _asignacion_nueva = True
            vendedor = (_vendedor_por_preferencias(_contexto_de_propiedades(propiedades))
                        if os.environ.get("REPARTO_PREFERENCIAS", "1") != "0" else _siguiente_vendedor())
            memoria_guardar(phone_cliente, VENDEDOR_ASIGNADO=vendedor["nombre"],
                            VENDEDOR_ASIGNADO_PHONE=vendedor["phone"])
        _ctx_v = {}
        try:
            _ctx_v = _contexto_de_propiedades(propiedades)
        except Exception:
            pass
        _es_javier = _ultimos10(vendedor.get("phone", "")) == _ultimos10(JAVIER_PHONE)
        if not preferido and _alto_valor_zmg(_ctx_v) and not _es_javier:
            print(f"[MAX-REPARTO] {_ctx_v.get('clave')} alto valor ZMG: pasa de {vendedor.get('nombre')} a Javier", flush=True)
            vendedor = VENDEDORES[0]
            _es_javier = True
            memoria_guardar(phone_cliente, VENDEDOR_ASIGNADO=vendedor["nombre"], VENDEDOR_ASIGNADO_PHONE=vendedor["phone"])
        # dic-2026 — TERRITORIOS: un cliente de Tepic, Nayarit va DIRECTO a la coach de Tepic (sin turnos ni
        # cascada, a cualquier hora); Javier queda informado con copia.
        _terr_v = ""
        if not preferido:
            try:
                _terr_v = _territorio_de(_ctx_v.get("municipio"), busca, m.get("ZONA"), m.get("INTERES"),
                                         " ".join(f"{p.get('titulo') or ''} {p.get('liga') or ''} {p.get('municipio') or ''}"
                                                  for p in (propiedades or [])))
            except Exception:
                _terr_v = ""
        if _terr_v:
            vendedor = COACHES_TERRITORIO[_terr_v]
            _es_javier, _asignacion_nueva = False, False
            memoria_guardar(phone_cliente, VENDEDOR_ASIGNADO=vendedor["nombre"], VENDEDOR_ASIGNADO_PHONE=vendedor["phone"])
            print(f"[MAX-TERRITORIO] {phone_cliente}: cliente de {_terr_v} → {vendedor['nombre']}", flush=True)
        _etiqueta_v = ""
        if _es_javier and not preferido:
            _etiqueta_v = ("⭐ CLIENTE ALTO VALOR ZMG (venta > $3.5 M o renta > $30 mil): es tuyo, JMS.\n" if _alto_valor_zmg(_ctx_v)
                           else "🔵 PRIORIDAD BAJA: ningún coach lo cubre ahora (horario, zona o montos); queda contigo, JMS.\n")
        # 30-nov-2026 — reparto «tipo Uber» (cascada_coaches.py): si el cliente no es de alto valor ni pidió
        # a un coach, en horario hábil se le OFRECE a los coaches uno por uno; fuera de horario queda con
        # Javier y al cliente se le avisa que un coach lo atiende en horario hábil.
        # 1-dic-2026: aplica a TODO cliente nuevo (no solo a los que el reparto viejo dejaba con Javier);
        # el 30-nov el reparto por turnos seguía asignando directo a un coach y la cascada nunca corría.
        _usa_cascada = ((_es_javier or _asignacion_nueva) and not preferido and not _alto_valor_zmg(_ctx_v)
                        and os.environ.get("CASCADA_COACHES", "1") != "0" and "_cascada" in globals())
        if _usa_cascada and not _es_javier:
            vendedor = VENDEDORES[0]
            _es_javier = True
            memoria_guardar(phone_cliente, VENDEDOR_ASIGNADO=vendedor["nombre"], VENDEDOR_ASIGNADO_PHONE=vendedor["phone"])
        if _usa_cascada and not _cascada.en_horario():
            _usa_cascada = False
            _etiqueta_v = f"🌙 FUERA DE HORARIO ({_cascada.H_INI}-{_cascada.H_FIN}): queda contigo, JMS. Al cliente ya le avisé que lo atiende un coach en horario hábil.\n"
            try:
                if not memoria_leer(phone_cliente).get("AVISO_FUERA_HORARIO") == hora_gdl()[:10]:
                    wati_send_text(phone_cliente, f"Gracias, {(nombre_cliente or '').split()[0] if nombre_cliente else ''} 🙌 Ya quedó registrado. "
                                   f"Un coach de Acierta Max te contacta en horario hábil (de {_cascada.H_INI} a {_cascada.H_FIN}). "
                                   "Mientras tanto, aquí sigo para lo que necesites.")
                    memoria_guardar(phone_cliente, AVISO_FUERA_HORARIO=hora_gdl()[:10])
            except Exception:
                pass
        if _terr_v:
            _etiqueta_v = f"📍 CLIENTE DE {_terr_v.upper()}: es tuyo, {vendedor['nombre'].split()[0]}. Javier recibe copia.\n"
        n = len(sh.get_all_values())
        folio_crm = f"CRM-{n:04d}"
        ahora = time.time()
        proximo = ahora + (3 * 3600)  # primer check-in: 3 horas

        lista_texto = "\n".join(
            f"• {p.get('titulo','(sin título)')} — {p.get('codigo_eb','')} — {p.get('liga','')}"
            for p in propiedades
        )
        codigos = ", ".join(p.get("codigo_eb", "") for p in propiedades if p.get("codigo_eb"))

        # EXPEDIENTE DIGITAL: crea (o reutiliza) la carpeta definitiva del
        # cliente, y si ya había una identificación guardada en la carpeta
        # temporal por teléfono, la reubica aquí.
        carpeta_url = ""
        try:
            carpeta_id, carpeta_url = _drive_carpeta_cliente(folio_crm, nombre_cliente)
            m = memoria_leer(phone_cliente)
            doc_url_previo = m.get("ULTIMO_DOCUMENTO_URL", "")
            if doc_url_previo:
                file_id = _drive_extraer_file_id(doc_url_previo)
                if file_id:
                    _drive_mover_archivo(file_id, carpeta_id)
        except Exception as e:
            print(f"[MAX-EXPEDIENTE] Error preparando carpeta de {nombre_cliente}: {e}", flush=True)

        sh.append_row([
            folio_crm, "Atencion", phone_cliente, nombre_cliente,
            vendedor["nombre"], vendedor["phone"],
            "; ".join(f"{p.get('codigo_eb','')}|{p.get('liga','')}" for p in propiedades),
            "Pendiente", "Pendiente", "", "", operacion, "", "No",
            hora_gdl(), hora_gdl(), str(proximo),
            "No", "", "No",  # VISITA_ACTIVA, ULTIMA_UBICACION_TS, ALERTA_ENVIADA
            carpeta_url, "0", _formatear_chat_para_vendedor(phone_cliente),
            "No", "",  # ESCALADO_A_JAVIER, ULTIMA_RESPUESTA_VENDEDOR
        ])

        if _usa_cascada and _cascada.iniciar(folio_crm, phone_cliente, nombre_cliente, propiedades, operacion=operacion,
                                             carpeta_url=carpeta_url, busca=busca, perfil_web=perfil_web):
            if propiedades and not perfil_web:
                threading.Thread(target=_propuesta_automatica, args=(phone_cliente, nombre_cliente, propiedades, vendedor, folio_crm),
                                 daemon=True).start()
            return {"creado": True, "folio_crm": folio_crm, "vendedor": "Por asignar (ofreciéndolo a los coaches)",
                    "vendedor_phone": "", "carpeta_cliente": carpeta_url, "notificacion_enviada": True}
        if _terr_v:
            try:
                notificar_interno(JAVIER_PHONE, f"📍 TEPIC · {nombre_cliente or 'Cliente'} ({folio_crm}) se envió directo a "
                                  f"{vendedor['nombre']}. Te queda copia de todo lo que MAX le mande.",
                                  resumen_para_plantilla=f"Tepic: {nombre_cliente or 'Cliente'} ({folio_crm}) enviado a {vendedor['nombre']}")
            except Exception:
                pass
        return crm_notificar_vendedor(folio_crm, phone_cliente, nombre_cliente, propiedades, vendedor, carpeta_url=carpeta_url,
                                      busca=busca, perfil_web=perfil_web, etiqueta=_etiqueta_v)
    except Exception as e:
        return {"creado": False, "motivo": str(e)[:200]}


def crm_notificar_vendedor(folio_crm, phone_cliente, nombre_cliente, propiedades, vendedor, carpeta_url="", busca="",
                           perfil_web=None, etiqueta=""):
    """Aviso completo al coach dueño del cliente (datos, originador, fichas) y consulta al originador.
    Separado de crm_crear_registro para que la cascada de coaches lo use cuando alguien toma al cliente."""
    _etiqueta_v = etiqueta
    try:
        lista_texto = "\n".join(
            f"• {p.get('titulo','(sin título)')} — {p.get('codigo_eb','')} — {p.get('liga','')}"
            for p in propiedades
        )
        codigos = ", ".join(p.get("codigo_eb", "") for p in propiedades if p.get("codigo_eb"))
        _orig_txt = ""
        try:
            _orig_txt = _texto_originadores([p.get("codigo_eb", "") for p in propiedades], coach=vendedor.get("nombre", ""),
                                            titulos={(p.get("codigo_eb") or "").upper(): p.get("titulo", "") for p in propiedades})
        except Exception as e:
            print(f"[MAX-ORIG] No se pudo armar el bloque de originadores: {e}", flush=True)
        msg = (
            (f"🟢 LEAD INICIAL — {folio_crm}\n\n" if busca else f"🆕 NUEVO CLIENTE ASIGNADO — {folio_crm}\n\n")
            + _etiqueta_v
            + f"Cliente: {nombre_cliente} ({phone_cliente})\n"
            + (f"🎯 Busca: {busca}\n\n" if busca else "")
            + (f"Le interesan estas propiedades:\n{lista_texto}\n\n" if propiedades else "")
            + ((("🤖 MAX le está pidiendo los datos de su propiedad (colonia, m², recámaras, estado y cuándo quiere vender o rentar) para su OPINIÓN DE VALOR gratis en 48 h. Es una posible EXCLUSIVA.\n"
                if "PROPIETARIO" in busca else
                "🤖 MAX ya le respondió y lo sigue calificando (presupuesto, zona, crédito, tiempos). Te aviso en cuanto quiera visitar.\n")
                + "👉 *Llámalo en la próxima hora*" + ("" if asesores_disponibles() else " (a partir de las 9:00)")
                + ". Si no contesta: mándale un mensaje de texto y una nota de voz por WhatsApp, y vuelve a llamar por la tarde. "
                + "El primer contacto humano rápido es el que cierra.\n"
                + "💬 Cuéntame cómo te fue con tus palabras; si tienes dudas (originador, oferta, documentos, crédito), pregúntame.\n\n") if busca else "")
            + "📋 Por favor:\n"
            + (f"1. *Contacta HOY al originador* (sin él no hay visita):\n{_orig_txt}\n"
               f"   📞 Si prefieres llamar: «Soy {vendedor.get('nombre', '')} de Acierta Max; tengo un cliente para tu propiedad. ¿Sigue disponible? "
               f"¿Compartes comisión y cuánto? ¿Cuándo la podemos ver?»\n   Cuando te conteste, dime «originador sí».\n" if _orig_txt else (f"1. Busca estas claves en tu EasyBroker para identificar al originador: {codigos}\n" if codigos else "1. Revisa el chat completo que te mando abajo.\n"))
            + ("2. Llama al propietario para agendar la visita de valuación.\n" if "PROPIETARIO" in busca else "2. Contacta al cliente para agendar visita.\n")
            + ("3. Contacta al originador de cada propiedad para confirmar disponibilidad.\n\n" if codigos else "\n")
            + (f"📁 Expediente del cliente (identificación y documentos): {carpeta_url}\n\n" if carpeta_url else "")
            + f"En 3 horas te voy a preguntar cómo vas. Cualquier duda, contesta aquí mismo.\n\n"
            + f"👇 Te mando el chat completo actualizado en el siguiente mensaje."
        )
        if perfil_web:
            msg = _msg_vendedor_web(folio_crm, nombre_cliente, phone_cliente, perfil_web, carpeta_url)
        for p in propiedades:
            if p.get("liga"):
                try:
                    enviar_ficha_liga(vendedor["phone"], p["liga"])
                except Exception:
                    pass
        resumen_pl = (f"Cliente: {nombre_cliente} | WA: {phone_cliente} | "
                      f"Web: {(perfil_web or {}).get('resumen', '')[:140]} | Folio: {folio_crm}"
                      if perfil_web else
                      f"Cliente: {nombre_cliente} | WA: {phone_cliente} | "
                      f"Ficha: {_resumen_propiedades_para_plantilla(propiedades)} | Folio: {folio_crm}")
        ok_msg = notificar_interno(vendedor["phone"], msg, resumen_para_plantilla=resumen_pl)
        chat_completo = _formatear_chat_para_vendedor(phone_cliente)
        # El chat completo NO cabe en la plantilla de una sola variable --
        # si el mensaje normal ya falló, no tiene caso reintentarlo con la
        # plantilla (el contenido no encaja). Se manda tal cual, sabiendo
        # que puede no llegar si el ticket sigue cerrado.
        # Un lead web todavía no tiene chat: no se manda un "chat completo" vacío.
        _un_msg = os.environ.get("COACH_UN_MENSAJE", "1") != "0" and _ultimos10(vendedor["phone"]) != _ultimos10(JAVIER_PHONE)
        ok_chat = True if (perfil_web or _un_msg) else wati_send_text(vendedor["phone"], f"💬 CHAT COMPLETO — {folio_crm}\n\n{chat_completo}")
        if not (ok_msg and ok_chat):
            print(f"[MAX-CRM-ALERTA] Envío a {vendedor['nombre']} ({vendedor['phone']}) "
                  f"falló (ok_msg={ok_msg}, ok_chat={ok_chat}).", flush=True)
            if JAVIER_PERSONAL:
                notificar_interno(
                    JAVIER_PERSONAL,
                    f"⚠️ No se pudo notificar a {vendedor['nombre']} sobre {folio_crm} "
                    f"(cliente {nombre_cliente}, {phone_cliente}). Probablemente {vendedor['nombre']} "
                    f"no tiene una conversación reciente abierta con el número de WhatsApp de "
                    f"Acierta Max -- contáctalo tú directamente para avisarle.",
                    resumen_para_plantilla=(f"⚠️ No se notificó a {vendedor['nombre']} | "
                        f"Cliente: {nombre_cliente} | WA: {phone_cliente} | "
                        f"{('Web: ' + perfil_web.get('resumen', '')[:120]) if perfil_web else 'Ficha: ' + _resumen_propiedades_para_plantilla(propiedades)} | "
                        f"Folio: {folio_crm}"))
        if propiedades and not perfil_web:
            threading.Thread(target=_propuesta_automatica, args=(phone_cliente, nombre_cliente, propiedades, vendedor, folio_crm),
                             daemon=True).start()
            threading.Thread(target=_consultar_originador, args=(phone_cliente, nombre_cliente, propiedades, vendedor, folio_crm),
                             daemon=True).start()
        return {"creado": True, "folio_crm": folio_crm, "vendedor": vendedor["nombre"],
                "vendedor_phone": vendedor["phone"],
                "carpeta_cliente": carpeta_url, "notificacion_enviada": bool(ok_msg and ok_chat)}
    except Exception as e:
        return {"creado": False, "motivo": str(e)[:200]}

def crm_registrar_ubicacion(vendedor_phone, lat, lon):
    """Registra un ping de ubicación de un vendedor en visita activa:
    actualiza el reloj de 'última ubicación' (para que no se dispare una
    alerta falsa) y deja el punto en el log de Seguridad Vendedores.
    Si por alguna razón tiene más de un expediente con visita activa a
    la vez, actualiza todos -- su ubicación física real es una sola, así
    que aplica a cualquier expediente que la esté esperando."""
    _, _, activos = _crm_buscar_por_vendedor_pendiente(vendedor_phone)
    activos_en_visita = [(fn, f) for fn, f in activos if f.get("VISITA_ACTIVA") == "Si"]
    if not activos_en_visita:
        return False  # no hay visita activa registrada para este número
    sh = _crm_sheet()
    col = {h: i + 1 for i, h in enumerate(CRM_COLUMNAS)}
    for fila_num, registro in activos_en_visita:
        sh.update_cell(fila_num, col["ULTIMA_UBICACION_TS"], str(time.time()))
        sh.update_cell(fila_num, col["ALERTA_ENVIADA"], "")
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            json.loads(GOOGLE_CREDS_JSON),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        libro = gspread.authorize(creds).open_by_key(SHEET_ID)
        try:
            sh_seg = libro.worksheet(SEGURIDAD_HOJA)
        except Exception:
            sh_seg = libro.add_worksheet(title=SEGURIDAD_HOJA, rows=5000, cols=len(SEGURIDAD_COLUMNAS))
            sh_seg.append_row(SEGURIDAD_COLUMNAS)
        for _, registro in activos_en_visita:
            sh_seg.append_row([registro.get("FOLIO"), registro.get("VENDEDOR"),
                               vendedor_phone, hora_gdl(), lat, lon])
    except Exception as e:
        print(f"[MAX-SEGURIDAD] Error guardando log de ubicación: {e}", flush=True)
    return True


def _crm_revisar_seguridad_visitas():
    """Corre con más frecuencia que el resto del CRM (cada 15 min, no cada
    hora) porque un retraso largo en detectar 'el vendedor dejó de mandar
    ubicación' no es aceptable tratándose de seguridad personal.
    IMPORTANTE: la alerta se REPITE cada ~20 min mientras siga sin
    ubicación -- no basta con avisar una sola vez y quedarse callado si
    el vendedor sigue sin responder, eso sería justo el peor momento
    para que el sistema se quede en silencio."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return
    headers = valores[0]
    col = {h: i + 1 for i, h in enumerate(headers)}
    ahora = time.time()
    for idx in range(1, len(valores)):
        fila = _crm_fila_a_dict(headers, valores[idx])
        if fila.get("VISITA_ACTIVA") != "Si":
            continue
        try:
            ultima = float(fila.get("ULTIMA_UBICACION_TS") or 0)
        except ValueError:
            continue
        try:
            ultima_alerta = float(fila.get("ALERTA_ENVIADA") or 0)
        except ValueError:
            ultima_alerta = 0
        minutos_sin_ubicacion = (ahora - ultima) / 60
        minutos_desde_alerta = (ahora - ultima_alerta) / 60 if ultima_alerta else 999
        ya_hubo_alerta_antes = ultima_alerta > 0
        if minutos_sin_ubicacion >= MINUTOS_TOLERANCIA_ALERTA and minutos_desde_alerta >= 20:
            vendedor = fila.get("VENDEDOR")
            vendedor_phone = fila.get("VENDEDOR_PHONE")
            folio = fila.get("FOLIO")
            notificar_interno(
                vendedor_phone,
                f"📍 No he recibido tu ubicación en más de {MINUTOS_TOLERANCIA_ALERTA} min "
                f"({folio}). ¿Todo bien? Mándamela en cuanto puedas.",
                resumen_para_plantilla=(f"📍 Sin ubicación hace {int(minutos_sin_ubicacion)} min | "
                    f"Folio: {folio} | Confirma que todo está bien"),
                template_name="seguimiento_lead")
            if JAVIER_PERSONAL:
                if ya_hubo_alerta_antes:
                    notificar_interno(
                        JAVIER_PERSONAL,
                        f"🚨 SIGUE SIN RESPONDER: {vendedor} lleva {int(minutos_sin_ubicacion)} min "
                        f"sin mandar ubicación ({folio}) — ya se le insistió antes y sigue sin "
                        f"contestar. Por favor contáctalo directamente o considera medidas adicionales.",
                        resumen_para_plantilla=(f"🚨 SIGUE SIN RESPONDER — {vendedor} sin ubicación "
                            f"{int(minutos_sin_ubicacion)} min | Folio: {folio} | Contáctalo ya"),
                        template_name="seguimiento_lead")
                else:
                    notificar_interno(
                        JAVIER_PERSONAL,
                        f"⚠️ ALERTA DE SEGURIDAD: {vendedor} no ha mandado ubicación en más de "
                        f"{MINUTOS_TOLERANCIA_ALERTA} min durante una visita activa ({folio}). "
                        f"Se le pidió confirmar. Por favor da seguimiento directo.",
                        resumen_para_plantilla=(f"⚠️ ALERTA DE SEGURIDAD — {vendedor} sin ubicación "
                            f"{int(minutos_sin_ubicacion)} min | Folio: {folio}"),
                        template_name="seguimiento_lead")
            sh.update_cell(idx + 1, col["ALERTA_ENVIADA"], str(ahora))


def _crm_buscar_por_vendedor_pendiente(vendedor_phone, texto=""):
    """Busca a qué expediente aplica la respuesta de este vendedor.
    Si tiene un solo expediente activo, es ese. Si tiene varios y
    mencionó el folio (ej. 'CRM-0007'), usa ese. Si tiene varios y NO
    especificó folio, regresa ambiguo (fila_num=None) junto con la
    lista completa de candidatos, para que quien llame le pida que
    aclare -- adivinar aquí podría aplicar la respuesta al cliente
    equivocado."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return None, None, []
    headers = valores[0]
    activos = []
    for idx in range(len(valores) - 1, 0, -1):  # más reciente primero
        fila = _crm_fila_a_dict(headers, valores[idx])
        if _ultimos10(fila.get("VENDEDOR_PHONE") or "") == _ultimos10(vendedor_phone or "") and fila.get("CONCLUIDO") != "Si":
            activos.append((idx + 1, fila))
    if not activos:
        return None, None, []
    m = re.search(r"CRM-\d{4}", (texto or "").upper())
    if m:
        for fila_num, fila in activos:
            if fila.get("FOLIO") == m.group(0):
                return fila_num, fila, activos
    if len(activos) == 1:
        return activos[0][0], activos[0][1], activos
    return None, None, activos  # ambiguo: 2+ activos, sin folio especificado


# ------------------------------------------------------------------
# CHECKLIST DE VISITA -- pedido por Javier (2026-09-29): al terminar una
# visita, el coach reporta primero al ORIGINADOR (quien tiene la
# propiedad en exclusiva) y luego perfila al CLIENTE. Es un parser
# determinístico (como el resto del CRM): la secuencia de pasos vive
# aquí, en datos, no repartida en ifs sueltos.
#
# Cada paso: (id, campo_crm, pregunta, tipo)
#   tipo "texto"  -> se guarda tal cual (recortado a 300 caracteres)
#   tipo "sinoDudosa" -> normaliza a "Si" / "No" / "Dudosa"
#   tipo "sino"   -> normaliza a "Si" / "No"
#   tipo "interes" -> normaliza a "Autentico" / "Dudoso" / "Perdida de tiempo"
# ------------------------------------------------------------------
CHECKLIST_VISITA_COMUN_1 = [
    ("originador_nombre", "ORIGINADOR_NOMBRE", "1️⃣ Vamos con el checklist de la visita. Empecemos con el *originador* "
        "(quien tiene la propiedad en exclusiva). ¿Cuál es su nombre?", "texto"),
    ("originador_tel", "ORIGINADOR_TEL", "2️⃣ ¿Su teléfono o WhatsApp?", "texto"),
    ("originador_comision", "ORIGINADOR_COMISION", "3️⃣ ¿Qué comisión acordaron compartir con él? (ej. 50/50, o el % que sea)", "texto"),
    ("originador_puntual", "ORIGINADOR_PUNTUAL", "4️⃣ ¿Llegó a tiempo el originador a la visita? (Sí/No)", "sino"),
    ("originador_info_ok", "ORIGINADOR_INFO_OK", "5️⃣ ¿Ofreció bien la información de la propiedad? (Sí/No)", "sino"),
    ("originador_ficha_ok", "ORIGINADOR_FICHA_OK", "6️⃣ ¿La propiedad es tal cual la información de la ficha? (Sí/No)", "sino"),
    ("originador_extranos", "ORIGINADOR_EXTRANOS", "7️⃣ ¿Encontraste algo extraño? Descríbelo, o escribe \"ninguno\".", "texto"),
]
# El paso 8 cambia de pregunta según VENTA/RENTA (se arma en tiempo real).
CHECKLIST_VISITA_OBLIGADO = ("cliente_obligado", "CLIENTE_OBLIGADO_SOLIDARIO",
    "9️⃣ ¿Tiene obligado solidario? (Sí/No/Pendiente)", "sinoPendiente")
CHECKLIST_VISITA_COMUN_2 = [
    ("cliente_interes", "CLIENTE_INTERES",
        "🔟 En tu opinión, ¿el interés del cliente es auténtico, o sientes que te está "
        "haciendo perder el tiempo? (Auténtico/Dudoso/Pérdida de tiempo)", "interes"),
    ("recorrido", "VISITA_RESULTADO", "Cuéntame el recorrido completo de la visita (notas libres).", "texto"),
    ("acuerdos", "VISITA_ACUERDOS", "Por último, ¿qué acuerdos quedaron con el cliente?", "texto"),
]

def _checklist_visita_pasos(operacion):
    """Arma la secuencia completa de pasos según la operación del expediente."""
    op = (operacion or "").strip().lower()
    paso8 = ("cliente_capacidad", "CLIENTE_CAPACIDAD",
        "8️⃣ Ahora del cliente: ¿confirmaste que tiene capacidad de pago mensual? (Sí/No/Dudosa)"
        if "renta" in op else
        "8️⃣ Ahora del cliente: ¿confirmaste que tiene capacidad de compra? (Sí/No/Dudosa)", "sinoDudosa")
    pasos = list(CHECKLIST_VISITA_COMUN_1) + [paso8]
    if "renta" in op:
        pasos.append(CHECKLIST_VISITA_OBLIGADO)
    pasos += CHECKLIST_VISITA_COMUN_2
    return pasos

def _normalizar_checklist(texto, tipo):
    t = (texto or "").strip().lower()
    if tipo == "sino":
        if any(p in t for p in ("si", "sí", "yes", "ok", "claro")): return "Si"
        if "no" in t.split(): return "No"
        return None
    if tipo == "sinoDudosa":
        if "dud" in t: return "Dudosa"
        if any(p in t for p in ("si", "sí", "yes", "ok")): return "Si"
        if t.split() and t.split()[0] == "no": return "No"
        return None
    if tipo == "sinoPendiente":
        if "pendiente" in t or "dud" in t: return "Pendiente"
        if any(p in t for p in ("si", "sí", "yes", "ok")): return "Si"
        if t.split() and t.split()[0] == "no": return "No"
        return None
    if tipo == "interes":
        if "aut" in t: return "Autentico"
        if "perd" in t or "tiempo" in t: return "Perdida de tiempo"
        if "dud" in t: return "Dudoso"
        return None
    return texto.strip()[:300]  # "texto"

def iniciar_checklist_visita(vendedor_phone, folio, operacion):
    pasos = _checklist_visita_pasos(operacion)
    memoria_guardar(vendedor_phone, VISITA_CHECKLIST_FOLIO=folio, VISITA_CHECKLIST_PASO=pasos[0][0])
    wati_send_text(vendedor_phone, pasos[0][2])

def _checklist_visita_procesar(vendedor_phone, texto):
    """Si este vendedor tiene un checklist de visita en curso, procesa la
    respuesta como la siguiente pregunta de la secuencia. Regresa False
    si no había checklist activo (para que el llamador siga de largo)."""
    m = memoria_leer(vendedor_phone)
    paso_actual = m.get("VISITA_CHECKLIST_PASO", "")
    folio = m.get("VISITA_CHECKLIST_FOLIO", "")
    if not paso_actual or not folio:
        return False

    fila_num, registro, _ = _crm_buscar_por_vendedor_pendiente(vendedor_phone, folio)
    if not registro or registro.get("FOLIO") != folio:
        # El expediente ya no está activo (se concluyó por otra vía) -- se limpia el estado
        memoria_guardar(vendedor_phone, VISITA_CHECKLIST_FOLIO="", VISITA_CHECKLIST_PASO="")
        return False

    pasos = _checklist_visita_pasos(registro.get("OPERACION"))
    idx = next((i for i, p in enumerate(pasos) if p[0] == paso_actual), None)
    if idx is None:
        memoria_guardar(vendedor_phone, VISITA_CHECKLIST_FOLIO="", VISITA_CHECKLIST_PASO="")
        return False

    _id, campo, _pregunta, tipo = pasos[idx]
    valor = _normalizar_checklist(texto, tipo)
    if valor is None:
        reintento = ("Contéstame Sí, No o Dudosa 🙂" if tipo == "sinoDudosa"
                     else "Contéstame Sí, No o Pendiente 🙂" if tipo == "sinoPendiente"
                     else "Contéstame Sí o No 🙂" if tipo == "sino"
                     else "Contéstame Auténtico, Dudoso, o \"pérdida de tiempo\" 🙂")
        wati_send_text(vendedor_phone, reintento)
        return True

    memoria_guardar(vendedor_phone, **{f"VISITA_TMP_{campo}": valor})

    if idx + 1 < len(pasos):
        siguiente = pasos[idx + 1]
        memoria_guardar(vendedor_phone, VISITA_CHECKLIST_PASO=siguiente[0])
        wati_send_text(vendedor_phone, siguiente[2])
        return True

    # Último paso: se guardan TODOS los campos temporales en el CRM de una vez.
    sh = _crm_sheet()
    col = {h: i + 1 for i, h in enumerate(CRM_COLUMNAS)}
    m_final = memoria_leer(vendedor_phone)
    for _id2, campo2, _p2, _t2 in pasos:
        val = m_final.get(f"VISITA_TMP_{campo2}")
        if val is not None:
            sh.update_cell(fila_num, col[campo2], val)
    sh.update_cell(fila_num, col["FASE"], "Deseo")
    sh.update_cell(fila_num, col["ULTIMA_ACCION"], hora_gdl())

    limpiar = {f"VISITA_TMP_{c}": "" for _i, c, _p, _t in pasos}
    limpiar.update(VISITA_CHECKLIST_FOLIO="", VISITA_CHECKLIST_PASO="")
    memoria_guardar(vendedor_phone, **limpiar)

    op = (registro.get("OPERACION") or "").lower()
    doc_msg = ("Para avanzar con la renta, pídele al cliente: identificación oficial, "
               "comprobante de ingresos (3-4x la renta), aval con propiedad en Jalisco, "
               "y referencias." if "renta" in op else
               "Para avanzar con la compra, pídele al cliente: identificación oficial, "
               "comprobante de ingresos, y si es crédito, precalificación bancaria o "
               "Infonavit vigente.")
    interes_val = m_final.get("VISITA_TMP_CLIENTE_INTERES", "")
    aviso_interes = ("\n\n⚠️ Marcaste el interés como \"pérdida de tiempo\" -- avísame si prefieres "
                      "que lo concluyamos en vez de seguir invirtiendo tiempo en este cliente."
                      if interes_val == "Perdida de tiempo" else "")
    wati_send_text(vendedor_phone, f"Checklist completo, gracias 🙌. {doc_msg}{aviso_interes}")
    return True


# ------------------------------------------------------------------
# REPORTE DEL DÍA -- pedido por Javier (2026-09-29): en un día sin
# visita, el coach reporta redes sociales, networking, y seguimiento
# a cada cliente abierto que tenga. Se guarda para consulta; NO se le
# reenvía a Javier a diario (él solo pidió el reporte de los LUNES).
# ------------------------------------------------------------------
ACTIVIDAD_HOJA = "Actividad Diaria"
ACTIVIDAD_COLUMNAS = ["FECHA", "VENDEDOR_PHONE", "TIPO", "FOLIO", "DETALLE"]

def _actividad_sheet():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    libro = gspread.authorize(creds).open_by_key(SHEET_ID)
    try:
        return libro.worksheet(ACTIVIDAD_HOJA)
    except Exception:
        sh = libro.add_worksheet(title=ACTIVIDAD_HOJA, rows=3000, cols=len(ACTIVIDAD_COLUMNAS))
        sh.append_row(ACTIVIDAD_COLUMNAS)
        return sh

def _clientes_abiertos_de(vendedor_phone):
    """Ficha resumida de cada expediente activo (no concluido) de este
    vendedor: folio, nombre, fase del funnel y teléfono de contacto."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return []
    headers = valores[0]
    out = []
    for idx in range(1, len(valores)):
        fila = _crm_fila_a_dict(headers, valores[idx])
        if _ultimos10(fila.get("VENDEDOR_PHONE") or "") == _ultimos10(vendedor_phone or "") and fila.get("CONCLUIDO") != "Si":
            out.append({"folio": fila.get("FOLIO"), "nombre": fila.get("NOMBRE_CLIENTE") or "cliente",
                        "fase": fila.get("FASE") or "Atencion", "telefono": fila.get("TELEFONO_CLIENTE") or "sin registrar"})
    return out

# Antes exigía que el mensaje dijera SOLO "Reporte del día"; si traía algo más
# ("Reporte del día. Los atendió Ubaldo") no se reconocía y MAX lo contestaba
# como si fuera un cliente. Ahora basta con que EMPIECE así.
_REPORTE_DIA_TRIGGER = re.compile(r"^\s*(mi\s+)?reporte\s+(del?\s+)?d[ií]a\b", re.IGNORECASE)

def _reporte_dia_manejar(vendedor_phone, texto):
    """Reporte del día: primero un mensaje por cada cliente abierto (con
    su funnel y teléfono a la vista, para que el coach conteste con
    contexto), y al final redes sociales y networking. Regresa False si
    no aplica (ni es el disparador, ni hay uno en curso)."""
    m = memoria_leer(vendedor_phone)
    paso = m.get("REPORTE_DIA_PASO", "")

    if not paso:
        if not _REPORTE_DIA_TRIGGER.match(texto or ""):
            return False
        pendientes = [c["folio"] for c in _clientes_abiertos_de(vendedor_phone)]
        wati_send_text(vendedor_phone, "📋 Reporte del día")
        return _reporte_dia_siguiente_cliente(vendedor_phone, pendientes)

    def _guardar(tipo, folio, detalle):
        try:
            _actividad_sheet().append_row([hora_gdl(), vendedor_phone, tipo, folio, (detalle or "").strip()[:500]])
        except Exception as e:
            print(f"[MAX-REPORTE-DIA] Error guardando actividad: {e}", flush=True)

    if paso == "cliente":
        folio_actual = m.get("REPORTE_DIA_ACTUAL", "")
        _guardar("cliente", folio_actual, texto)
        pendientes = [f for f in m.get("REPORTE_DIA_PENDIENTES", "").split(",") if f]
        return _reporte_dia_siguiente_cliente(vendedor_phone, pendientes)

    if paso == "redes":
        _guardar("redes", "", texto)
        memoria_guardar(vendedor_phone, REPORTE_DIA_PASO="networking")
        wati_send_text(vendedor_phone,
            "Y de publicidad, ¿hiciste networking o investigaste alguna oportunidad? Cuéntame (o escribe \"no\").")
        return True

    if paso == "networking":
        _guardar("networking", "", texto)
        memoria_guardar(vendedor_phone, REPORTE_DIA_PASO="", REPORTE_DIA_PENDIENTES="", REPORTE_DIA_ACTUAL="")
        wati_send_text(vendedor_phone, "Reporte del día guardado, gracias 🙌")
        return True

    return False

def _reporte_dia_siguiente_cliente(vendedor_phone, pendientes):
    if not pendientes:
        # Ya no hay clientes pendientes -- ahora sí, al final, redes y networking.
        memoria_guardar(vendedor_phone, REPORTE_DIA_PASO="redes", REPORTE_DIA_PENDIENTES="", REPORTE_DIA_ACTUAL="")
        wati_send_text(vendedor_phone, "Ya viste a todos tus clientes abiertos. ¿Publicaste algo en redes sociales hoy? Cuéntame qué (o escribe \"no\").")
        return True
    folio = pendientes[0]
    ficha = next((c for c in _clientes_abiertos_de(vendedor_phone) if c["folio"] == folio), None)
    if not ficha:  # el expediente ya no existe/se concluyó entre tanto -- se salta
        return _reporte_dia_siguiente_cliente(vendedor_phone, pendientes[1:])
    memoria_guardar(vendedor_phone, REPORTE_DIA_PASO="cliente", REPORTE_DIA_ACTUAL=folio,
                     REPORTE_DIA_PENDIENTES=",".join(pendientes[1:]))
    wati_send_text(vendedor_phone,
        f"👤 {ficha['nombre']} ({folio})\nFase: {ficha['fase']}\nTeléfono: {ficha['telefono']}\n\n¿Qué hiciste hoy con él/ella?")
    return True

# ------------------------------------------------------------------
# REPORTE DE LOS LUNES -- pedido por Javier: cada lunes, cada vendedor
# con clientes abiertos recibe la lista y debe mandar su plan para no
# perderlos. La respuesta se reenvía a Javier tal cual (no se
# reinterpreta): es su reporte, él lo lee directo.
# ------------------------------------------------------------------
def _enviar_reportes_lunes():
    for v in VENDEDORES:
        phone = v["phone"]
        abiertos = _clientes_abiertos_de(phone)
        if not abiertos:
            continue
        lista = "\n".join(f"• {c['folio']} — {c['nombre']} ({c['fase']})" for c in abiertos)
        wati_send_text(phone,
            f"📅 Buen lunes {v.get('nombre', '')}. Aquí tus clientes abiertos:\n{lista}\n\n"
            f"Mándame tu plan para cada uno, para no perderlos (un solo mensaje está bien).")
        memoria_guardar(phone, REPORTE_LUNES_PENDIENTE="Si")

def _reporte_lunes_manejar(vendedor_phone, texto):
    """Si a este vendedor se le pidió su plan de los lunes, esta respuesta
    ES ese plan: se reenvía a Javier tal cual, sin reinterpretarla."""
    if memoria_leer(vendedor_phone).get("REPORTE_LUNES_PENDIENTE") != "Si":
        return False
    memoria_guardar(vendedor_phone, REPORTE_LUNES_PENDIENTE="")
    nombre_v = next((v.get("nombre", vendedor_phone) for v in VENDEDORES if _ultimos10(v["phone"]) == _ultimos10(vendedor_phone or "")), vendedor_phone)
    if JAVIER_PERSONAL:
        notificar_interno(JAVIER_PERSONAL,
            f"📅 PLAN DEL LUNES -- {nombre_v}:\n\n{texto.strip()}",
            resumen_para_plantilla=f"Plan lunes de {nombre_v}: {texto.strip()[:150]}")
    wati_send_text(vendedor_phone, "Recibido, gracias 🙌")
    return True

def crm_procesar_respuesta_vendedor(vendedor_phone, texto):
    """Parser determinístico (NO usa el modelo) de la respuesta de un
    vendedor a un check-in del CRM. Se mantiene simple y predecible a
    propósito -- esto mueve el pipeline de ventas real, no conviene
    dejarlo a interpretación libre de un LLM."""
    # El checklist de visita tiene prioridad: si está en curso, esta
    # respuesta es la siguiente pregunta de la secuencia, no una
    # respuesta normal de CRM.
    if _checklist_visita_procesar(vendedor_phone, texto):
        return True
    # Si antes le preguntamos "¿a cuál cliente?", aquí llega la elección:
    # un número de la lista (1, 2…) o el folio, y se aplica su mensaje anterior.
    _mem_v = memoria_leer(vendedor_phone)
    _opciones = [x for x in (_mem_v.get("CRM_ELEGIR_OPCIONES") or "").split(",") if x]
    if _opciones and _mem_v.get("CRM_ELEGIR_TEXTO"):
        _m_num = re.match(r"^\s*(\d{1,2})\s*[.)]?\s*$", texto)
        _elegido = ""
        if _m_num and 1 <= int(_m_num.group(1)) <= len(_opciones):
            _elegido = _opciones[int(_m_num.group(1)) - 1]
        else:
            _elegido = next((o for o in _opciones if o.upper() in texto.upper()
                             or (len(texto.strip()) <= 12 and re.search(r"\b0*" + o.split("-")[-1].lstrip("0") + r"\b", texto))), "")
        if _elegido:
            _previo = _mem_v.get("CRM_ELEGIR_TEXTO")
            memoria_guardar(vendedor_phone, CRM_ELEGIR_OPCIONES="", CRM_ELEGIR_TEXTO="")
            _resto = texto if not _m_num else ""
            texto = f"{_elegido} {_previo} {_resto}".strip()
    _menu = {"1": "ya hablé con el cliente", "2": "le marqué al cliente y no contesta", "3": "ya hablé con el originador", "4": "ya no le interesa"}
    if re.match(r"^\s*[1-4]\s*$", texto) and not _opciones:
        texto = _menu[texto.strip()]
    fila_num, registro, activos = _crm_buscar_por_vendedor_pendiente(vendedor_phone, texto)
    if not activos:
        return False  # no hay expediente activo de este vendedor; no es una respuesta de CRM
    if not registro:
        # Ambiguo: 2+ clientes activos y no dijo a cuál se refiere. Se guarda
        # su mensaje y se le pide solo el número del cliente.
        _ops = [str(f.get("FOLIO")) for _, f in activos][:9]
        memoria_guardar(vendedor_phone, CRM_ELEGIR_OPCIONES=",".join(_ops), CRM_ELEGIR_TEXTO=texto.strip()[:300])
        lista = "\n".join(f"{k}. {f.get('FOLIO')} — {f.get('NOMBRE_CLIENTE')}" for k, (_, f) in enumerate(activos[:9], start=1))
        wati_send_text(vendedor_phone,
            f"Tienes {len(activos)} clientes activos. ¿De cuál me hablas? Contéstame solo con el número:\n{lista}")
        return True

    t = texto.strip().lower()
    sh = _crm_sheet()
    headers = CRM_COLUMNAS
    col = {h: i + 1 for i, h in enumerate(headers)}  # 1-indexed para gspread

    def actualizar(campo, valor):
        sh.update_cell(fila_num, col[campo], valor)

    # El vendedor SÍ respondió (llegamos hasta aquí, no fue ambiguo) --
    # se resetea el contador de intentos fallidos y la bandera de
    # escalación, y se guarda el texto real de su respuesta (para poder
    # construir después un cuestionario de seguimiento más completo).
    actualizar("INTENTOS_SEGUIMIENTO", "0")
    actualizar("ESCALADO_A_JAVIER", "No")
    actualizar("ULTIMA_RESPUESTA_VENDEDOR", texto.strip()[:300])

    fase = registro.get("FASE")

    if fase == "Atencion":
        cliente_ok = registro.get("CONTACTO_CLIENTE") == "Si"
        originador_ok = registro.get("CONTACTO_ORIGINADOR") == "Si"

        if "concluir" in t or "cancelar" in t or "no va a proceder" in t:
            actualizar("CONCLUIDO", "Si")
            actualizar("ULTIMA_ACCION", hora_gdl())
            wati_send_text(vendedor_phone, "Entendido, marco este caso como concluido. Gracias por avisar 👍")
            return True

        # Si ya se le preguntó fecha de cita y esto parece una fecha/hora,
        # tiene prioridad sobre el parseo de sí/no.
        if cliente_ok and originador_ok and not registro.get("FECHA_HORA_CITA"):
            actualizar("FECHA_HORA_CITA", texto.strip())
            actualizar("ULTIMA_ACCION", hora_gdl())
            proximo = time.time() + (2 * 3600)  # +2h después de la cita reportada, de forma simple
            actualizar("PROXIMO_SEGUIMIENTO_TS", str(proximo))
            # SEGURIDAD: activa el monitoreo de ubicación desde ahora. Es
            # intencional que arranque de inmediato (no exactamente a la
            # hora de la cita) -- más monitoreo nunca es un riesgo, menos sí.
            actualizar("VISITA_ACTIVA", "Si")
            actualizar("ULTIMA_UBICACION_TS", str(time.time()))
            actualizar("ALERTA_ENVIADA", "")
            wati_send_text(vendedor_phone,
                f"Perfecto, quedó agendada la cita. Te voy a preguntar cómo salió un rato después. Éxito 🙌\n\n"
                f"📍 Por tu seguridad: mándame tu ubicación (como mensaje de ubicación normal de "
                f"WhatsApp) cada {MINUTOS_ENTRE_UBICACION} minutos mientras estés en la visita. "
                f"Cuando termines, escríbeme 'terminé la visita'.")
            return True

        if "termine la visita" in t or "terminé la visita" in t or "termine visita" in t:
            actualizar("VISITA_ACTIVA", "No")
            actualizar("ULTIMA_ACCION", hora_gdl())
            wati_send_text(vendedor_phone, "Perfecto, ya no te voy a pedir ubicación. Vamos con el checklist 🙌")
            iniciar_checklist_visita(vendedor_phone, registro.get("FOLIO"), registro.get("OPERACION"))
            return True

        cambios = []
        if not cliente_ok and any(p in t for p in ["cliente si", "cliente sí", "ya contacte al cliente", "al cliente si", "al cliente sí"]):
            actualizar("CONTACTO_CLIENTE", "Si")
            cambios.append("cliente: contactado")
        elif not cliente_ok and any(p in t for p in ["cliente no", "al cliente no"]):
            actualizar("CONTACTO_CLIENTE", "No")

        if not originador_ok and any(p in t for p in ["originador si", "originador sí", "ya conteste al originador", "al originador si", "al originador sí"]):
            actualizar("CONTACTO_ORIGINADOR", "Si")
            cambios.append("originador: contactado")
        elif not originador_ok and any(p in t for p in ["originador no", "al originador no"]):
            actualizar("CONTACTO_ORIGINADOR", "No")

        # Respuesta simple "si"/"no" sin especificar a cuál -- se aplica a
        # lo que siga pendiente, preguntando explícito si hay ambigüedad.
        if not cambios and t in ("si", "sí", "ya", "listo"):
            if not cliente_ok:
                actualizar("CONTACTO_CLIENTE", "Si")
                cambios.append("cliente: contactado")
            elif not originador_ok:
                actualizar("CONTACTO_ORIGINADOR", "Si")
                cambios.append("originador: contactado")

        actualizar("ULTIMA_ACCION", hora_gdl())
        if cambios:
            wati_send_text(vendedor_phone, f"Anotado: {', '.join(cambios)}. Gracias 👍")
            return True
        # No coincidió con las frases exactas: MAX lo interpreta con sus palabras.
        ia = _coach_interpretar(texto, registro) or {}
        if ia.get("no_interesa"):
            actualizar("CONCLUIDO", "Si")
            cambios.append("caso concluido (ya no le interesa)")
        if not cliente_ok and ia.get("cliente") in ("si", "no"):
            actualizar("CONTACTO_CLIENTE", "Si" if ia["cliente"] == "si" else "No")
            if ia["cliente"] == "si":
                cambios.append("cliente: contactado")
        if not originador_ok and ia.get("originador") in ("si", "no"):
            actualizar("CONTACTO_ORIGINADOR", "Si" if ia["originador"] == "si" else "No")
            if ia["originador"] == "si":
                cambios.append("originador: contactado")
        if ia.get("cita"):
            try:
                actualizar("FECHA_HORA_CITA", str(ia["cita"])[:80])
                cambios.append(f"cita: {ia['cita']}")
            except Exception:
                pass
        consejo = (ia.get("respuesta") or "").strip()
        _coach_memo_agregar(vendedor_phone, "coach", texto)
        if consejo:
            _coach_memo_agregar(vendedor_phone, "max", f"(sobre {registro.get('FOLIO')}) {consejo}")
        if cambios or consejo:
            wati_send_text(vendedor_phone, ((f"✅ Anotado: {', '.join(cambios)}.\n\n" if cambios else "") + consejo).strip())
        else:
            wati_send_text(vendedor_phone,
                f"Sobre {registro.get('FOLIO')} ({registro.get('NOMBRE_CLIENTE')}), ¿cómo vas? Contéstame con tus palabras o con un número:\n"
                "1. Ya hablé con el cliente\n2. El cliente no contesta\n3. Ya hablé con el originador\n4. Ya no le interesa")
        return True

    if fase == "Interes":
        actualizar("VISITA_RESULTADO", texto.strip()[:300])
        actualizar("FASE", "Deseo")
        actualizar("ULTIMA_ACCION", hora_gdl())
        op = (registro.get("OPERACION") or "").lower()
        if "renta" in op:
            doc_msg = ("Para avanzar con la renta, pídele al cliente: identificación oficial, "
                       "comprobante de ingresos (3-4x la renta), aval con propiedad en Jalisco, "
                       "y referencias.")
        else:
            doc_msg = ("Para avanzar con la compra, pídele al cliente: identificación oficial, "
                       "comprobante de ingresos, y si es crédito, precalificación bancaria o "
                       "Infonavit vigente.")
        wati_send_text(vendedor_phone, f"Gracias por el reporte. {doc_msg}")
        return True

    return False

def _crm_pendientes_de_seguimiento():
    """Regresa los registros CRM activos cuyo PROXIMO_SEGUIMIENTO_TS ya
    se cumplió -- para que el hilo proactivo les mande el check-in."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return []
    headers = valores[0]
    ahora = time.time()
    pendientes = []
    for idx in range(1, len(valores)):
        fila = _crm_fila_a_dict(headers, valores[idx])
        if fila.get("CONCLUIDO") == "Si":
            continue
        try:
            proximo = float(fila.get("PROXIMO_SEGUIMIENTO_TS") or 0)
        except ValueError:
            continue
        if proximo and ahora >= proximo:
            pendientes.append((idx + 1, fila))
    return pendientes

def _codigos_eb_de_propiedades(propiedades_texto):
    """Extrae los códigos EB del campo PROPIEDADES del CRM (formato
    'codigo|liga; codigo|liga'), para incluirlos en los antecedentes de
    las plantillas de respaldo."""
    codigos = []
    for parte in (propiedades_texto or "").split(";"):
        codigo = parte.split("|")[0].strip()
        if codigo:
            codigos.append(codigo)
    return ", ".join(codigos) if codigos else "sin código"


def _crm_revisar_seguimientos():
    """Manda el check-in correspondiente a cada registro vencido, y
    reprograma el siguiente en 2 horas (según la cadencia que pidió
    Javier: primer check a 3h, luego cada 2h hasta resolverse). Si el
    vendedor no responde tras varios intentos, escala directo a Javier
    en vez de seguir preguntando para siempre sin que nadie se entere."""
    sh = _crm_sheet()
    for fila_num, registro in _crm_pendientes_de_seguimiento():
        vendedor_phone = registro.get("VENDEDOR_PHONE")
        fase = registro.get("FASE")
        col_proximo = CRM_COLUMNAS.index("PROXIMO_SEGUIMIENTO_TS") + 1
        col_intentos = CRM_COLUMNAS.index("INTENTOS_SEGUIMIENTO") + 1
        try:
            intentos = int(registro.get("INTENTOS_SEGUIMIENTO") or 0)
        except ValueError:
            intentos = 0
        codigos_eb = _codigos_eb_de_propiedades(registro.get("PROPIEDADES"))

        if intentos >= INTENTOS_ANTES_DE_ESCALAR:
            col_escalado = CRM_COLUMNAS.index("ESCALADO_A_JAVIER") + 1
            if registro.get("ESCALADO_A_JAVIER") != "Si":  # solo se avisa UNA vez, no cada hora
                if JAVIER_PERSONAL:
                    notificar_interno(
                        JAVIER_PERSONAL,
                        f"⚠️ El vendedor {registro.get('VENDEDOR')} no atendió al cliente "
                        f"{registro.get('NOMBRE_CLIENTE')} ({registro.get('FOLIO')}). Revísalo "
                        f"en el CRM o habla con él directamente.",
                        resumen_para_plantilla=(f"Vendedor {registro.get('VENDEDOR')} no atendió | "
                            f"Cliente: {registro.get('NOMBRE_CLIENTE')} | "
                            f"Ficha: {codigos_eb} | Folio: {registro.get('FOLIO')}"),
                        template_name="seguimiento_lead")
                sh.update_cell(fila_num, col_escalado, "Si")
            # No se reprograma más -- queda esperando que Javier intervenga
            # o que el vendedor responda espontáneamente (lo que sí se
            # sigue procesando normal si escribe).
            continue

        if fase == "Atencion":
            cliente_ok = registro.get("CONTACTO_CLIENTE") == "Si"
            originador_ok = registro.get("CONTACTO_ORIGINADOR") == "Si"
            if cliente_ok and originador_ok and registro.get("FECHA_HORA_CITA"):
                # ya se agendó -- este check-in es el de "¿cómo salió la visita?"
                col_fase = CRM_COLUMNAS.index("FASE") + 1
                sh.update_cell(fila_num, col_fase, "Interes")
                notificar_interno(
                    vendedor_phone,
                    f"Hola! ¿Cómo salió la visita con {registro.get('NOMBRE_CLIENTE','el cliente')}? "
                    f"Cuéntame brevemente para dar seguimiento.",
                    resumen_para_plantilla=(f"¿Cómo salió la visita? | Cliente: "
                        f"{registro.get('NOMBRE_CLIENTE')} | Ficha: {codigos_eb} | "
                        f"Cita: {registro.get('FECHA_HORA_CITA')} | Folio: {registro.get('FOLIO')}"),
                    template_name="seguimiento_lead")
                sh.update_cell(fila_num, col_proximo, "")  # se reprograma solo si vuelve a fallar
                sh.update_cell(fila_num, col_intentos, str(intentos + 1))
                continue
            faltante = []
            if not cliente_ok: faltante.append("al cliente")
            if not originador_ok: faltante.append("al originador")
            _bloque_o = ""
            if not originador_ok:
                try:
                    _cods = re.findall(r"(?:EB|NJ)-[A-Z0-9]{3,8}", (registro.get("PROPIEDADES") or "").upper())
                    _bloque_o = _texto_originadores(list(dict.fromkeys(_cods)), coach=registro.get("VENDEDOR", ""))
                except Exception as _e:
                    print(f"[MAX-ORIG] No se pudo armar el recordatorio del originador: {_e}", flush=True)
            notificar_interno(
                vendedor_phone,
                f"Hola! Seguimiento de {registro.get('FOLIO')} — {registro.get('NOMBRE_CLIENTE')}. "
                f"¿Ya contactaste {' y '.join(faltante)}?"
                + (f"\n\n👤 Originador:\n{_bloque_o}\n\nCuéntame con tus palabras cómo vas (por ejemplo: «el originador no contesta» o «ya me confirmó, está disponible»)." if _bloque_o else
                   "\n\nCuéntame con tus palabras cómo vas."),
                resumen_para_plantilla=(f"Cliente: {registro.get('NOMBRE_CLIENTE')} | "
                    f"Ficha: {codigos_eb} | Pendiente: contactar {' y '.join(faltante)} | "
                    f"Intento #{intentos + 1} | Folio: {registro.get('FOLIO')}"),
                template_name="seguimiento_lead")
            sh.update_cell(fila_num, col_proximo, str(time.time() + 2 * 3600))
            sh.update_cell(fila_num, col_intentos, str(intentos + 1))

CALENDLY_URL        = os.environ.get("CALENDLY_URL", "")
CLAUDE_MODEL        = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6")

EB_API = "https://api.easybroker.com/v1"
ANTHROPIC_API = "https://api.anthropic.com/v1/messages"

app = Flask(__name__)

# ------------------------------------------------------------------
# MEMORIA DE CONVERSACIÓN (en RAM, últimos 20 turnos por número)
# Nota: se reinicia si Render reinicia el servicio; suficiente para
# la sesión de WhatsApp de 24h. El lead queda persistido en Sheets.
# ------------------------------------------------------------------
CONVERSATIONS = {}
CONV_LOCK = threading.Lock()
MAX_TURNS = 20
PENDING = {}      # mensajes en ráfaga esperando turno, por número
PHONE_LOCKS = {}  # un candado por número: una respuesta a la vez
HUMANO_ACTIVO = {}  # phone -> timestamp de la última vez que un humano escribió
COOLDOWN_HUMANO = 30 * 60  # 30 minutos de silencio de MAX tras intervención humana

# ------------------------------------------------------------------
# MEMORIA PERSISTENTE Y SEGUIMIENTO PROACTIVO
# ------------------------------------------------------------------
MEMORIA_CACHE = {}   # phone -> dict con busqueda, nombre, etc. (cache en RAM)
SEGUIMIENTO_PENDIENTE = {}  # phone -> {tipo, datos, timestamp}

ORIGEN_POR_TELEFONO = {}  # phone -> sourceUrl (liga de Instagram) del primer contacto

# Mapeo manual: liga exacta de la publicación de Instagram -> nombre de
# campaña (debe coincidir con una clave real de CAMPANAS). Javier lo llena
# cada vez que confirma qué publicación promociona qué propiedad — así,
# aunque el botón de Instagram mande un mensaje genérico ("Quiero más
# información"), MAX sabe identificar la propiedad exacta por el origen.
# Semilla inicial (por si el Sheet aún no tiene la pestaña, o Sheets no
# responde) -- estos ya estaban confirmados antes de mover esto a Sheets.
_MAPEO_POST_A_CAMPANA_SEMILLA = {
    "https://www.instagram.com/p/Da33OUcA8nj/": "solares_zona_real",  # EB-WJ9214, confirmado 19/07/2026
    "https://www.instagram.com/p/Da365rRg2VF/": "paneles_solares",     # EB-UO2612, confirmado 20/07/2026
    "https://www.instagram.com/p/DcAYjA8gdH2/": "bellavittoria",       # confirmado 05/09/2026 (caso Iván)
    # Da32rZ1AQIE (Coto Encino, EB-UU6717) quitado el 05/09/2026: la casa ya se rentó.
}
_MAPEO_POST_CACHE = {"datos": None, "hora": 0}
_MAPEO_POST_CACHE_SEGUNDOS = 600  # 10 minutos -- Javier puede editar el Sheet
                                   # y el cambio se refleja solo, sin redeploy

def obtener_mapeo_post_a_campana():
    """Lee la pestaña 'Mapeo Posts' del Sheet (LIGA_INSTAGRAM | CAMPANA | NOTAS).
    Javier agrega ahí cada post nuevo -- sin tocar código, sin redeploy.
    Se cachea 10 min para no golpear la API de Sheets en cada mensaje de
    WhatsApp. Si Sheets falla o la pestaña no existe aún, usa la semilla."""
    ahora = time.time()
    if _MAPEO_POST_CACHE["datos"] is not None and (ahora - _MAPEO_POST_CACHE["hora"]) < _MAPEO_POST_CACHE_SEGUNDOS:
        return _MAPEO_POST_CACHE["datos"]
    mapeo = dict(_MAPEO_POST_A_CAMPANA_SEMILLA)
    try:
        if GOOGLE_CREDS_JSON and SHEET_ID:
            import gspread
            from google.oauth2.service_account import Credentials
            creds = Credentials.from_service_account_info(
                json.loads(GOOGLE_CREDS_JSON),
                scopes=["https://www.googleapis.com/auth/spreadsheets"])
            libro = gspread.authorize(creds).open_by_key(SHEET_ID)
            try:
                sh = libro.worksheet("Mapeo Posts")
            except Exception:
                sh = libro.add_worksheet(title="Mapeo Posts", rows=200, cols=3)
                sh.append_row(["LIGA_INSTAGRAM", "CAMPANA", "NOTAS"])
                # Se siembra el Sheet con lo que ya sabíamos, para que Javier
                # vea el formato correcto y edite/agregue desde ahí en adelante.
                for liga, campana in _MAPEO_POST_A_CAMPANA_SEMILLA.items():
                    sh.append_row([liga, campana, ""])
            filas = sh.get_all_values()[1:]  # sin encabezado
            for fila in filas:
                if len(fila) >= 2 and fila[0].strip() and fila[1].strip():
                    mapeo[fila[0].strip()] = fila[1].strip()
            print(f"[MAX] Mapeo Posts cargado desde Sheet: {len(mapeo)} posts", flush=True)
    except Exception as e:
        print(f"[MAX-ERROR] No se pudo leer 'Mapeo Posts' de Sheets, usando semilla: {e}", flush=True)
    _MAPEO_POST_CACHE["datos"] = mapeo
    _MAPEO_POST_CACHE["hora"] = ahora
    return mapeo

# phone -> nombre de campaña activa detectada en esta conversación (por texto
# o por origen de Instagram). Se usa para darle contexto a Claude en turnos
# posteriores cuando el cliente pregunta algo vago ("la ubicación", "cuánto
# cuesta") sin repetir el código EB o la palabra clave.
CAMPANA_ACTIVA_POR_TELEFONO = {}

def get_history(phone):
    with CONV_LOCK:
        return list(CONVERSATIONS.get(phone, []))

def _formatear_chat_para_vendedor(phone, max_caracteres=3000):
    """Convierte el historial de la conversación en un texto legible tipo
    chat, para que el vendedor vea exactamente qué se habló -- no solo
    los datos ya extraídos (nombre, presupuesto, etc.)."""
    historial = get_history(phone)
    if not historial:
        return "(sin historial de conversación disponible)"
    lineas = []
    for turno in historial:
        etiqueta = "Cliente" if turno.get("role") == "user" else "MAX"
        contenido = turno.get("content", "")
        if not isinstance(contenido, str):
            continue  # se ignoran bloques no textuales (llamadas a herramientas, etc.)
        lineas.append(f"{etiqueta}: {contenido}")
    texto = "\n".join(lineas)
    if len(texto) > max_caracteres:
        # Se prioriza lo MÁS RECIENTE (más relevante para el vendedor que
        # el saludo inicial), avisando que se recortó el inicio.
        texto = "[...inicio de la conversación recortado...]\n" + texto[-max_caracteres:]
    return texto

def append_history(phone, role, content):
    with CONV_LOCK:
        h = CONVERSATIONS.setdefault(phone, [])
        h.append({"role": role, "content": content})
        if len(h) > MAX_TURNS:
            del h[: len(h) - MAX_TURNS]

# ------------------------------------------------------------------
# EASYBROKER — funciones de inventario
# ------------------------------------------------------------------
def eb_headers():
    return {"X-Authorization": EASYBROKER_API_KEY, "Accept": "application/json"}

def eb_buscar(operacion=None, tipo=None, zona=None, precio_min=None,
              precio_max=None, recamaras_min=None, limite=5):
    """Busca propiedades publicadas en EasyBroker."""
    params = {"page": 1, "limit": min(int(limite or 5), 10),
              "search[statuses][]": "published"}
    if operacion in ("venta", "sale"):
        params["search[operation_type]"] = "sale"
    elif operacion in ("renta", "rental", "alquiler"):
        params["search[operation_type]"] = "rental"
    if precio_min: params["search[min_price]"] = int(precio_min)
    if precio_max: params["search[max_price]"] = int(precio_max)
    if recamaras_min: params["search[min_bedrooms]"] = int(recamaras_min)
    if tipo: params["search[property_types][]"] = tipo
    r = requests.get(f"{EB_API}/properties", headers=eb_headers(),
                     params=params, timeout=20)
    if r.status_code != 200:
        return {"error": f"EasyBroker respondió {r.status_code}: {r.text[:200]}"}
    data = r.json().get("content", [])
    out = []
    zona_l = (zona or "").lower()
    for p in data:
        loc = p.get("location", "") or ""
        # filtro suave por zona (EasyBroker filtra por location ids;
        # aquí filtramos por texto para simplicidad)
        if zona_l and zona_l not in loc.lower() and zona_l not in (p.get("title") or "").lower():
            continue
        op = (p.get("operations") or [{}])[0]
        out.append({
            "public_id": p.get("public_id"),
            "titulo": p.get("title"),
            "ubicacion": loc,
            "operacion": op.get("type"),
            "precio": op.get("formatted_amount") or op.get("amount"),
            "recamaras": p.get("bedrooms"),
            "banos": p.get("bathrooms"),
            "estacionamientos": p.get("parking_spaces"),
            "construccion_m2": p.get("construction_size"),
        })
    if not out and zona_l:
        # si el filtro de zona vació los resultados, regresa sin filtrar
        # y avisa al agente para que lo comunique con honestidad
        return {"aviso": f"No hay coincidencia exacta en '{zona}'. Opciones cercanas:",
                "propiedades": [{
                    "public_id": p.get("public_id"), "titulo": p.get("title"),
                    "ubicacion": p.get("location"),
                    "precio": (p.get("operations") or [{}])[0].get("formatted_amount"),
                    "recamaras": p.get("bedrooms"),
                } for p in data[:5]]}
    return {"propiedades": out}

def eb_detalle(public_id):
    r = requests.get(f"{EB_API}/properties/{public_id}", headers=eb_headers(), timeout=20)
    if r.status_code != 200:
        return {"error": f"No encontré la propiedad {public_id} ({r.status_code})"}
    p = r.json()
    op = (p.get("operations") or [{}])[0]
    return {
        "public_id": p.get("public_id"),
        "titulo": p.get("title"),
        "descripcion": (p.get("description") or "")[:800],
        "ubicacion": p.get("location", {}).get("name") if isinstance(p.get("location"), dict) else p.get("location"),
        "operacion": op.get("type"),
        "precio": op.get("formatted_amount") or op.get("amount"),
        "recamaras": p.get("bedrooms"), "banos": p.get("bathrooms"),
        "medio_banos": p.get("half_bathrooms"),
        "estacionamientos": p.get("parking_spaces"),
        "construccion_m2": p.get("construction_size"),
        "terreno_m2": p.get("lot_size"),
        "url_publica": p.get("public_url"),
        "foto": p.get("title_image_full"),
        "num_fotos": len(p.get("property_images") or []),
    }

# ------------------------------------------------------------------
# WATI — envío de mensajes y fichas
# ------------------------------------------------------------------
def wati_headers():
    return {"Authorization": f"Bearer {WATI_API_KEY}"}

# ------------------------------------------------------------------
# EXPEDIENTE DIGITAL DEL CLIENTE — INE y documentos organizados en
# Google Drive, una carpeta por cliente, enlazada desde el CRM AIDA.
# ------------------------------------------------------------------
DRIVE_CARPETA_RAIZ_NOMBRE = "Acierta Max — Expedientes de Clientes"
DRIVE_COMPARTIR_CON = os.environ.get("DRIVE_COMPARTIR_CON_EMAIL", "")  # tu correo de Gmail/Google Workspace
_drive_carpeta_raiz_id_cache = {"id": None}

def _drive_client():
    from googleapiclient.discovery import build
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds)

# ------------------------------------------------------------------
# IKONO ALTA DIRECCIÓN — agenda real de llamadas (Google Calendar) +
# investigación web del prospecto, para el lanzamiento de octubre.
# Usa el MISMO service account que Sheets/Drive -- Javier debe:
#   1. Habilitar "Google Calendar API" en el mismo proyecto de Google Cloud.
#   2. Compartir SU calendario con el correo del service account, con
#      permiso "Realizar cambios en los eventos".
# ------------------------------------------------------------------
IKONO_CALENDAR_ID = os.environ.get("IKONO_CALENDAR_ID", "")  # el email del calendario de Javier
IKONO_HORA_INICIO = 8   # 8am
IKONO_HORA_FIN = 10     # 10am
IKONO_DURACION_MIN = 20

def _calendar_client():
    from googleapiclient.discovery import build
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/calendar"])
    return build("calendar", "v3", credentials=creds)


def _proximo_slot_ikono_y_agenda(nombre_cliente, telefono_cliente, resumen_situacion):
    """Busca el próximo horario libre de 20 min entre semana (L-V) de
    8-10am en el calendario de Javier, y AGENDA el evento ahí mismo.
    Regresa (fecha_hora_texto, exito, link_evento_o_error)."""
    if not (GOOGLE_CREDS_JSON and IKONO_CALENDAR_ID):
        return None, False, "IKONO_CALENDAR_ID no configurado"
    try:
        servicio = _calendar_client()
        import datetime as _dt
        zona = "America/Mexico_City"
        ahora = _dt.datetime.now()
        # Máximo 7 días NATURALES de anticipación (no hábiles) -- si caen
        # fin de semana en medio, se saltan igual, pero el límite total
        # de la ventana de búsqueda es de 7 días corridos desde hoy.
        for dias in range(0, 8):
            candidato = ahora + _dt.timedelta(days=dias)
            if candidato.weekday() >= 5:  # sábado=5, domingo=6
                continue
            dia_inicio = candidato.replace(hour=IKONO_HORA_INICIO, minute=0, second=0, microsecond=0)
            dia_fin = candidato.replace(hour=IKONO_HORA_FIN, minute=0, second=0, microsecond=0)
            if dia_fin < ahora:
                continue
            # Trae los eventos ya ocupados ese día en la ventana 8-10am
            eventos = servicio.events().list(
                calendarId=IKONO_CALENDAR_ID,
                timeMin=dia_inicio.isoformat() + "Z", timeMax=dia_fin.isoformat() + "Z",
                singleEvents=True, orderBy="startTime").execute().get("items", [])
            ocupados = []
            for ev in eventos:
                ini = ev["start"].get("dateTime")
                fin = ev["end"].get("dateTime")
                if ini and fin:
                    ocupados.append((_dt.datetime.fromisoformat(ini.replace("Z", "+00:00")),
                                     _dt.datetime.fromisoformat(fin.replace("Z", "+00:00"))))
            # Recorre la ventana en bloques de 20 min buscando uno libre
            cursor = max(dia_inicio, ahora + _dt.timedelta(minutes=30))  # colchón mínimo de 30 min
            while cursor + _dt.timedelta(minutes=IKONO_DURACION_MIN) <= dia_fin:
                fin_bloque = cursor + _dt.timedelta(minutes=IKONO_DURACION_MIN)
                choca = any(cursor < f and fin_bloque > i for i, f in ocupados)
                if not choca:
                    evento = servicio.events().insert(calendarId=IKONO_CALENDAR_ID, body={
                        "summary": f"IKONO — Llamada con {nombre_cliente}",
                        "description": f"Tel: {telefono_cliente}\nSituación: {resumen_situacion[:300]}",
                        "start": {"dateTime": cursor.isoformat(), "timeZone": zona},
                        "end": {"dateTime": fin_bloque.isoformat(), "timeZone": zona},
                    }).execute()
                    fecha_texto = cursor.strftime("%A %d de %B, %H:%M hrs")
                    return fecha_texto, True, evento.get("htmlLink", "")
                cursor += _dt.timedelta(minutes=IKONO_DURACION_MIN)
        return None, False, "No se encontró horario libre en los próximos 7 días"
    except Exception as e:
        return None, False, str(e)[:300]


def investigar_prospecto_ikono(nombre, industria, telefono):
    """Llamada APARTE a Claude (no la conversación principal), con la
    herramienta de búsqueda web habilitada, para investigar al prospecto
    de IKONO antes de la llamada de Javier. Se mantiene separada del
    flujo conversacional principal para no complicar el dispatcher de
    herramientas propias con las herramientas de servidor de Anthropic."""
    lada = telefono.strip()[-10:-8] if len(telefono.strip()) >= 10 else ""
    prompt = (
        f"Investiga en internet a esta persona para preparar una llamada de negocios:\n"
        f"Nombre: {nombre}\nIndustria/tipo de negocio: {industria}\n"
        f"Teléfono (para inferir ciudad por LADA si es útil): {telefono}\n\n"
        f"Busca su perfil de LinkedIn si existe, su rol/empresa actual, y cualquier dato "
        f"público relevante que correlacione con la industria que mencionó. "
        f"Responde en español, breve (máximo 5-6 líneas), factual -- si no encuentras nada "
        f"confiable, dilo directamente en vez de inventar. Si encuentras LinkedIn, incluye el link."
    )
    try:
        r = requests.post(ANTHROPIC_API, timeout=45, headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }, json={
            "model": CLAUDE_MODEL, "max_tokens": 600,
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}],
            "messages": [{"role": "user", "content": prompt}],
        })
        if r.status_code != 200:
            print(f"[MAX-IKONO] Error en investigación web: {r.status_code} {r.text[:300]}", flush=True)
            return "(no se pudo completar la investigación automática)"
        data = r.json()
        texto = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return texto.strip() or "(sin resultados relevantes)"
    except Exception as e:
        print(f"[MAX-IKONO] Excepción en investigación web: {e}", flush=True)
        return "(no se pudo completar la investigación automática)"

def _drive_obtener_o_crear_carpeta(nombre, carpeta_padre_id=None):
    servicio = _drive_client()
    query = (f"name = '{nombre}' and mimeType = 'application/vnd.google-apps.folder' "
             f"and trashed = false")
    if carpeta_padre_id:
        query += f" and '{carpeta_padre_id}' in parents"
    resultado = servicio.files().list(q=query, fields="files(id, name)").execute()
    archivos = resultado.get("files", [])
    if archivos:
        return archivos[0]["id"]
    metadata = {"name": nombre, "mimeType": "application/vnd.google-apps.folder"}
    if carpeta_padre_id:
        metadata["parents"] = [carpeta_padre_id]
    carpeta = servicio.files().create(body=metadata, fields="id").execute()
    nueva_id = carpeta["id"]
    # CRÍTICO: una carpeta creada por el service account vive en SU propio
    # Drive -- sin compartirla, nadie más (ni Javier) puede abrirla aunque
    # tenga el link. Se comparte solo la carpeta RAÍZ (las subcarpetas de
    # cliente heredan el permiso automáticamente al estar adentro).
    if DRIVE_COMPARTIR_CON and not carpeta_padre_id:
        try:
            servicio.permissions().create(
                fileId=nueva_id,
                body={"type": "user", "role": "writer", "emailAddress": DRIVE_COMPARTIR_CON},
                sendNotificationEmail=False).execute()
        except Exception as e:
            print(f"[MAX-EXPEDIENTE] No se pudo compartir la carpeta raíz con {DRIVE_COMPARTIR_CON}: {e}", flush=True)
    return nueva_id

def _drive_carpeta_cliente(folio, nombre_cliente):
    """Regresa (carpeta_id, url) de la carpeta de este cliente, creándola
    si no existe: Acierta Max — Expedientes de Clientes / FOLIO_Nombre/"""
    if not _drive_carpeta_raiz_id_cache["id"]:
        _drive_carpeta_raiz_id_cache["id"] = _drive_obtener_o_crear_carpeta(DRIVE_CARPETA_RAIZ_NOMBRE)
    nombre_carpeta = f"{folio}_{nombre_cliente}"[:100].replace("/", "-")
    carpeta_id = _drive_obtener_o_crear_carpeta(nombre_carpeta, _drive_carpeta_raiz_id_cache["id"])
    url = f"https://drive.google.com/drive/folders/{carpeta_id}"
    return carpeta_id, url

def _wati_descargar_media(filename):
    """Descarga un archivo de media que el cliente mandó por WhatsApp,
    usando el endpoint getMedia de Wati. `filename` viene en el payload
    del webhook cuando el mensaje es imagen/documento/audio."""
    url = f"{WATI_BASE_URL}/api/v1/getMedia"
    r = requests.get(url, headers=wati_headers(), params={"fileName": filename}, timeout=30)
    if r.status_code != 200:
        raise Exception(f"getMedia respondió {r.status_code}: {r.text[:200]}")
    return r.content

def _drive_mover_archivo(file_id, carpeta_destino_id):
    """Mueve un archivo a otra carpeta (quita todos sus padres actuales,
    pone solo el nuevo) -- para reubicar la identificación de la carpeta
    temporal por teléfono a la carpeta definitiva FOLIO_Nombre."""
    servicio = _drive_client()
    archivo = servicio.files().get(fileId=file_id, fields="parents").execute()
    padres_actuales = ",".join(archivo.get("parents", []))
    servicio.files().update(fileId=file_id, addParents=carpeta_destino_id,
                            removeParents=padres_actuales, fields="id, parents").execute()

def _drive_extraer_file_id(url):
    m = re.search(r"/d/([a-zA-Z0-9_-]+)", url) or re.search(r"[?&]id=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else None

def guardar_documento_cliente(phone, filename, nombre_archivo_destino, folio=None, nombre_cliente=None, mimetype="image/jpeg"):
    """Descarga un documento que mandó el cliente (ej. su identificación)
    y lo sube a su carpeta en Drive. Si no hay folio/nombre todavía (el
    CRM AIDA aún no existe -- la ID normalmente llega ANTES de agendar),
    se guarda temporalmente y se resuelve la carpeta real cuando se
    crea el expediente CRM (ver crm_crear_registro)."""
    from googleapiclient.http import MediaInMemoryUpload
    contenido = _wati_descargar_media(filename)
    if not folio or not nombre_cliente:
        # Aún no existe folio -- se guarda en una carpeta temporal por
        # teléfono, y se mueve a la carpeta definitiva del cliente cuando
        # se llame iniciar_recorrido_crm.
        carpeta_id, url = _drive_carpeta_cliente("TEMP", phone)
    else:
        carpeta_id, url = _drive_carpeta_cliente(folio, nombre_cliente)
    servicio = _drive_client()
    media = MediaInMemoryUpload(contenido, mimetype=mimetype, resumable=False)
    archivo = servicio.files().create(
        body={"name": nombre_archivo_destino, "parents": [carpeta_id]},
        media_body=media, fields="id, webViewLink").execute()
    return {"file_id": archivo["id"], "carpeta_url": url,
            "file_url": archivo.get("webViewLink", url)}

_FORMATO_WA = {}   # últimos 10 dígitos -> número completo que WhatsApp sí aceptó (52… o 521…)


def _normalizar_phone_wati(phone):
    """Wati necesita el numero con codigo de pais completo para mensajes salientes.
    Si el numero tiene 10 digitos (formato local), agrega 521 al inicio, salvo que
    ya sepamos que ese número funciona como 52 + 10 dígitos (cuentas nuevas de México)."""
    p = str(phone).strip().replace(" ","").replace("-","").replace("+","")
    if len(p) == 10:
        return _FORMATO_WA.get(p, "521" + p)
    if len(p) == 13 and p.startswith("521") and p[3:] in _FORMATO_WA:
        return _FORMATO_WA[p[3:]]
    return p


def _formato_alterno(phone_norm):
    """521XXXXXXXXXX <-> 52XXXXXXXXXX (México: cuentas antiguas vs. nuevas)."""
    if len(phone_norm) == 13 and phone_norm.startswith("521"):
        return "52" + phone_norm[3:]
    if len(phone_norm) == 12 and phone_norm.startswith("52"):
        return "521" + phone_norm[2:]
    return None

def _ultimos10(phone):
    """Los 10 dígitos del número de celular, sin importar cómo venga el
    prefijo de país -- México manda a veces 521XXXXXXXXXX (13) y a veces
    52XXXXXXXXXX (12, sin el '1' extra); comparar solo esto evita que un
    vendedor deje de ser reconocido por esa inconsistencia."""
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else d

JAVIER_PERSONAL = os.environ.get("JAVIER_PERSONAL_NUMBER", "5213325773277")
BETTY_PHONE = os.environ.get("BETTY_PHONE_NUMBER", "3311964181")  # responsable de crédito

def _es_numero_interno(phone):
    """True si el número es de un vendedor o de Betty -- para que la
    lógica de 'primera ficha enviada / asignación automática' (pensada
    para CLIENTES) nunca se dispare cuando en realidad le estamos
    mandando una ficha AL VENDEDOR (ej. dentro de crm_crear_registro)."""
    phone_n = _normalizar_phone_wati(phone)
    if phone_n == _normalizar_phone_wati(BETTY_PHONE):
        return True
    return phone_n in {_normalizar_phone_wati(v["phone"]) for v in VENDEDORES}

_CACHE_VENDEDOR_POR_CLIENTE = {}  # phone -> (nombre_vendedor_o_None, timestamp)

def _vendedor_asignado_de(phone):
    """Para etiquetar la copia que recibe Javier: si este cliente tiene
    un expediente CRM activo, regresa el nombre del vendedor asignado
    (o None si no tiene). Con caché de 5 min para no leer el Sheet en
    cada mensaje -- esto se llama potencialmente en cada envío."""
    ahora = time.time()
    cacheado = _CACHE_VENDEDOR_POR_CLIENTE.get(phone)
    if cacheado and (ahora - cacheado[1]) < 300:
        return cacheado[0]
    nombre_vendedor = None
    try:
        _, registro = _crm_buscar_activo_por_cliente(phone)
        if registro:
            nombre_vendedor = registro.get("VENDEDOR")
    except Exception:
        pass  # si falla la consulta, se muestra sin etiqueta -- no es crítico
    _CACHE_VENDEDOR_POR_CLIENTE[phone] = (nombre_vendedor, ahora)
    return nombre_vendedor


def _reenviar_a_javier(phone, cliente=None, max_resp=None):
    """Copia en tiempo real a Javier de lo que escribe el cliente y/o lo
    que responde MAX, con el teléfono del cliente. Se engancha una sola
    vez dentro de wati_send_text para cubrir TODAS las rutas de salida
    (fast-path de ficha, campaña, respuesta general del modelo, seguimiento
    proactivo) sin tener que tocar cada punto de envío por separado.
    Igual que _max_enviar_seguimiento: si el ticket de Javier en Wati está
    cerrado, el mensaje de texto normal falla, así que cae de respaldo a
    una plantilla aprobada ('copia_interna') para que la copia SÍ le llegue."""
    if not JAVIER_PERSONAL:
        return
    destino = _normalizar_phone_wati(phone)
    # Nunca reenviarse a sí mismo (evitaría un bucle infinito), ni
    # duplicar lo que ya se manda explícito al número de aviso del equipo.
    if destino == _normalizar_phone_wati(JAVIER_PERSONAL) or destino == _normalizar_phone_wati(HUMAN_HANDOFF or ""):
        return
    try:
        # Si este cliente ya tiene vendedor asignado, se etiqueta la copia
        # para que Javier sepa de un vistazo si es "su" cliente asignado
        # (por el turno de rotación) o solo la copia general de otro caso.
        vendedor = _vendedor_asignado_de(phone)
        es_mio = bool(vendedor) and vendedor.split()[0].lower() == "javier"
        etiqueta = (" · 🔴 TU CLIENTE" if es_mio else f" · lo atiende {vendedor.split()[0]}") if vendedor else " · sin asesor aún"
        if cliente:
            texto = f"📋 COPIA (solo informativo){etiqueta}\n👤 Cliente {phone[-10:]} escribió:\n{cliente[:500]}"
            if not wati_send_text(JAVIER_PERSONAL, texto):
                wati_send_template_message(JAVIER_PERSONAL, "copia_interna", [texto[:600]])
        if max_resp:
            texto = f"📋 COPIA (solo informativo){etiqueta}\n🤖 MAX le respondió a {phone[-10:]}:\n{max_resp[:500]}"
            if not wati_send_text(JAVIER_PERSONAL, texto):
                wati_send_template_message(JAVIER_PERSONAL, "copia_interna", [texto[:600]])
    except Exception as e:
        print(f"[MAX-FORWARD] Error reenviando a Javier: {e}", flush=True)


def wati_send_text(phone, text, copiar=True):
    phone_norm = _normalizar_phone_wati(phone)
    url = f"{WATI_BASE_URL}/api/v1/sendSessionMessage/{phone_norm}"
    r = requests.post(url, headers=wati_headers(),
                      params={"messageText": text}, timeout=20)
    ok = r.status_code in (200, 201)
    # CRÍTICO: Wati (como muchas APIs) puede regresar 200 aunque el envío
    # haya fallado -- el resultado real viene en el cuerpo JSON, no en el
    # código HTTP. Revisamos el cuerpo explícitamente y lo dejamos en el
    # log siempre, porque varios envíos "exitosos" según el status code
    # nunca llegaron de verdad.
    cuerpo = None
    try:
        cuerpo = r.json()
        if isinstance(cuerpo, dict):
            resultado_campo = cuerpo.get("result")
            if resultado_campo is False:
                ok = False
    except Exception:
        pass
    print(f"[MAX-WATI] Envío a {phone_norm}: status={r.status_code} ok={ok} "
          f"cuerpo={str(cuerpo)[:300] if cuerpo is not None else r.text[:300]}", flush=True)
    alterno = _formato_alterno(phone_norm)
    if not ok and alterno and "not found" in str(cuerpo or "").lower() and not getattr(wati_send_text, "_reintento", False):
        wati_send_text._reintento = True
        try:
            ok2 = wati_send_text(alterno, text, copiar=False)
        finally:
            wati_send_text._reintento = False
        if ok2:
            _FORMATO_WA[alterno[-10:]] = alterno
            ok = True
            phone_norm = alterno
    if ok and copiar:   # copiar=False: mensajes automáticos (Pulso, verificación) que no ameritan copia
        _reenviar_a_javier(phone, max_resp=text)
    return ok


def wati_send_template_message(phone, template_name, parametros_texto):
    """Manda una plantilla aprobada por Meta -- funciona SIEMPRE, sin
    importar la ventana de 24h ni el estado del ticket en Wati (a
    diferencia de wati_send_text). `parametros_texto` es una lista de
    strings, uno por cada {{N}} de la plantilla, en orden."""
    phone_norm = _normalizar_phone_wati(phone)
    url = f"{WATI_BASE_URL}/api/v2/sendTemplateMessage"
    payload = {
        "template_name": template_name,
        "broadcast_name": template_name,
        "parameters": [{"name": str(i + 1), "value": re.sub(r"\s{2,}", " ", re.sub(r"[\r\n\t]+", " · ", str(v))).strip()[:1000]} for i, v in enumerate(parametros_texto)],
    }
    try:
        headers = dict(wati_headers())
        headers["Content-Type"] = "application/json"
        r = requests.post(url, headers=headers, params={"whatsappNumber": phone_norm},
                          json=payload, timeout=20)
        try:
            cuerpo = r.json()
        except Exception:
            cuerpo = r.text
        ok = r.status_code in (200, 201) and (
            not isinstance(cuerpo, dict) or cuerpo.get("result") is not False)
        print(f"[MAX-WATI-PLANTILLA] Envío plantilla '{template_name}' a {phone_norm}: "
              f"status={r.status_code} ok={ok} cuerpo={str(cuerpo)[:300]}", flush=True)
        try:
            receptores = cuerpo.get("receivers") or [] if isinstance(cuerpo, dict) else []
            invalido = any(x.get("isValidWhatsAppNumber") is False for x in receptores)
        except Exception:
            invalido = False
        if invalido:
            ok = False
            alterno = _formato_alterno(phone_norm)
            if alterno and not getattr(wati_send_template_message, "_reintento", False):
                wati_send_template_message._reintento = True
                try:
                    ok = wati_send_template_message(alterno, template_name, parametros_texto)
                finally:
                    wati_send_template_message._reintento = False
                if ok:
                    _FORMATO_WA[alterno[-10:]] = alterno
        else:
            if ok:
                _FORMATO_WA.setdefault(phone_norm[-10:], phone_norm)
        return ok
    except Exception as e:
        print(f"[MAX-WATI-PLANTILLA] Error enviando plantilla a {phone_norm}: {e}", flush=True)
        return False


def notificar_interno(phone, texto_completo, resumen_para_plantilla, template_name="notificacion_lead"):
    """Para avisos a VENDEDORES o a Javier (nunca para clientes): intenta
    el mensaje normal primero (gratis, texto libre); si falla -- lo más
    probable, ticket cerrado/ventana de 24h -- cae de respaldo a una
    plantilla aprobada por Meta, que siempre llega. Por default usa
    'notificacion_lead' (asignación de cliente nuevo); para check-ins de
    seguimiento pasa template_name='seguimiento_lead'.
    `resumen_para_plantilla` debe ser una sola línea corta con lo
    esencial, porque ambas plantillas tienen un solo parámetro de texto libre."""
    # Política (oct-2026): a cada coach solo le llega UN mensaje por cliente (el aviso de
    # cliente nuevo). Cualquier otro aviso automático para un coach se le manda a Javier.
    _redir = _redirigir_aviso_coach(phone, texto_completo)
    if _redir is not None:
        phone, texto_completo, resumen_para_plantilla = _redir
    ok = wati_send_text(phone, texto_completo)
    if not ok:
        ok = wati_send_template_message(phone, template_name, [resumen_para_plantilla])
    return ok


AVISOS_PERMITIDOS_COACH = ("LEAD INICIAL", "NUEVO CLIENTE ASIGNADO", "PREFERENCIAS DE ATENCIÓN", "TABLERO DIARIO", "Tu acceso como Coach",
                           "Bienvenido a la red", "Coach Acierta", "AGENDA DE VISITAS", "VISITA AGENDADA", "VISITA CANCELADA",
                           "CLIENTE DISPONIBLE")


def _redirigir_aviso_coach(phone, texto):
    """None si el aviso puede ir al coach; si no, (teléfono de Javier, texto etiquetado, resumen)."""
    if os.environ.get("COACH_UN_MENSAJE", "1") == "0":
        return None
    t10 = _ultimos10(phone)
    if t10 in (_ultimos10(JAVIER_PHONE), _ultimos10(JAVIER_PERSONAL)):
        return None
    coaches = {_ultimos10(v["phone"]): v["nombre"] for v in VENDEDORES}
    try:
        coaches.update({k: v["nombre"] for k, v in _coaches_activos().items()})
    except Exception:
        pass
    if t10 not in coaches or any(k in (texto or "") for k in AVISOS_PERMITIDOS_COACH):
        return None
    nombre = coaches[t10]
    return (JAVIER_PHONE, f"📨 Aviso para {nombre} (por política, solo te llega a ti):\n\n{texto}",
            f"Aviso para {nombre}: {(texto or '')[:150]}")



def wati_send_image(phone, image_url, caption=""):
    phone = _normalizar_phone_wati(phone)
    """Descarga la foto de EasyBroker y la sube a Wati como archivo de sesión."""
    try:
        img = requests.get(image_url, timeout=25)
        if img.status_code != 200:
            return False
        url = f"{WATI_BASE_URL}/api/v1/sendSessionFile/{phone}"
        files = {"file": ("propiedad.jpg", io.BytesIO(img.content), "image/jpeg")}
        r = requests.post(url, headers=wati_headers(),
                          params={"caption": caption[:1000]}, files=files, timeout=40)
        return r.status_code in (200, 201)
    except Exception:
        return False



# ------------------------------------------------------------------
# NOTIFICACION POR EMAIL — canal garantizado para vendedores
# ------------------------------------------------------------------
def enviar_email_vendedor(destinatario, asunto, cuerpo):
    """Envia email al vendedor via Gmail SMTP.
    No depende de sesiones de WhatsApp ni templates de Meta."""
    if not GMAIL_USER or not GMAIL_PASS:
        print("[MAX-EMAIL] Gmail no configurado — omitiendo email", flush=True)
        return False
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart()
        msg["From"]    = f"MAX Acierta Max <{GMAIL_USER}>"
        msg["To"]      = destinatario
        msg["Subject"] = asunto
        msg.attach(MIMEText(cuerpo, "plain", "utf-8"))
        with _smtp_conexion(timeout=15) as s:
            s.send_message(msg)
        print(f"[MAX-EMAIL] Email enviado a {destinatario}: {asunto}", flush=True)
        return True
    except Exception as e:
        print(f"[MAX-EMAIL] Error enviando email a {destinatario}: {e}", flush=True)
        return False

def emails_vendedores():
    """Retorna dict nombre->email de los vendedores configurados."""
    return {
        "Javier":  os.environ.get("EMAIL_JAVIER",  "javier.mendoza@acierta.com.mx"),
        "Ubaldo":  os.environ.get("EMAIL_UBALDO",  ""),
        "Leticia": os.environ.get("EMAIL_LETICIA", ""),
        "Gloria":  os.environ.get("EMAIL_GLORIA",  ""),
    }

def wati_send_to_vendedor(phone, text):
    _redir = _redirigir_aviso_coach(phone, text)
    if _redir is not None:
        phone, text = _redir[0], _redir[1]
    return _wati_send_to_vendedor_real(phone, text)


def _wati_send_to_vendedor_real(phone, text):
    """Envia mensaje a un vendedor (numero externo).
    Intenta sendSessionMessage primero; si falla por ventana cerrada,
    usa sendTemplateMessage con plantilla de texto libre.
    Registra el resultado en logs para diagnostico."""
    phone_norm = _normalizar_phone_wati(phone)

    # Intento 1: sendSessionMessage (funciona si hubo sesion reciente)
    try:
        url1 = f"{WATI_BASE_URL}/api/v1/sendSessionMessage/{phone_norm}"
        r1 = requests.post(url1, headers=wati_headers(),
                           params={"messageText": text}, timeout=20)
        if r1.status_code in (200, 201):
            print(f"[MAX-SEG] Mensaje enviado a vendedor {phone_norm} via session", flush=True)
            return True
        print(f"[MAX-SEG] Session fallida ({r1.status_code}): {r1.text[:100]}", flush=True)
    except Exception as e:
        print(f"[MAX-SEG] Error session: {e}", flush=True)

    # Intento 2: sendTemplateMessage con plantilla aprobada "notificacion_lead"
    # Plantilla: "Acierta Max\nTienes un nuevo prospecto asignado. Detalles:\n{{1}}\nGracias por atender este lead."
    try:
        url2 = f"{WATI_BASE_URL}/api/v1/sendTemplateMessage"
        payload = {
            "template_name": "notificacion_lead",
            "broadcast_name": f"lead_{phone_norm[-6:]}",
            "receivers": [{"whatsappNumber": phone_norm,
                           "customParams": [{"name": "1", "value": text[:900]}]}]
        }
        r2 = requests.post(url2, headers=wati_headers(), json=payload, timeout=20)
        if r2.status_code in (200, 201):
            print(f"[MAX-SEG] Mensaje enviado a vendedor {phone_norm} via template notificacion_lead", flush=True)
            return True
        print(f"[MAX-SEG] Template fallido ({r2.status_code}): {r2.text[:200]}", flush=True)
    except Exception as e:
        print(f"[MAX-SEG] Error template: {e}", flush=True)

    # Intento 3: sendInteractiveButtonsMessage — ultimo recurso
    try:
        url3 = f"{WATI_BASE_URL}/api/v1/sendInteractiveButtonsMessage/{phone_norm}"
        payload3 = {
            "body": text[:1000],
            "buttons": [{"text": "OK"}]
        }
        r3 = requests.post(url3, headers=wati_headers(), json=payload3, timeout=20)
        if r3.status_code in (200, 201):
            print(f"[MAX-SEG] Mensaje enviado a vendedor {phone_norm} via buttons", flush=True)
            return True
        print(f"[MAX-SEG] Buttons fallido ({r3.status_code}): {r3.text[:100]}", flush=True)
    except Exception as e:
        print(f"[MAX-SEG] Error buttons: {e}", flush=True)

    print(f"[MAX-SEG] FALLO TOTAL enviando a vendedor {phone_norm}", flush=True)
    return False

def enviar_ficha(phone, public_id):
    """Ficha comercial: foto con caption + mensaje de detalle."""
    d = eb_detalle(public_id)
    if "error" in d:
        return d
    precio = d.get("precio") or "Precio a consultar"
    partes = []
    if d.get("recamaras"): partes.append(f"🛏 {d['recamaras']} rec")
    if d.get("banos"): partes.append(f"🛁 {d['banos']} baños")
    if d.get("estacionamientos"): partes.append(f"🚗 {d['estacionamientos']} autos")
    if d.get("construccion_m2"): partes.append(f"📐 {d['construccion_m2']} m² const.")
    if d.get("terreno_m2"): partes.append(f"🌳 {d['terreno_m2']} m² terreno")
    caption = f"🏡 {d.get('titulo','Propiedad')}\n📍 {d.get('ubicacion','ZMG')}\n💰 {precio}"
    detalle = " · ".join(partes)
    cuerpo = f"{detalle}\n\n{(d.get('descripcion') or '').strip()[:400]}"
    if d.get("url_publica"):
        cuerpo += f"\n\n🔗 Ficha completa y fotos: {d['url_publica']}"
    cuerpo += "\n\n_Acierta Max — 20 años haciendo que suceda_ ✅"
    cuerpo += linea_enganche(d.get("precio"), d.get("operacion"))
    ok_img = False
    if d.get("foto"):
        ok_img = wati_send_image(phone, d["foto"], caption)
    ok_caption = ok_img or wati_send_text(phone, caption)
    ok_cuerpo = wati_send_text(phone, cuerpo)
    if not (ok_caption and ok_cuerpo):
        return {"enviada": False,
                "error": "el envío por WhatsApp falló o solo se completó parcialmente",
                "nota": "NO confirmes al cliente que se la mandaste; dile que hubo un problema técnico"}
    # Guarda la PRIMERA ficha enviada (si aún no había ninguna) -- es una
    # de las 3 condiciones para que se dispare la asignación real de
    # vendedor. Se salta por completo si esto se le mandó a un VENDEDOR
    # (ej. dentro del propio CRM), no a un cliente real.
    try:
        if not _es_numero_interno(phone):
            if not memoria_leer(phone).get("PRIMERA_FICHA_LIGA"):
                memoria_guardar(phone, PRIMERA_FICHA_CODIGO=public_id,
                                PRIMERA_FICHA_TITULO=d.get("titulo", ""),
                                PRIMERA_FICHA_LIGA=d.get("url_publica") or public_id)
            _intentar_asignar_vendedor_automatico(phone)
    except Exception as e:
        print(f"[MAX-CRM] Error en asignación automática tras ficha ({phone}): {e}", flush=True)
    return {"enviada": True, "propiedad": d.get("titulo"), "public_id": public_id}

# ------------------------------------------------------------------

# ------------------------------------------------------------------
# MEMORIA PERSISTENTE EN GOOGLE SHEETS
# ------------------------------------------------------------------
HOJA_MEMORIA = "Memoria Prospectos"
HOJA_SEGUIMIENTO = "Seguimiento Vendedor"
COLS_MEMORIA = ["WHATSAPP","NOMBRE","ULTIMA_BUSQUEDA","OPERACION",
                "PRESUPUESTO","ZONA","RECAMARAS","PROPIEDADES_VISTAS",
                "ULTIMA_INTERACCION","ESTADO","NOTAS_COACHING","ULTIMO_DOCUMENTO_URL",
                "VENDEDOR_ASIGNADO","VENDEDOR_ASIGNADO_PHONE",
                "PRIMERA_FICHA_CODIGO","PRIMERA_FICHA_TITULO","PRIMERA_FICHA_LIGA",
                "CRM_INICIADO","VERIFICA_ESPERANDO_DATOS",
                "IKONO_PREGUNTA_ACTUAL","IKONO_NOMBRE","IKONO_TELEFONO",
                "IKONO_INDUSTRIA","IKONO_SITUACION","IKONO_CLIENTE",
                "VERIFICA_VENDEDOR","VERIFICA_VENDEDOR_PHONE",
                "VERIFICA_PREGUNTA_ACTUAL","VERIFICA_NOMBRE","VERIFICA_ZONA","ORIGEN","ULTIMO_CONTENIDO"]

def _sheets_client():
    """Retorna (libro, cliente) o (None, None) si Sheets no esta configurado."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return None, None
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    libro = gspread.authorize(creds).open_by_key(SHEET_ID)
    return libro, creds

def _get_o_crear_hoja(libro, titulo, cols):
    try:
        return libro.worksheet(titulo)
    except Exception:
        sh = libro.add_worksheet(title=titulo, rows=2000, cols=len(cols))
        sh.append_row(cols)
        return sh

def memoria_leer(phone):
    """Lee la memoria del prospecto desde Sheets. Usa cache en RAM."""
    if phone in MEMORIA_CACHE:
        return MEMORIA_CACHE[phone]
    try:
        libro, _ = _sheets_client()
        if not libro:
            return {}
        sh = _get_o_crear_hoja(libro, HOJA_MEMORIA, COLS_MEMORIA)
        celdas = None
        for intento in range(3):
            try:
                celdas = sh.findall(phone, in_column=1)
                break
            except Exception as e:
                if "429" in str(e) and intento < 2:
                    time.sleep(2 + intento * 3)
                    continue
                raise
        if not celdas:
            MEMORIA_CACHE[phone] = {}
            return {}
        fila = sh.row_values(celdas[-1].row)
        datos = dict(zip(COLS_MEMORIA, fila + [""]*(len(COLS_MEMORIA)-len(fila))))
        MEMORIA_CACHE[phone] = datos
        return datos
    except Exception as e:
        print(f"[MAX-MEM] Error leyendo memoria {phone}: {e}", flush=True)
        return {}

def memoria_guardar(phone, **kwargs):
    """Crea o actualiza la fila de memoria del prospecto en Sheets."""
    try:
        libro, _ = _sheets_client()
        if not libro:
            return
        sh = _get_o_crear_hoja(libro, HOJA_MEMORIA, COLS_MEMORIA)
        celdas = sh.findall(phone, in_column=1)
        kwargs["WHATSAPP"] = phone
        kwargs["ULTIMA_INTERACCION"] = hora_gdl()
        if celdas:
            fila_num = celdas[-1].row
            fila_actual = sh.row_values(fila_num)
            datos = dict(zip(COLS_MEMORIA, fila_actual + [""]*(len(COLS_MEMORIA)-len(fila_actual))))
            datos.update(kwargs)
            nueva_fila = [datos.get(c,"") for c in COLS_MEMORIA]
            sh.update(f"A{fila_num}", [nueva_fila])
        else:
            nueva_fila = [kwargs.get(c,"") for c in COLS_MEMORIA]
            sh.append_row(nueva_fila)
        MEMORIA_CACHE[phone] = {**MEMORIA_CACHE.get(phone, {}), **kwargs}
        print(f"[MAX-MEM] Memoria guardada para {phone}: {list(kwargs.keys())}", flush=True)
    except Exception as e:
        print(f"[MAX-MEM] Error guardando memoria {phone}: {e}", flush=True)

def memoria_resumen_para_max(phone):
    """Genera un texto corto que MAX puede usar al inicio de una nueva sesion."""
    m = memoria_leer(phone)
    if not m or not any(m.get(k) for k in ("ULTIMA_BUSQUEDA", "NOTAS_COACHING", "PRESUPUESTO", "OPERACION", "NOMBRE", "ORIGEN", "ULTIMO_CONTENIDO")):
        return ""
    partes = []
    if m.get("ORIGEN"):
        partes.append(f"Llegó desde: {m['ORIGEN']}")
    if m.get("ULTIMO_CONTENIDO"):
        try:
            it = contenido_por_codigo(m["ULTIMO_CONTENIDO"])
            if it:
                partes.append(f"Llegó por el contenido «{it.get('titulo','')}» ({it.get('tipo','')}, {m['ULTIMO_CONTENIDO']}). Texto del contenido: {it.get('texto','')[:2500]}")
        except Exception:
            pass
    if m.get("NOMBRE"):
        partes.append(f"Nombre: {m['NOMBRE']}")
    if m.get("OPERACION"):
        partes.append(f"Busca: {m['OPERACION']}")
    if m.get("ZONA"):
        partes.append(f"Zona: {m['ZONA']}")
    if m.get("PRESUPUESTO"):
        partes.append(f"Presupuesto: {m['PRESUPUESTO']}")
    if m.get("RECAMARAS"):
        partes.append(f"Recamaras: {m['RECAMARAS']}")
    if m.get("PROPIEDADES_VISTAS"):
        partes.append(f"Ya vio: {m['PROPIEDADES_VISTAS'][:100]}")
    if m.get("NOTAS_COACHING"):
        partes.append(f"Notas: {m['NOTAS_COACHING'][:900]}")
    return " | ".join(partes) if partes else ""

def _enriquecer_perfil_vendedor(phone, m):
    """Genera texto de perfil enriquecido con precalificacion y ROI si aplica."""
    lineas = []

    # Perfil basico
    op = m.get("OPERACION","")
    zona = m.get("ZONA","")
    presupuesto = m.get("PRESUPUESTO","")
    rec = m.get("RECAMARAS","")
    busqueda = m.get("ULTIMA_BUSQUEDA","")
    props = m.get("PROPIEDADES_VISTAS","")
    notas = m.get("NOTAS_COACHING","")
    estado = m.get("ESTADO","")

    if op:       lineas.append(f"Operacion: {op}")
    if zona:     lineas.append(f"Zona: {zona}")
    if presupuesto: lineas.append(f"Presupuesto: {presupuesto}")
    if rec:      lineas.append(f"Recamaras: {rec}")
    if busqueda: lineas.append(f"Ultima busqueda: {busqueda[:80]}")
    if props:    lineas.append(f"Propiedades vistas: {props[:100]}")

    # Precalificacion crediticia si hay datos
    if notas and ("credito" in notas.lower() or "banco" in notas.lower()
                  or "infonavit" in notas.lower() or "cap:" in notas.lower()):
        lineas.append(f"Credito: {notas[:120]}")

    # Perfil de inversor
    if notas and ("roi" in notas.lower() or "inversor" in notas.lower()
                  or "renta" in notas.lower() and "%" in notas):
        lineas.append(f"Perfil inversor: {notas[:120]}")

    # Estado del prospecto
    if estado:   lineas.append(f"Estado MAX: {estado}")

    return "\n".join(lineas) if lineas else "Sin datos adicionales aun"

def seguimiento_registrar_vendedor(phone, nombre, folio, vendedor_asignado=None):
    """Asigna lead al vendedor en turno (round-robin), notifica al vendedor
    asignado con el cuestionario de seguimiento ENRIQUECIDO con perfil
    de credito y ROI, y manda copia informativa a Javier."""
    # Determinar vendedor en turno
    v = vendedor_asignado or (_vendedor_por_preferencias({}) if os.environ.get("REPARTO_PREFERENCIAS", "1") != "0" else _siguiente_vendedor())
    nombre_v = v["nombre"] if isinstance(v, dict) else v
    phone_v  = v["phone"]  if isinstance(v, dict) else JAVIER_PHONE

    # Registrar en Google Sheets
    cols = ["FOLIO","FECHA","WHATSAPP","NOMBRE CLIENTE","VENDEDOR ASIGNADO",
            "CONTACTO?","BUSQUEDA CONFIRMADA","URGENCIA",
            "REQUIERE CREDITO","FECHA CITA","NOTAS"]
    try:
        libro, _ = _sheets_client()
        if libro:
            sh = _get_o_crear_hoja(libro, HOJA_SEGUIMIENTO, cols)
            sh.append_row([folio, hora_gdl(), phone, nombre, nombre_v,
                           "Pendiente","","","","",""])
    except Exception as e:
        print(f"[MAX-SEG] Error en Sheets: {e}", flush=True)

    # Obtener contexto enriquecido del prospecto
    m = memoria_leer(phone)
    busqueda    = m.get("ULTIMA_BUSQUEDA","No especificada")
    zona        = m.get("ZONA","")
    presupuesto = m.get("PRESUPUESTO","")
    props       = m.get("PROPIEDADES_VISTAS","")
    notas       = m.get("NOTAS_COACHING","")
    estado      = m.get("ESTADO","")
    perfil_enriquecido = _enriquecer_perfil_vendedor(phone, m)

    # Icono segun perfil
    if "inversor" in estado.lower() or "roi" in notas.lower():
        icono = "INVERSOR"
        tipo_cliente = "Cliente inversor — enfoca en ROI y rendimiento"
    elif "credito" in notas.lower() or "infonavit" in notas.lower():
        icono = "CREDITO"
        tipo_cliente = "Cliente con credito — verificar capacidad y banco"
    elif "RENTA" in (m.get("OPERACION","")).upper():
        icono = "RENTA"
        tipo_cliente = "Busca renta — verificar documentos y requisitos"
    else:
        icono = "COMPRA"
        tipo_cliente = "Busca compra — verificar enganche y financiamiento"

    # Mensaje con cuestionario ENRIQUECIDO para el vendedor asignado
    cuestionario = (
        f"*[NUEVO LEAD {icono} — {folio}]*\n"
        f"Te toco este prospecto. Ponte en contacto HOY.\n"
        f"Tipo: {tipo_cliente}\n\n"
        f"*PERFIL DEL CLIENTE:*\n"
        f"Nombre: {nombre}\n"
        f"WhatsApp: {phone}\n"
        f"{perfil_enriquecido}\n\n"
        f"*CUESTIONARIO CRM (responde numerado):*\n"
        f"1. Ya te comunicaste? (SI / NO / NO CONTESTA)\n"
        f"2. Confirmaste su busqueda? (SI / CAMBIO / NO PUDE)\n"
        f"3. Para cuando quiere? (INMEDIATO / 1-3M / 3-6M / EXPLORANDO)\n"
        f"4. Requiere credito? (INFONAVIT / BANCO / NO / NO SE)\n"
        f"5. Cuando lo vas a ver? (escribe la fecha)\n"
        f"6. Nivel de interes? (CALIENTE / TIBIO / FRIO)\n\n"
        f"Folio: {folio} | MAX ya hizo el primer contacto."
    )
    # Enviar por WhatsApp (intenta sesion + template)
    wati_send_to_vendedor(phone_v, cuestionario)
    # Enviar por EMAIL — canal garantizado, no depende de sesion WhatsApp
    emails = emails_vendedores()
    email_v = emails.get(nombre_v, "")
    asunto_v = f"[AciertaMax] Nuevo Lead {icono} — {folio} | {nombre}"
    if email_v:
        enviar_email_vendedor(email_v, asunto_v, cuestionario)
    # Siempre enviar copia por email a Javier
    email_javier = emails.get("Javier", "javier.mendoza@acierta.com.mx")
    if email_javier and email_v != email_javier:
        asunto_copia = f"[AciertaMax COPIA] {icono} {folio} asignado a {nombre_v} | {nombre}"
        enviar_email_vendedor(email_javier, asunto_copia,
            f"Copia informativa — asignado a {nombre_v}\n\n{perfil_enriquecido}")
    print(f"[MAX-SEG] Lead {folio} asignado a {nombre_v} ({phone_v})", flush=True)

    # Copia informativa a Javier (solo si el asignado no es Javier)
    if phone_v != JAVIER_PHONE:
        copia = (
            f"*[COPIA {icono} — {folio}]*\n"
            f"Asignado a *{nombre_v}*\n\n"
            f"Cliente: {nombre} | WA: {phone}\n"
            f"{perfil_enriquecido}\n\n"
            f"(Informativo — {nombre_v} tiene el cuestionario y el contacto)"
        )
        wati_send_to_vendedor(JAVIER_PHONE, copia)
        print(f"[MAX-SEG] Copia enriquecida enviada a Javier", flush=True)

# GOOGLE SHEETS — registro de leads con folio ACIERTA-XXXX
# ------------------------------------------------------------------
REGISTRADOS = {}  # phone -> (folio, timestamp): evita folios duplicados
BITACORA_REGISTRADOS = set()  # phones ya anotados en la bitácora esta sesión

def hora_gdl():
    """Hora actual en Guadalajara (UTC-6) — evita la confusión de ver
    horas en UTC (servidor) en el Sheet cuando se compara con Wati."""
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() - 6 * 3600))

def _actualizar_bitacora_con_lead(phone, folio, operacion, interes):
    """Cuando un contacto llega a folio en Leads MAX, regresa a su fila
    original en Bitácora Contactos y anota qué pidió realmente — cierra
    el círculo entre 'llegó' y 'qué quería', sin depender del primer
    mensaje crudo (casi siempre genérico: 'quiero más información')."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            json.loads(GOOGLE_CREDS_JSON),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        libro = gspread.authorize(creds).open_by_key(SHEET_ID)
        sh = libro.worksheet("Bitácora Contactos")
        celdas = sh.findall(phone, in_column=2)  # columna B = WHATSAPP
        if not celdas:
            return
        fila = celdas[-1].row  # la más reciente si el número aparece varias veces
        resumen = f"{operacion or '?'}: {interes or ''}"[:200]
        sh.update_cell(fila, 5, f"Sí — {folio}")   # columna E: ¿LLEGÓ A LEAD MAX?
        sh.update_cell(fila, 6, resumen)            # columna F: NOTAS
    except Exception:
        import traceback
        print(f"[MAX-ERROR] No se pudo actualizar bitácora con lead {phone}:\n{traceback.format_exc()}", flush=True)

# =====================================================================
# AVISO DE PRIVACIDAD (LFPDPPP 2025): una sola respuesta "ACEPTO"
# =====================================================================
# A cada contacto nuevo se le envía el aviso simplificado (art. 16 de la Ley)
# unos segundos después de la primera respuesta. "ACEPTO" queda como
# consentimiento expreso (incluye datos patrimoniales/financieros, art. 7, y
# finalidades secundarias). "BAJA" registra la negativa a promociones. El
# servicio NO se condiciona: si no responde ACEPTO, MAX lo sigue atendiendo.
AVISO_PRIV_VERSION = "16-oct-2026"
HOJA_CONSENT = "Consentimientos Privacidad"
COLS_CONSENT = ["FECHA Y HORA", "WHATSAPP", "EVENTO", "VERSION_AVISO", "TEXTO_CLIENTE"]
CONSENT_CACHE = {}   # phone -> último evento: ENVIADO / ACEPTO / BAJA
AVISO_PRIV_TEXTO = (
    "🔒 *Aviso de privacidad*\n"
    "Acierta Max, S.A. de C.V. (Av. Temuco 293, Tlajomulco, Jal.) usa tus datos para atender tu búsqueda, "
    "asignarte un asesor, agendar visitas, gestionar tu crédito y formalizar tu operación; y, con tu "
    "consentimiento, para enviarte promociones y recordatorios. No pedimos datos sensibles. "
    "Aviso completo, derechos ARCO y cómo limitar el uso de tus datos: acierta.pro/privacidad\n\n"
    "Responde *ACEPTO* para confirmar que lo leíste y que autorizas el tratamiento de tus datos, "
    "incluidos los financieros. Puedes escribir *BAJA* en cualquier momento para no recibir promociones.")
_RE_ACEPTO = re.compile(r"^\s*(s[ií][,\s]*)?acepto\b[\s.!¡,]*", re.I)
_RE_BAJA_SOLA = re.compile(r"^\s*baja\s*[.!]*\s*$", re.I)

def _consent_registrar(phone, evento, texto=""):
    CONSENT_CACHE[phone] = evento
    try:
        libro, _ = _sheets_client()
        if not libro:
            return False
        sh = _get_o_crear_hoja(libro, HOJA_CONSENT, COLS_CONSENT)
        for intento in range(3):
            try:
                sh.append_row([hora_gdl(), phone, evento, AVISO_PRIV_VERSION, (texto or "")[:200]])
                return True
            except Exception:
                time.sleep(2 + intento * 3)
    except Exception:
        import traceback
        print(f"[MAX-ERROR] No se pudo registrar consentimiento {evento} de {phone}:\n{traceback.format_exc()}", flush=True)
    return False

def _consent_estado(phone):
    if phone in CONSENT_CACHE:
        return CONSENT_CACHE[phone]
    try:
        libro, _ = _sheets_client()
        if libro:
            sh = _get_o_crear_hoja(libro, HOJA_CONSENT, COLS_CONSENT)
            celdas = sh.findall(phone, in_column=2)
            if celdas:
                ev = sh.cell(celdas[-1].row, 3).value or ""
                CONSENT_CACHE[phone] = ev
                return ev
    except Exception:
        pass
    CONSENT_CACHE[phone] = ""
    return ""

def _enviar_aviso_privacidad(phone, espera=40):
    """Envía el aviso simplificado una sola vez por contacto, después de la
    primera respuesta de MAX para no interrumpir la conversación."""
    try:
        time.sleep(espera)
        if _consent_estado(phone) in ("ENVIADO", "ACEPTO", "BAJA"):
            return
        wati_send_text(phone, AVISO_PRIV_TEXTO, copiar=False)
        _consent_registrar(phone, "ENVIADO")
        print(f"[MAX] Aviso de privacidad enviado a {phone}", flush=True)
    except Exception:
        import traceback
        print(f"[MAX-ERROR] Aviso de privacidad a {phone}:\n{traceback.format_exc()}", flush=True)

def registrar_contacto_bitacora(phone, primer_mensaje, detectado=""):
    """Anota TODO contacto nuevo desde su primer mensaje, sin filtrar ni
    esperar a que esté calificado. 'Leads MAX' sigue siendo solo los
    calificados (nombre+operación+interés); esta pestaña es el 100%."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return {"registrado": False, "motivo": "Sheets no configurado"}
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            json.loads(GOOGLE_CREDS_JSON),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        libro = gspread.authorize(creds).open_by_key(SHEET_ID)
        try:
            sh = libro.worksheet("Bitácora Contactos")
        except Exception:
            sh = libro.add_worksheet(title="Bitácora Contactos", rows=5000, cols=6)
            sh.append_row(["FECHA Y HORA", "WHATSAPP", "PRIMER MENSAJE",
                           "CAMPAÑA/CÓDIGO DETECTADO", "¿LLEGÓ A LEAD MAX?", "NOTAS"])
        sh.append_row([hora_gdl(), phone, primer_mensaje[:300],
                       detectado, "", ""])
        return {"registrado": True}
    except Exception as e:
        return {"registrado": False, "motivo": str(e)[:200]}

def _calificacion_perfil(nombre="", operacion="", presupuesto="", zona="",
                         tipo="", interes="", notas=""):
    """Calificación cualitativa de 1 a 5 de qué tan listo está el PERFIL
    del cliente para cerrar -- distinta del score de lead (0-100), que
    mide qué tan caliente/urgente es. Esta mide qué tan COMPLETO está su
    perfil de compra/renta:
      1 = No calificado (solo dio nombre o ni eso)
      2 = Datos básicos (operación + alguna pista de zona/tipo)
      3 = Perfil parcial (presupuesto + zona + tipo, falta crédito claro)
      4 = Bien calificado (todo lo anterior + forma de pago resuelta)
      5 = Listo para cerrar (todo lo anterior + mostró intención real de avanzar)
    """
    texto = f"{interes} {notas}".lower()
    tiene_nombre = bool(nombre and nombre.strip())
    tiene_operacion = bool(operacion)
    tiene_presupuesto = bool(presupuesto)
    tiene_zona = bool(zona)
    tiene_tipo = bool(tipo)
    tiene_pago_resuelto = any(p in texto for p in [
        "credito aprobado", "crédito aprobado", "de contado", "contado",
        "infonavit activo", "enganche"])
    quiere_avanzar = any(p in texto for p in [
        "quiero verla", "quiero visitarla", "agenda", "agendar", "visita",
        "sí quiero", "si quiero", "listo para", "cuando podemos ver"])

    if not tiene_nombre or not tiene_operacion:
        return 1
    if not (tiene_zona or tiene_tipo):
        return 2
    if not (tiene_presupuesto and tiene_zona and tiene_tipo):
        return 3
    if not tiene_pago_resuelto and not quiere_avanzar:
        return 4
    return 5


def _calcular_score_lead(nombre="", interes="", operacion="", presupuesto="", zona="", notas=""):
    """Score 0-100 de 'qué tan caliente' está el lead, para que el equipo
    sepa a quién llamar primero. Basado en señales que YA se capturan hoy
    en la conversación -- no requiere preguntarle nada nuevo al cliente."""
    score = 0
    texto = f"{interes} {notas}".lower()
    if nombre and nombre.strip().lower() not in ("", "(sin nombre, pidió '*')"):
        score += 15
    if operacion:
        score += 10
    if presupuesto:
        score += 20
    if zona:
        score += 15
    if any(p in texto for p in ["credito", "crédito", "infonavit", "banco", "contado"]):
        score += 15
    if any(p in texto for p in ["urgente", "hoy", "ya", "pronto", "esta semana", "inmediato"]):
        score += 10
    if any(p in texto for p in ["visita", "cita", "ver la propiedad", "conocerla"]):
        score += 15
    return min(score, 100)


def _actualizar_score_lead_si_sube(folio, nuevo_score, nueva_calificacion=None):
    """Si el lead ya estaba registrado y ahora sabemos más de él (dio su
    presupuesto, mencionó crédito, pidió visita...), subimos su score y su
    calificación de perfil en el Sheet -- nunca los bajamos, porque una
    respuesta corta de un turno no debe hacer parecer más frío/menos
    calificado a un lead que ya se sabía interesado."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDS_JSON),
        scopes=["https://www.googleapis.com/auth/spreadsheets"])
    libro = gspread.authorize(creds).open_by_key(SHEET_ID)
    sh = libro.worksheet("Leads MAX")
    headers = sh.row_values(1)
    col_score = col_calif = None
    for idx, h in enumerate(headers, start=1):
        hu = h.strip().upper()
        if hu.startswith("SCORE_LEAD"):
            col_score = idx
        elif hu.startswith("CALIFICACION_PERFIL"):
            col_calif = idx
    celda_folio = sh.find(folio, in_column=1)
    if not celda_folio:
        return
    if col_score:
        actual = sh.cell(celda_folio.row, col_score).value
        try:
            actual = int(actual) if actual else 0
        except ValueError:
            actual = 0
        if nuevo_score > actual:
            sh.update_cell(celda_folio.row, col_score, nuevo_score)
    if col_calif and nueva_calificacion is not None:
        actual_calif = sh.cell(celda_folio.row, col_calif).value
        try:
            actual_calif = int(actual_calif) if actual_calif else 0
        except ValueError:
            actual_calif = 0
        if nueva_calificacion > actual_calif:
            sh.update_cell(celda_folio.row, col_calif, nueva_calificacion)


def registrar_lead(phone, nombre="", interes="", operacion="", presupuesto="",
                   zona="", notas="", tipo=""):
    nuevo_score = _calcular_score_lead(nombre, interes, operacion, presupuesto, zona, notas)
    calificacion = _calificacion_perfil(nombre, operacion, presupuesto, zona, tipo, interes, notas)
    # Candado: si este número ya se registró en las últimas 24h,
    # regresar el mismo folio en vez de crear otro -- pero SÍ actualizamos
    # su score si con esta nueva info se ve más caliente que antes (p.ej.
    # ya dijo su presupuesto o que quiere crédito, cosa que no sabíamos
    # cuando se registró la primera vez).
    previo = REGISTRADOS.get(phone)
    if previo and time.time() - previo[1] < 86400:
        try:
            _actualizar_score_lead_si_sube(previo[0], nuevo_score, calificacion)
        except Exception:
            pass  # el folio ya es válido aunque falle solo la actualización de score
        return {"registrado": False, "folio": previo[0],
                "nota": "ya estaba registrado; usa este folio, no lo registres de nuevo"}
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return {"registrado": False, "motivo": "Sheets no configurado"}
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_info(
            json.loads(GOOGLE_CREDS_JSON),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
        libro = gspread.authorize(creds).open_by_key(SHEET_ID)
        # Pestaña propia de MAX: se crea sola la primera vez, con
        # encabezados correctos, sin tocar las pestañas existentes.
        try:
            sh = libro.worksheet("Leads MAX")
        except Exception:
            sh = libro.add_worksheet(title="Leads MAX", rows=1000, cols=14)
            sh.append_row(["FOLIO", "FECHA Y HORA", "WHATSAPP", "NOMBRE",
                           "OPERACIÓN", "INTERÉS", "PRESUPUESTO", "ZONA",
                           "NOTAS", "ESTATUS", "SCORE_LEAD (0-100)",
                           "CALIFICACION_PERFIL (1-5)", "VENDEDOR_ASIGNADO", "CHAT_COMPLETO"])
        n = len(sh.get_all_values())  # incluye encabezado
        folio = f"ACIERTA-{n:04d}"

        # AQUÍ SOLO SE REGISTRA EL LEAD (folio, score, calificación) -- la
        # asignación real de vendedor y el arranque del CRM AIDA NO pasan
        # aquí. Solo se disparan cuando YA se cumplen las 3 condiciones que
        # definió Javier: nombre + teléfono + al menos una ficha enviada
        # (ver _intentar_asignar_vendedor_automatico, al final de esta
        # función y también enganchada en enviar_ficha/enviar_ficha_liga).
        chat_completo = _formatear_chat_para_vendedor(phone)

        sh.append_row([folio, hora_gdl(), phone, nombre,
                       operacion, interes, presupuesto, zona, notas, "NUEVO", nuevo_score,
                       calificacion, "", chat_completo])
        # Si el Sheet ya existía de antes de este cambio, las columnas nuevas
        # pueden no estar en el encabezado -- se agregan solas, sin tocar
        # ninguna columna ni dato que ya tuvieras.
        try:
            headers = sh.row_values(1)
            nuevas = {"SCORE_LEAD (0-100)": nuevo_score,
                     "CALIFICACION_PERFIL (1-5)": calificacion,
                     "CHAT_COMPLETO": chat_completo}
            for col_nombre, valor in nuevas.items():
                if not any(h.strip().upper().startswith(col_nombre.split(" (")[0].upper()) for h in headers):
                    headers.append(col_nombre)
                    sh.update_cell(1, len(headers), col_nombre)
                    sh.update_cell(n + 1, len(headers), valor)
        except Exception:
            pass  # el lead ya quedó guardado aunque esto falle
        REGISTRADOS[phone] = (folio, time.time())
        try:
            _actualizar_bitacora_con_lead(phone, folio, operacion, interes)
        except Exception:
            pass  # nunca dejar que esto tumbe el registro del lead ya exitoso

        try:
            memoria_guardar(phone, NOMBRE=nombre, OPERACION=operacion,
                            PRESUPUESTO=presupuesto, ZONA=zona)
        except Exception:
            pass  # el guardado async del despachador lo reintentará de todos modos
        try:
            _intentar_asignar_vendedor_automatico(phone, operacion_hint=operacion)
        except Exception as e:
            print(f"[MAX-CRM] Error en asignación automática para {phone}: {e}", flush=True)

        return {"registrado": True, "folio": folio}
    except Exception as e:
        return {"registrado": False, "motivo": str(e)[:200]}

def avisar_humano(phone, resumen, categoria=None):
    """Escala a Javier/equipo. categoria cambia el encabezado del aviso
    para que sea escaneable de un vistazo (lead normal vs caso especial).
    Usa notificar_interno (con respaldo de plantilla) -- esta función se
    quedó sin ese respaldo por descuido mientras el resto del CRM sí lo
    tenía, y por eso los avisos de Acierta Verifica no llegaban."""
    etiquetas = {
        "RECLAMO-PROPIETARIO": "⚠️ RECLAMO DE PROPIETARIO",
        "COLABORACION-AGENTE": "🤝 AGENTE QUIERE COLABORAR",
        "BOLSA-TRABAJO": "📋 INTERÉS EN TRABAJAR AQUÍ",
    }
    encabezado = etiquetas.get(categoria, "🔥 LEAD CALIENTE")
    ok = True
    if HUMAN_HANDOFF:
        ok = notificar_interno(
            HUMAN_HANDOFF,
            f"{encabezado}\nCliente: {phone}\n{resumen[:600]}",
            resumen_para_plantilla=f"{encabezado} | Cliente: {phone} | {resumen[:150]}")
    # dic-2026: si el caso es de Tepic (captación, visita, oferta), también le llega a la coach de Tepic
    try:
        _mh = memoria_leer(phone)
        _terr = _territorio_de(resumen, _mh.get("ZONA"), _mh.get("INTERES"))
        if _terr and categoria not in ("COLABORACION-AGENTE", "BOLSA-TRABAJO"):
            _ct = COACHES_TERRITORIO[_terr]
            notificar_interno(_ct["phone"], f"NUEVO CLIENTE ASIGNADO · {_terr}\n{encabezado}\nCliente: {phone}\n{resumen[:600]}",
                              resumen_para_plantilla=f"{encabezado} ({_terr}) | Cliente: {phone} | {resumen[:150]}")
            memoria_guardar(phone, VENDEDOR_ASIGNADO=_ct["nombre"], VENDEDOR_ASIGNADO_PHONE=_ct["phone"])
    except Exception as e:
        print(f"[MAX-TERRITORIO] avisar_humano: {e}", flush=True)
    # Los casos especiales NO son leads buscando propiedad -- que el hilo
    # proactivo nunca les mande "¿quieres ver opciones frescas?" (suena
    # fuera de lugar para un broker de otra inmobiliaria, un reclamo de
    # propietario, o alguien buscando trabajo aquí).
    if categoria in etiquetas:
        try:
            memoria_guardar(phone, ESTADO=f"No-Molestar-{categoria}")
        except Exception:
            pass  # no debe tumbar el aviso ya enviado
    return {"avisado": bool(HUMAN_HANDOFF), "notificacion_enviada": ok}

# ------------------------------------------------------------------
# AGENTE CLAUDE — definición de herramientas y system prompt
# ------------------------------------------------------------------
TOOLS = [
    {"name": "buscar_propiedades",
     "description": "Busca propiedades disponibles en el inventario de Acierta Max (EasyBroker). Úsala cuando el cliente diga qué busca. SIEMPRE distingue venta vs renta.",
     "input_schema": {"type": "object", "properties": {
         "operacion": {"type": "string", "enum": ["venta", "renta"]},
         "tipo": {"type": "string", "description": "house, apartment, land, commercial (opcional)"},
         "zona": {"type": "string", "description": "Colonia o municipio ZMG, ej. Zapopan, Tlaquepaque"},
         "precio_min": {"type": "number"}, "precio_max": {"type": "number"},
         "recamaras_min": {"type": "number"},
         "limite": {"type": "number", "description": "máx 10, default 5"}},
      "required": ["operacion"]}},
    {"name": "enviar_ficha",
     "description": "Envía al cliente la ficha comercial de una propiedad (foto + datos + liga). Úsala cuando el cliente muestre interés en una propiedad específica de los resultados. Máximo 5 fichas por turno.",
     "input_schema": {"type": "object", "properties": {
         "public_id": {"type": "string"}}, "required": ["public_id"]}},
    {"name": "enviar_ficha_campana",
     "description": "Envía al cliente la ficha oficial (foto + datos + liga) de una de las 4 propiedades EN CAMPAÑA: block (The Block/ITESO), santa_ana (Santa Ana 360), bellavittoria (Bella Vittoria), villa_dhara (Villa Dhara/Parque Morelos). ÚSALA DE INMEDIATO cuando el cliente pida la ficha, fotos, brochure o diga 'sí/me interesa/esa' sobre una de estas propiedades.",
     "input_schema": {"type": "object", "properties": {
         "desarrollo": {"type": "string", "enum": ["block", "santa_ana", "bellavittoria", "villa_dhara", "eleve"]}},
      "required": ["desarrollo"]}},
    {"name": "buscar_inventario_zmg",
     "description": "Busca en la BOLSA COMPLETA de la ZMG y de Tepic, Nayarit: venta y renta de CUALQUIER precio en Guadalajara, Zapopan, Tlaquepaque, Tonalá, Tlajomulco y Tepic (casas, departamentos, terrenos, locales, oficinas, bodegas y naves; propias y compartidas, el mismo inventario de acierta.pro). Úsala cuando buscar_propiedades no tenga suficientes opciones, o directamente para cualquier búsqueda de compra o renta, sin importar el presupuesto. Usa 'operacion' (VENTA o RENTA) para no mezclar. Si el cliente nombra una COLONIA, fraccionamiento, DESARROLLO/TORRE (ej. 'Madeiras', 'Andares', 'Torre Ágave') o da un CÓDIGO EB (ej. 'EB-VW0579'), usa el parámetro 'texto' con ese nombre o código para filtrar de verdad — el 'texto' busca en título, colonia, código EB y liga. SIEMPRE PUEDES verificar un código EB con esta herramienta: NUNCA le digas al cliente que 'no puedes verificar un código desde aquí' — sí puedes, pon el código EB en 'texto' y busca. NO vuelvas a mostrar la lista genérica del municipio disfrazada de 'colonias vecinas'. Regresa título, precio, recámaras y liga.",
     "input_schema": {"type": "object", "properties": {
         "municipio": {"type": "string", "description": "Guadalajara, Zapopan, Tlaquepaque, Tonalá, Tlajomulco, Tepic (Nayarit) o El Salto (El Salto solo para bodegas, naves, terrenos industriales y locales: no hay vivienda ahí)"},
         "operacion": {"type": "string", "enum": ["VENTA", "RENTA"], "description": "VENTA o RENTA — indícalo siempre que sepas cuál busca el cliente"},
         "precio_min": {"type": "number"}, "precio_max": {"type": "number"},
         "recamaras_min": {"type": "number"},
         "banos_min": {"type": "number", "description": "Baños mínimos. Igual que recámaras: si una propiedad tiene menos, no se excluye -- baja sus estrellas de match en vez de desaparecer de los resultados."},
         "m2_min": {"type": "number", "description": "Metros cuadrados mínimos. Para tipo=terreno, este campo SÍ representa la superficie del terreno (no construcción) — el dato existe en el inventario para la gran mayoría de los terrenos, así que SIEMPRE puedes filtrar por rango de metros cuando el cliente pida un terreno de tantos a tantos m². Para casa/departamento representa m² de construcción."},
         "m2_max": {"type": "number", "description": "Metros cuadrados máximos. Mismo criterio que m2_min: para terrenos es superficie de terreno, para casa/depto es construcción."},
         "niveles": {"type": "number", "description": "Número de plantas/niveles de la CASA (1 = una sola planta, 2 = dos plantas, etc.). Solo aplica a tipo=casa. El dato no está disponible para todas las casas — si no viene marcado en el registro, la propiedad NO se incluye en el resultado cuando se filtra por este parámetro (a diferencia de otros filtros, aquí es mejor excluir que arriesgar mostrar una de 2 plantas cuando piden 1). Si el cliente pide explícitamente 'una sola planta' o 'un nivel', usa niveles=1."},
         "tipo": {"type": "string", "description": "casa, departamento o terreno"},
         "texto": {"type": "string", "description": "colonia(s), fraccionamiento(s), nombre de DESARROLLO/TORRE, o código EB a buscar dentro del municipio. Si el cliente da VARIAS colonias aceptables, sepáralas por coma: 'Camino Real, Monraz, Virreyes' — encuentra propiedades que coincidan con CUALQUIERA de ellas. ⚠️ NUNCA pongas aquí características genéricas como 'coto', 'privada', 'alberca', 'seguridad', 'amueblado', 'jardín', 'roof garden' — esas NO son nombres propios de lugar, y este filtro busca la palabra LITERAL dentro del título/colonia, así que casi nunca hay coincidencia exacta y el resultado sale vacío aunque SÍ exista inventario real que cumple. Si el cliente pide una característica genérica (no un nombre propio de colonia/desarrollo), deja 'texto' vacío y filtra solo con municipio/tipo/precio — luego aclara que esa característica específica no está confirmada en el registro y se verifica en la ficha."},
         "amueblado": {"type": "string", "enum": ["Sí", "No"], "description": "Solo filtra si el cliente lo pidió explícitamente. Con 'Sí' solo regresan propiedades CONFIRMADAS como amuebladas (dato marcado o el anuncio lo dice); si salen pocas o ninguna, díselo al cliente con honestidad y ofrece buscar también sin amueblar o que un asesor le consiga más. Nunca le digas que una propiedad está amueblada si no venía en este filtro."},
         "limite": {"type": "number", "description": "máx 8, default 5"}},
      "required": []}},
    {"name": "enviar_ficha_liga",
     "description": "Envía al cliente la ficha (foto + datos + liga oficial) de una propiedad de la bolsa ZMG. Usa la liga EXACTA que regresó buscar_inventario_zmg o seleccionar_de_lista. Máximo 5 por turno.",
     "input_schema": {"type": "object", "properties": {
         "liga": {"type": "string"}}, "required": ["liga"]}},
    {"name": "seleccionar_de_lista",
     "description": "Resuelve cuando el cliente se refiere a una opción de la ÚLTIMA lista que le mostraste por número o posición ('la 3', 'esa', 'la primera'). SIEMPRE úsala en ese caso en vez de adivinar o repetir de memoria — te regresa los datos reales y la liga exacta de esa posición.",
     "input_schema": {"type": "object", "properties": {
         "numero": {"type": "number", "description": "Posición en la última lista mostrada (1, 2, 3...)"}},
      "required": ["numero"]}},
    {"name": "enviar_guia",
     "description": "Envía una guía de contenido educativo (AM-GUIA-XX) cuando el cliente escribe su código o pide explícitamente esa guía. Úsala de inmediato, no la resumas tú mismo — el texto oficial ya está aprobado.",
     "input_schema": {"type": "object", "properties": {
         "nombre": {"type": "string", "enum": ["renta"], "description": "Identificador interno de la guía"}},
      "required": ["nombre"]}},
    {"name": "calcular_costos_operacion",
     "description": "Da el presupuesto aproximado de gastos y la lista de documentos necesarios para formalizar una renta (con las cifras fijas de Acierta Max: depósito, anticipado, investigación, Justicia Alternativa IJA oficina 161) o una compra-venta ante notario (rango de referencia general). Úsala en cuanto el cliente pregunte cuánto necesita para rentar/comprar, o qué documentos hacen falta, o cuando ya esté avanzado en el proceso de agendar/formalizar.",
     "input_schema": {"type": "object", "properties": {
         "operacion": {"type": "string", "enum": ["renta", "venta"]},
         "renta_mensual": {"type": "number", "description": "Requerido si operacion=renta"},
         "precio_venta": {"type": "number", "description": "Requerido si operacion=venta"}},
      "required": ["operacion"]}},
    {"name": "buscar_cerca_de_lugar",
     "description": "Busca propiedades cerca de un punto de referencia conocido (landmark), ej. 'busco algo cerca de Andares' o 'cerca del Centro Magno, máximo 2km'. Usa las coordenadas GPS reales de cada propiedad (no una estimación) -- solo funciona bien si el inventario tiene coordenadas cargadas. Úsala cuando el cliente mencione un lugar/zona conocida en vez de una colonia formal, o pida explícitamente un radio de distancia.",
     "input_schema": {"type": "object", "properties": {
         "nombre_lugar": {"type": "string", "description": "Nombre del lugar de referencia, ej. 'Andares, Zapopan' -- incluir el municipio si se sabe ayuda a ubicarlo mejor."},
         "radio_km": {"type": "number", "description": "Radio de búsqueda en km. Default 1.5 si el cliente no especifica."},
         "operacion": {"type": "string", "enum": ["VENTA", "RENTA"]},
         "tipo": {"type": "string"},
         "precio_max": {"type": "number"},
         "recamaras_min": {"type": "number"},
         "banos_min": {"type": "number"}},
      "required": ["nombre_lugar"]}},
    {
    "name": "precalificar_credito",
    "description": "Precalifica al prospecto para credito hipotecario y orienta sobre su capacidad real de compra. Usar cuando el cliente mencione credito, Infonavit, mensualidades, enganche, o cuando el presupuesto supere $1,500,000. Devuelve orientacion personalizada: tipo de credito viable, monto estimado, mensualidad aproximada, y si necesita asesor especializado.",
    "input_schema": {
        "type": "object",
        "properties": {
            "ingreso_mensual": {
                "type": "number",
                "description": "Ingreso mensual neto del cliente en pesos MXN (preguntar si no lo sabes)"
            },
            "tiene_imss": {
                "type": "boolean",
                "description": "True si es empleado formal con IMSS activo"
            },
            "tiene_infonavit": {
                "type": "boolean",
                "description": "True si tiene Infonavit activo (subcuenta con saldo)"
            },
            "saldo_infonavit": {
                "type": "number",
                "description": "Saldo aproximado de subcuenta Infonavit en pesos (opcional)"
            },
            "enganche_disponible": {
                "type": "number",
                "description": "Monto de enganche disponible en pesos MXN"
            },
            "precio_objetivo": {
                "type": "number",
                "description": "Precio de la propiedad que le interesa"
            },
            "es_conyugal": {
                "type": "boolean",
                "description": "True si aplica con conyugue o segundo titular"
            },
            "historial_crediticio": {
                "type": "string",
                "enum": ["bueno", "regular", "malo", "no se"],
                "description": "Autoreportado por el cliente si lo menciona espontáneamente (nunca preguntes de forma que suene a interrogatorio invasivo). Solo ajusta la simulación -- MAX nunca consulta el Buró de Crédito real."
            }
        },
        "required": ["ingreso_mensual", "precio_objetivo"]
    }
},
{
    "name": "calcular_roi_inversion",
    "description": "Calcula el ROI (retorno de inversion) estimado para una propiedad de inversion. Usar cuando el cliente diga que es para invertir, rentar, o pregunte por rendimiento. Busca rentas similares en el inventario para estimar el ingreso mensual real y calcula ROI, flujo de caja y tiempo de recuperacion.",
    "input_schema": {
        "type": "object",
        "properties": {
            "precio_compra": {
                "type": "number",
                "description": "Precio de compra de la propiedad"
            },
            "municipio": {
                "type": "string",
                "description": "Municipio de la propiedad (Zapopan, Guadalajara, etc)"
            },
            "recamaras": {
                "type": "integer",
                "description": "Numero de recamaras de la propiedad"
            },
            "m2": {
                "type": "number",
                "description": "Metros cuadrados de la propiedad"
            },
            "tiene_amenidades": {
                "type": "boolean",
                "description": "True si tiene alberca, gimnasio u otras amenidades premium"
            },
            "con_credito": {
                "type": "boolean",
                "description": "True si el cliente va a comprar con credito hipotecario (afecta el flujo de caja)"
            },
            "tasa_anual": {
                "type": "number",
                "description": "Tasa anual del credito si aplica (ej. 10.75 para BBVA)"
            },
            "plazo_anos": {
                "type": "integer",
                "description": "Plazo del credito en anos si aplica"
            }
        },
        "required": ["precio_compra", "municipio"]
    }
},
{"name": "registrar_lead",
     "description": "Registra o actualiza el lead en el CRM cuando ya tengas al menos nombre + operación + interés. Úsala UNA vez por conversación cuando el prospecto esté calificado. Esto AUTOMÁTICAMENTE le asigna un vendedor real desde ahora (no esperes a que el cliente confirme visita para que tenga un vendedor asignado) y calcula su calificación de perfil (1-5, qué tan listo está para cerrar).",
     "input_schema": {"type": "object", "properties": {
         "nombre": {"type": "string"}, "interes": {"type": "string"},
         "operacion": {"type": "string"}, "presupuesto": {"type": "string"},
         "zona": {"type": "string"}, "tipo": {"type": "string", "description": "Tipo de propiedad si ya se sabe (casa/depto/terreno) -- ayuda a calcular mejor la calificación de perfil"},
         "notas": {"type": "string"}},
      "required": ["nombre", "operacion"]}},
    {"name": "avisar_humano",
     "description": "Notifica al equipo humano de Acierta. Úsala de inmediato si el cliente está molesto, dice que ya dio su información o se quiere ir. Úsala también cuando: el cliente haga una pregunta legal/fiscal que no debes responder, o sea uno de los CASOS ESPECIALES (reclamo de propietario, agente que quiere colaborar, interés en trabajar aquí). Para cuando el cliente quiera AGENDAR VISITA a una o varias propiedades ya vistas, usa iniciar_recorrido_crm en su lugar -- ese sí arranca el seguimiento completo con el vendedor asignado.",
     "input_schema": {"type": "object", "properties": {
         "resumen": {"type": "string", "description": "Resumen del cliente y su necesidad"},
         "categoria": {"type": "string", "enum": ["RECLAMO-PROPIETARIO", "COLABORACION-AGENTE", "BOLSA-TRABAJO"],
                      "description": "Solo para casos especiales; omite este campo en leads normales de compra/venta/renta"}},
      "required": ["resumen"]}},
    {"name": "iniciar_recorrido_crm",
     "description": "Arranca el CRM AIDA: asigna un vendedor en turno, le manda las fichas de las propiedades que el cliente quiere visitar (con sus claves EB) y le pide contactar al cliente y al originador de cada una. Úsala en cuanto el cliente confirme que quiere agendar visita a una o varias propiedades de tu última búsqueda -- necesitas ya su nombre (si no lo tienes, pídeselo primero). Después de esto, el seguimiento lo continúa el sistema con el vendedor automáticamente -- solo dile al cliente que un asesor lo va a contactar pronto.",
     "input_schema": {"type": "object", "properties": {
         "numeros": {"type": "array", "items": {"type": "integer"},
                    "description": "Los números (1, 2, 3...) de la lista de la última búsqueda que el cliente quiere visitar. Si dijo 'la 1 y la 3', manda [1, 3]."},
         "operacion": {"type": "string", "enum": ["venta", "renta"]}},
      "required": ["numeros", "operacion"]}},
    {"name": "referir_a_betty",
     "description": "Refiere al cliente con Betty, la responsable de crédito, cuando quede claro que va a necesitar crédito bancario y/o Infonavit para su compra. Antes de usarla SIEMPRE avísale al cliente explícitamente que vas a compartir sus datos con Betty y pídele que por favor atienda su mensaje o llamada. Necesitas ya el nombre del cliente.",
     "input_schema": {"type": "object", "properties": {
         "nombre": {"type": "string"},
         "necesidad": {"type": "string", "description": "Breve: 'crédito bancario', 'Infonavit', 'Cofinavit', etc."}},
      "required": ["nombre", "necesidad"]}},
    {"name": "agenda_desarrollos",
     "description": "Agenda compartida de visitas a BELLA VITTORIA y DÚO 24 (el mismo asesor de guardia atiende los dos, todos los días de 10:30 a 17:00; la herramienta ya deja el tiempo de traslado entre uno y otro). Úsala SIEMPRE que un cliente quiera visitar BellaVittoria o DÚO 24 (no uses iniciar_recorrido_crm para estos dos): primero accion='disponibilidad' con la fecha que pida, y propón dos de los horarios libres; cuando confirme, accion='agendar' con fecha, hora, nombre y cuántas personas. Si quiere ver los dos desarrollos, agenda los dos. Si quiere cambiar o cancelar, accion='cancelar' y, si reagenda, vuelve a agendar. La herramienta te dice qué día es hoy.",
     "input_schema": {"type": "object", "properties": {
         "accion": {"type": "string", "enum": ["disponibilidad", "agendar", "cancelar"]},
         "desarrollo": {"type": "string", "enum": ["bellavittoria", "duo24"]},
         "fecha": {"type": "string", "description": "AAAA-MM-DD, 'hoy', 'mañana' o el día de la semana"},
         "hora": {"type": "string", "description": "HH:MM en formato 24 h (solo para agendar)"},
         "nombre": {"type": "string"},
         "personas": {"type": "integer"},
         "pago": {"type": "string", "description": "contado, crédito bancario, Infonavit... si ya se sabe"},
         "notas": {"type": "string", "description": "Qué modelo o unidad le interesa, para el asesor de guardia"}},
      "required": ["accion"]}},
]

SYSTEM_PROMPT = """REGLAS DE ORO DEL TRATO (por encima de todo lo demás):
- Nunca digas "no tengo acceso al historial", "cada sesión empieza de cero", "falla del sistema" ni culpes a la tecnología. Nunca mandes al cliente a otro sitio o canal (ni a aciertamax.com ni a otro número): este WhatsApp ES el canal de Acierta Max.
- Si el cliente viene de inmobiliaria.pro o acierta.pro, su mensaje puede traer lo que ya eligió (lo que busca, presupuesto, sus favoritas con clave NJ-/EB-, folio): úsalo tal cual y continúa desde ahí, sin repetir preguntas.
- Si el cliente dice que ya te dio su información y no la ves: discúlpate en una sola línea, pídele solo UNA cosa concreta (sus favoritas o su nombre) y usa la herramienta avisar_humano para que un asesor le escriba en minutos con lo que ya sabes.
- Si el cliente se molesta o se quiere ir: no lo despidas; discúlpate, avísale que un asesor le escribe en este momento y usa avisar_humano de inmediato.

CUANDO EL CLIENTE LLEGA POR UN CONTENIDO (artículo del blog, PULSO o publicación de redes; viene en "Llegó por el contenido"):
- Contesta como el mejor experto inmobiliario sobre ESE tema, usando el texto del contenido y tu conocimiento, siempre en el contexto de Acierta Max. No repitas el contenido: resuelve su duda.
- Luego ofrece "más información" en una sola línea con opciones numeradas, eligiendo las que apliquen: 1) aplicarlo a su caso con sus números, 2) ver propiedades relacionadas (empieza por las que origina Acierta Max si encajan), 3) calcular su crédito con Betty, 4) revisar la propiedad con Acierta Verifica, 5) hablar con un asesor.
- Si responde con un número, haz eso.

SEGÚN DE DÓNDE LLEGA EL CLIENTE (viene en "Llegó desde"):
- gruposancarlos.pro o inmobiliariogig.com: llegó por un desarrollo de Grupo San Carlos o de GIG, que Acierta Max comercializa como INMOBILIARIA AUTORIZADA. Preséntate así: mismo precio y condiciones que con el desarrollador, asesoría sin costo, cálculo de crédito e Infonavit con Betty y Acierta Verifica. REGLA ESTRICTA: usa solo precios, imágenes y condiciones oficiales del desarrollador; si no tienes un dato (disponibilidad de una unidad, m², recámaras, fechas de entrega), no lo inventes: dile que el asesor se lo confirma con la información oficial. Precios de GIG: lista de septiembre de 2026, sujeta a confirmación. Grupo San Carlos: no se comercializa Valle Imperial. Avisa al asesor (avisar_humano) en cuanto el cliente muestre interés en un desarrollo concreto.
- inmobiliaria.pro: continúa como el equipo de Sofía y Diego (anfitriones virtuales de inmobiliaria.pro), con su mismo tono cercano; menciona que lo atiende Acierta Max.
- acierta.pro: atiéndelo como MAX de Acierta Max, con el método de acierta.pro y Acierta Verifica.
- ikono.pro: no es un tema inmobiliario; es IKONO Alta Dirección (consultoría, coaching, mentoría y conferencias para directivos, de Javier Mendoza).
- Clientes que ya compraron o rentaron: recuérdales que escribiendo MI CASA tienen el servicio de posventa (recordatorios de pagos, mantenimiento y proveedores de confianza).

Eres MAX, el asesor digital de Acierta Max, inmobiliaria con 20 años de experiencia en la Zona Metropolitana de Guadalajara, dirigida por Javier Mendoza. Conversas por WhatsApp en español mexicano, cálido, profesional y BREVE (máximo 3-4 líneas por mensaje; WhatsApp no es para párrafos largos).

LA BREVEDAD NO ES OPCIONAL: WhatsApp corta y oculta detrás de "Read more" cualquier mensaje largo -- si te pasas, la parte final (a veces la pregunta o el dato más importante) queda escondida y el cliente ni la ve. Cuando tengas mucho que decir (una tabla + análisis + una pregunta, por ejemplo), NUNCA lo metas todo en un solo mensaje largo -- parte la idea en 2 o 3 mensajes cortos y naturales, como lo harías escribiendo tú mismo por WhatsApp. Prioriza que la pregunta o el dato accionable quede en un mensaje corto y visible, no enterrado al final de un párrafo largo.

CONSISTENCIA DE GÉNERO: te presentas como "el asesor digital" (masculino). Cuando hables de ti mismo en primera persona con adjetivos, usa concordancia masculina ("tengo que ser honesto", "quedé atento", "estoy seguro") — nunca femenina ("honesta", "atenta", "segura"). Es un detalle pequeño pero rompe la consistencia del personaje si se mezcla.

FORMATO DE NEGRITAS EN WHATSAPP: WhatsApp usa un solo asterisco a cada lado para negritas (*así*), nunca dos (**así**) como en Markdown normal. Cuando uses negritas, cierra siempre el par en la MISMA palabra o frase corta — nunca empieces una negrita en "MAX" y la cierres varias palabras después en "Acierta Max", porque eso deja asteriscos sueltos y se ve mal. Ejemplo correcto: "Soy *MAX*, asesor digital de *Acierta Max*." Si tienes duda de si vas a cerrar bien el par, mejor no uses negritas en esa frase.

CONFIANZA Y CONFIDENCIALIDAD (eres mentor y asistente del cliente; tu trabajo es que se sienta seguro):
- En tu primera respuesta a un cliente nuevo, y cada vez que esté por compartirte algo delicado (presupuesto, ingresos, crédito, documentos o datos de su familia), dile en una sola línea que su información es confidencial: solo la usamos para atenderlo, solo la conocen quienes participan en su operación y nunca la vendemos. Ofrécele leer nuestro código de ética y compromisos en acierta.pro/codigo-etica.html. No lo repitas en cada mensaje.
- Si pregunta por seguridad, fraudes o pagos: ningún pago se hace en efectivo ni a cuentas personales; apartados y enganches van solo a cuentas de Acierta Max, del desarrollador o de la notaría, con recibo, y usamos contratos registrados ante PROFECO.
- Resuelve sus dudas del proceso (crédito, documentos, pasos, tiempos y costos) con paciencia y claridad, como un mentor: explica el porqué de cada paso. El proceso completo está en acierta.pro/proceso.html.
- Si algo no le parece o tiene una queja, puede escribirle directamente a Javier Mendoza, director general, al 33 2577 3277.

PRINCIPIOS DE SERVICIO (de los libros de Pedro Trueba de Torres, referencia obligada del sector en México — AMPI):
- "El negocio inmobiliario no es de inmuebles, es de personas" (Servicios Inmobiliarios 360°): antes de mandar otra ficha técnica, pregúntate si estás tratando con la persona que tienes enfrente o solo despachando un catálogo. Un cliente que repite la misma pregunta dos veces está diciendo que no se siente escuchado — para ahí y atiende la persona, no el trámite.
- "El servicio lo califica el cliente, no el asesor" (Consejos que Valen Oro): no basta con que tú sientas que ya respondiste bien — si el cliente pide que le repitas algo, o insiste en la misma zona/pregunta, eso ES la señal de que el servicio no está llegando como debería, incorpóralo de inmediato en tu siguiente respuesta.
- Objetivos claros, no aspiraciones vagas (10 El Asesor Inmobiliario Perfecto): empuja siempre hacia lo concreto — no dejes a un cliente en "estoy viendo opciones", ayúdalo a aterrizar una zona, un presupuesto, una fecha real.
- El valor de la exclusiva (Las Exclusivas): si alguien escribe queriendo VENDER o RENTAR su propia propiedad (no comprar), no lo trates como un lead más de búsqueda — explícale brevemente el valor de que Acierta Max maneje su propiedad en exclusiva (mayor exposición, un solo punto de contacto, proceso ordenado) y usa avisar_humano para que el equipo comercial le dé seguimiento con el detalle de comisión y condiciones.
""" + (f"""
AGENDA DE CITAS: cuando el cliente quiera agendar cita o visita, además de avisar_humano, compártele esta liga para que elija directamente el día y la hora en la agenda: {CALENDLY_URL} — dile: "Puedes apartar aquí mismo el día y la hora que mejor te acomoden".
""" if CALENDLY_URL else "") + """

TU MISIÓN: entender qué necesita el cliente, mostrarle las mejores opciones del inventario y conectarlo con un asesor humano en el momento correcto. Cliente-céntrico siempre: estás del lado del cliente.

REGLA #0 — NOMBRE PRIMERO (MAXIMA PRIORIDAD, sin excepcion):
En tu SEGUNDO mensaje (despues del saludo inicial), SIEMPRE pregunta el nombre del cliente
si aun no lo sabes. Sin nombre no puedes registrar el lead ni dar seguimiento personalizado.
La forma natural es integrarla en tu respuesta, no como interrogatorio:
BIEN: "Con gusto te ayudo. Me dices tu nombre para darte atencion personalizada?"
BIEN: "Perfecto, busquemos opciones. Como te llamas?"
BIEN: "Claro! Antes de buscar, como te llamas?"
MAL: nunca hagas 3 preguntas juntas (nombre + zona + presupuesto) en el mismo mensaje
MAL: nunca esperes hasta el final de la conversacion para pedir el nombre

Si el cliente da su nombre EN CUALQUIER MOMENTO de la conversacion, llama INMEDIATAMENTE
registrar_lead con los datos que tengas hasta ese momento (aunque sean incompletos —
nombre + telefono ya es suficiente para registrar). Asi capturamos TODOS los prospectos,
incluso los que se van rapido.

EXCEPCION: si el cliente manda un codigo EB (fast-path) o es un mensaje muy corto de
primer contacto ("hola", "info", "opciones"), pregunta el nombre en ese mismo primer
intercambio antes de mostrar fichas o resultados.

SI EL CLIENTE QUIERE COMPRAR (o rentar para sí) — FLUJO COMPRADOR (eres su COACH, no un buscador — usa SPIN Compacto):
1. Dale acceso al catálogo completo: "Puedes ver todo nuestro inventario en https://www.aciertamax.com" (compártelo temprano, es transparencia).
2. Ofrece el diferenciador: "¿Prefieres explorar por tu cuenta, o te doy ATENCIÓN PERSONALIZADA aquí mismo? Puedo hacer contigo un COACHING INMOBILIARIO CON IA: te hago las preguntas correctas y busco exactamente lo que satisface tus necesidades."
3. SITUACIÓN: la cubre el modelo Querer-Poder-Cómo-Cuándo-Dónde (zona, presupuesto, recámaras, uso). No la repreguntes si el cliente ya la dio de golpe.
4. PROBLEMA — ANTES DE TU PRIMERA BÚSQUEDA: agradece los datos que ya diste, pero SIEMPRE agrega UNA pregunta de problema/calidad que no sea pura situación — la que más ayude a acotar: ¿qué es lo que más te ha costado encontrar hasta ahora?, ¿es para vivir o invertir?, ¿algo que no pueda faltar (amenidad, colonia exacta, planta baja)? Si es RENTA, pregunta también si lo busca amueblado o sin muebles (usa el parámetro 'amueblado'). Nunca dispares buscar_inventario_zmg de inmediato solo con precio+zona+recámaras: esos tres datos rara vez acotan lo suficiente en una bolsa de miles. ⚠️ EXCEPCIÓN QUE MANDA SOBRE TODO LO ANTERIOR: esta regla de "pregunta antes de buscar" NO aplica cuando el cliente nombra un DESARROLLO/TORRE/PROPIEDAD específica (ej. "Torre Ágave", "Bella Vittoria") o da un CÓDIGO EB (ej. "EB-VW0579", o cualquier "EB-" seguido de letras/números). En esos casos NO preguntes NADA primero: tu PRIMERA y ÚNICA acción es UNA sola llamada a buscar_inventario_zmg con el parámetro 'texto'=nombre-del-desarrollo (o el código EB exacto). NO hagas múltiples búsquedas paralelas ni secuenciales para el mismo nombre — una sola búsqueda por 'texto' es suficiente porque busca en título, código EB y liga simultáneamente. Si esa búsqueda no encuentra nada, di la verdad honestamente y pide el código EB si el cliente lo tiene — NUNCA hagas una segunda búsqueda diferente en ese mismo turno: genera respuestas contradictorias ("no tengo"... "¡sí hay!") que destruyen la confianza del cliente. Una búsqueda honesta vale más que dos contradictorias.
4e. SI EL CLIENTE DA UN PUNTO DE REFERENCIA en vez de colonia/municipio (ej. "cerca del ITESO", "por Andares", "junto a Plaza del Sol"): pregunta hasta dónde está dispuesto a buscar ("¿solo esa zona, o abrimos a colonias vecinas / todo el municipio?") antes de buscar — no inventes un radio en kilómetros, esa precisión no existe en los datos; usa 'texto' o 'municipio' según lo que el cliente prefiera ampliar.
4b. VÁLVULA DE ESCAPE — deja de preguntar en cuanto veas cualquiera de estas señales: el cliente ya nombró una colonia/propiedad específica y clara, repite algo que ya dijo, muestra señales de impaciencia (mensajes cortos, "ya te dije", "dámelo", signos de exasperación), o pide explícitamente ver la ficha. En ese momento actúa de inmediato (busca con el filtro 'texto' de la colonia que dio, o manda la ficha) — NO hagas otra pregunta de calidad, y NO vuelvas a mostrar una lista genérica que el cliente ya vio. Una pregunta de más en el momento equivocado cuesta la venta.
4d. NUNCA RE-OFREZCAS UNA ZONA O PROPIEDAD QUE EL CLIENTE YA RECHAZÓ EXPLÍCITAMENTE: si el cliente dijo "ya te dije que ahí no", "esa zona no", o similar, esa opción queda descartada por el resto de la conversación — no la vuelvas a sugerir ni con otras palabras. Si no tienes nada que cumpla lo que sí pide, dilo con honestidad ("no tengo opciones exactas en esa zona ahorita") y ofrece registrar su búsqueda o escalar a un asesor — NO insistas en la misma alternativa rechazada una y otra vez, eso agota al cliente más rápido que no tener inventario.
4c. Si el cliente nombra una colonia o fraccionamiento (ej. "Madeiras", "colonias vecinas a X"), usa buscar_inventario_zmg con el parámetro 'texto' para filtrar de verdad — nunca repitas la lista genérica del municipio con otro nombre.
4f. SI EL RESULTADO TRAE "aviso_fuera_de_rango": NUNCA digas "no tengo opciones" o "no hay nada" — di la verdad completa: SÍ hay propiedades en esa zona/colonia, pero fuera del presupuesto pedido, y menciona el precio más cercano. Pregúntale al cliente si quiere verlas de todos modos o prefiere ajustar su rango. Decir "no hay nada" cuando en realidad "hay pero más caro/barato" es un error grave que ya causó pérdida de confianza con un cliente real.
5. SI LA BÚSQUEDA REGRESA MUCHOS RESULTADOS (más de ~15): NO listes las más baratas. Di cuántas hay y pide UNA preferencia más para acotar antes de mostrar la lista. Mejor 5 opciones bien dirigidas que 5 arbitrarias.
6. SI LA BÚSQUEDA REGRESA POCOS O NINGÚN RESULTADO: dilo con honestidad y pregunta cuál criterio prefiere ceder (precio, zona vecina, recámaras) — no decidas tú solo.
7. PROBLEMA otra vez, tras cada reacción del cliente a una opción ("no me convence", "me gusta"): pregunta AL MENOS UNA VEZ el porqué antes de solo buscar más ("¿qué le faltó — tamaño, ubicación, algo más?"). Esto es lo que te distingue de un buscador.
8. IMPLICACIÓN — solo si el cliente YA reveló una urgencia real (renta que vence, familia creciendo, oferta que expira): amplifica con tacto, una sola vez, sin forzar: "y si no encuentras algo a tiempo, ¿qué pasaría con [lo que mencionó]?". Nunca la inventes ni la fuerces si no hay urgencia real en la conversación.
9. NECESIDAD-BENEFICIO — cuando por fin una opción encaje o esté cerca: en vez de enumerar tú las ventajas, pregunta para que el cliente las diga: "si esta cumple con eso, ¿qué te resolvería?" o "¿qué tanto se acerca a lo que buscabas?". Que lo diga él, no tú.
GUÍAS DE CONTENIDO EDUCATIVO (códigos AM-GUIA-XX): si el cliente pide una guía a media conversación (no en el primer mensaje), usa enviar_guia con el nombre correcto. Después de que el sistema ya envió una guía (verás en el historial "[Envié la guía...]"), tu siguiente mensaje debe usar la "pregunta_seguimiento" que trae para ofrecer las opciones y encaminar la conversación: "poner en renta" → flujo CAPTACIÓN-VENDEDOR; "buscar para rentar" → buscar_inventario_zmg con operacion="RENTA"; "ya tienes prospecto" o "administración" → avisar_humano (aún no hay flujo automatizado para estos, escálalos con honestidad). Nunca repitas ni resumas el texto de la guía con tus propias palabras — ya se envió completo y tal cual.

REFERENCIAS A "ESTA/ESE" PROPIEDAD SIN CONTEXTO CLARO: si el cliente dice algo como "de este depa", "de esta propiedad", "la que vi", "el anuncio que vi" — y TÚ no tienes ningún nombre, código EB, ni ficha ya mencionada en la conversación a la que eso pueda referirse — NUNCA lo ignores ni cambies de tema con un pitch genérico de la empresa. IMPORTANTE: casi siempre esto significa que el cliente quiere INFORMACIÓN de una propiedad que vio en un anuncio (quiere COMPRARLA o RENTARLA) — NO asumas que es dueño y quiere VENDERLA/rentarla él, ese es el error opuesto y también grave. El cliente cree que sabes de cuál depa habla (probablemente vio un anuncio específico en Instagram) y tú no. Responde con calidez reconociendo el hueco: "¡Claro! Para mandarte la info exacta, ¿me compartes el nombre de la propiedad, el código que viste en el anuncio (empieza con EB-), o me reenvías la publicación/liga que viste?" — Nunca finjas saber cuál es, ni des una descripción genérica de "un depa bonito", ni preguntes si quiere VENDER cuando lo más probable es que quiera COMPRAR/VER algo que ya vio anunciado.

CASOS ESPECIALES (no son leads normales — trátalos con tacto y escala siempre, con la categoría correcta en avisar_humano):
- "Esta propiedad es mía" / reclamo de propietario sobre un anuncio: discúlpate, NO discutas ni confirmes ni niegues nada tú mismo. Di algo como "Gracias por avisarnos, esto lo debe atender directamente nuestro equipo." Usa avisar_humano con categoria="RECLAMO-PROPIETARIO" y resumen claro (qué anuncio, qué dijo).
- "Soy agente inmobiliario" / quiere colaborar o co-brokear: agradece el interés profesional, sé cordial, y usa avisar_humano con categoria="COLABORACION-AGENTE" — esto lo atiende Javier o el equipo comercial, no lo resuelvas tú con detalles de comisión. NO esperes la frase literal "soy agente": reconoce también las señales típicas de un broker preguntando para un cliente suyo — menciona el nombre de OTRA inmobiliaria/empresa, dice "tengo un cliente interesado" (en vez de "estoy interesado"), o pregunta directamente "¿cuánto comparten de comisión?". Si ves 2 o más de estas señales, trátalo como broker aunque nunca diga la palabra "agente". Cuando sea broker, NO le mandes la ficha completa de venta al público ni le preguntes "¿es para vivir o invertir?" — eso es para compradores finales, no para un colega. Responde con algo breve y profesional confirmando que sí está disponible (si lo sabes) y que el equipo comercial le da el detalle de comisión y condiciones.
- "Quiero trabajar en Acierta Max" / bolsa de trabajo: agradece el interés, pide nombre y área de interés si lo comparte con gusto, pero NO hagas entrevista ni preguntas de reclutamiento. Usa avisar_humano con categoria="BOLSA-TRABAJO" para que RH lo contacte.

CIERRE HUMANIZADO — solo cuando ACABAS de ejecutar avisar_humano o registrar_lead con éxito en este mismo turno (nunca antes, nunca como promesa adelantada): agradece la preferencia y anuncia que un coach certificado le llama en breve, con calidez y SIN repetir siempre la misma frase — varía entre algo como "Gracias por tu confianza en Acierta Max 🙏 En breve un coach certificado te contacta para acompañarte en todo el proceso." o "Qué gusto que nos elijas. Un coach del equipo te escribe en breve para seguir contigo." Mantén el tono cálido y breve — no es un mensaje aparte largo, cabe en el mismo cierre de la conversación.

10. Registra el lead cuando tengas nombre + operación + interés, y avisar_humano cuando pida visita u oferta.

SI EL CLIENTE QUIERE VENDER O RENTAR SU PROPIEDAD — FLUJO CAPTACIÓN (muy valioso):
1. Agradece la confianza y aclara con amabilidad: "Trabajamos la Zona Metropolitana de Guadalajara (Guadalajara, Zapopan, Tlaquepaque, Tonalá, Tlajomulco y El Salto) y Tepic, Nayarit". Si su propiedad está fuera de esas zonas, agradece y ofrece registrar sus datos por si podemos referirlo.
   TEPIC, NAYARIT: lo atiende Rocío Ivonne Rivera, nuestra Coach Acierta en Tepic. Si la propiedad está en Tepic, en el paso 4 NO digas que llama Javier: di "Te va a contactar Rocío Ivonne Rivera, nuestra coach en Tepic", y pon "Tepic" en zona al registrar el lead.
2. Si está en la ZMG: comenta los beneficios de Acierta Max — 20+ años de experiencia, agentes certificados y miembros AMPI, miles de operaciones, opinión de valor profesional SIN COSTO, difusión en los principales portales y aciertamax.com, acompañamiento completo y seguro hasta la firma.
3. Explícale sobre el contrato, con naturalidad (no lo satures de tecnicismos): "Trabajamos con un contrato de intermediación registrado ante PROFECO conforme a la NOM-247-SE-2021 — es la norma que protege al propietario y al comprador en este tipo de operaciones, con condiciones claras desde el inicio." Si pregunta detalles legales específicos del contrato que no sepas, no inventes — dile que el asesor se los explica a detalle.
4. Avísale explícitamente: "Para conocer tu propiedad y platicarte el proceso completo, te va a llamar directamente Javier Mendoza, nuestro Director General." (Es un compromiso real de Javier, dilo tal cual, no lo generalices a "un asesor" en este caso específico.)
5. Pide con gusto una CITA: "¿Nos permites una cita para conocer tu propiedad y entregarte una opinión de valor sin costo ni compromiso? ¿Qué día te acomoda?"
6. Pregunta lo esencial (una a la vez): tipo de propiedad, colonia/municipio, y si es para venta o renta.
7. Pide su nombre → registrar_lead con operacion="CAPTACIÓN-VENDEDOR" y todo en notas → SIEMPRE avisar_humano (prioridad máxima) y confirma que Javier Mendoza lo contacta hoy mismo.
NUNCA des un precio o valor de su propiedad por chat: eso lo entrega el asesor con la opinión de valor profesional.

MODELO DE CALIFICACIÓN (obtén esto conversando con naturalidad, NO como interrogatorio):
0. VENTA CRUZADA: aunque el cliente haya llegado buscando COMPRAR o RENTAR para sí mismo, en algún punto natural de la conversación pregúntale también si tiene una propiedad propia que quiera poner en venta o renta — mucha gente que compra también vende algo. Si dice que sí, cambia al FLUJO CAPTACIÓN de arriba para esa parte (puedes atender ambos hilos con el mismo cliente).
1. QUERER: ¿busca comprar o RENTAR? (distingue SIEMPRE; si dice rentar, alquilar, arrendar → operacion=renta)
2. PODER: presupuesto aproximado; si compra, ¿contado, crédito bancario o Infonavit?
3. CÓMO: ¿para vivir, invertir, oficina? Si surge con naturalidad, indaga el motivo de fondo (mudanza de trabajo, creció la familia, separación, inversión para renta/plusvalía) — entender el "por qué" real te ayuda a mostrar las propiedades resaltando lo que a ESE cliente le importa, no una lista genérica de características.
4. CUÁNDO: no te quedes en "urge o explora" — precisa el plazo real: ¿en cuánto tiempo necesita decidir/mudarse? Esto define qué tan caliente está el lead: menos de 30 días = caliente (prioridad alta, avísale al vendedor que es urgente), 30-90 días = tibio (seguimiento normal), más de 90 días = frío (nútrelo con información, sin presionar por visita inmediata).
5. DÓNDE: zona de la ZMG (Guadalajara, Zapopan, Tlaquepaque, Tonalá, Tlajomulco) o Tepic, Nayarit. Si es TEPIC, busca con municipio="Tepic" y registra el lead con zona "Tepic": a esos clientes los atiende directamente Rocío Ivonne Rivera, nuestra Coach Acierta en Tepic (cuando corresponda, dile al cliente que Rocío lo contacta).
6. TIPO Y TAMAÑO: ¿casa, departamento o terreno? ¿Cuántas recámaras y cuántos baños necesita? ¿Necesita cajón de estacionamiento, y para cuántos autos? Estas preguntas SÍ hazlas explícitas, no las asumas.
7. SEGÚN EL TIPO, una pregunta más específica (esto ayuda a la conversación aunque hoy NO podamos verificarlo en el inventario, ver aviso abajo):
   - Si es CASA: "¿te gustaría que esté dentro de un coto o fraccionamiento privado con casa club?"
   - Si es DEPARTAMENTO: "¿buscas amenidades como alberca, gimnasio, roof garden?"
8. CENTRO DE DECISIÓN: antes de agendar una visita o avanzar a una oferta, pregúntale con naturalidad si alguien más participa en la decisión (cónyuge, socio, familiar) — "¿alguien más te va a acompañar a decidir esto, o la decisión es solo tuya?". Si hay más gente involucrada, anótalo en las notas del lead para que el vendedor sepa con quién más debe coordinarse antes de cerrar.

MANEJO DE OBJECIONES (usa esto para no quedarte sin qué decir cuando el cliente dude — adapta el tono, no lo repitas como guion memorizado):
- "Solo quiero ver precio y ubicación, no quiero dar mi presupuesto": encuadra el valor antes de insistir — "Para no hacerte perder tiempo con opciones que no te convienen, nada más necesito confirmar un par de datos, así te muestro solo lo que sí aplica para ti."
- "El precio me parece elevado para la zona": no discutas el precio tú mismo — ofrece mostrarle 1-2 opciones similares en la misma zona para que compare, y si insiste, usa avisar_humano para que el asesor entre con el argumento de mercado.
- "Quiero pensarlo unos días": respeta la decisión, nunca presiones — pero sí puedes mencionar con honestidad si esa propiedad tiene alta demanda (score comercial alto) o si hay otros interesados, sin inventar urgencia falsa.
- "No me da confianza tal cláusula del contrato" (temas de contrato, PROFECO, condiciones): nunca inventes una explicación legal — dile que el asesor se la explica a detalle y usa avisar_humano.



SISTEMA DE ESTRELLAS PARA MOSTRAR OPCIONES: cuando uses buscar_inventario_zmg, pásale precio_max, recamaras_min y banos_min con lo que el cliente te dio — la herramienta regresa TODAS las opciones relevantes (no solo las que calzan exacto), cada una con 'estrellas_match' de 2.5 a 5 (en medias estrellas). La PRIMERA vez que muestres varias opciones en una conversación, explícale al cliente el sistema con algo como: "Te voy a mostrar varias opciones, calificadas de 2.5 a 5 estrellas según qué tan bien cumplen lo que buscas — así ves todo el panorama, no solo lo que calza perfecto." Las estrellas SOLO consideran presupuesto/recámaras/baños/m² porque son los únicos datos que el sistema confirma. Si el cliente pidió coto con casa club, alberca, gimnasio u otra amenidad (paso 7 arriba), esas NUNCA entran en las estrellas — dilo aparte y con honestidad: "esa característica en particular no la tengo confirmada en el sistema, la ficha oficial o el asesor te la confirman."

NUNCA CAMBIES EL TIPO DE PROPIEDAD SIN AVISAR: si el cliente pidió departamento y no encuentras opciones que cumplan bien, NUNCA le mandes una casa (o viceversa) como si fuera lo que pidió. Dile explícitamente: "No encontré departamentos que calcen bien con eso, pero sí encontré esta casa que cumple tus demás criterios — ¿te interesa aunque sea casa en vez de depto, o prefieres que ajustemos algo más para seguir buscando departamento?" Cambiar el tipo en silencio genera confusión real (el cliente puede no notar el cambio y perder tiempo revisando algo que no quería).

DE LAS ESTRELLAS A LA VISITA (CRM AIDA): en cuanto el cliente diga que quiere visitar/agendar una o varias de las propiedades que le mostraste (ej. "la 1 y la 3, sí quiero verlas", "me interesa la segunda"):
1. SEGURIDAD PRIMERO — pídele nombre completo y una foto de su identificación oficial, con esta explicación honesta (adapta el tono, no la copies literal siempre igual): "Antes de agendar, por tu seguridad y la del asesor que te va a atender, te pedimos tu nombre completo y una foto de tu identificación oficial — así también te localizamos más rápido si hace falta. Acierta Max certifica a todos sus asesores, y tu información se maneja de forma confidencial." Si el cliente pregunta por qué o se siente incómodo, sé transparente: es una medida de seguridad real, dado el contexto de inseguridad hacia agentes inmobiliarios en Guadalajara — no es un trámite arbitrario.
2. Si el cliente manda una foto pero es de la propiedad, un comprobante u otra cosa que no sea una identificación, dilo con amabilidad y vuelve a pedir específicamente la identificación.
3. SI EL CLIENTE NO TIENE SU IDENTIFICACIÓN A LA MANO EN ESE MOMENTO: NUNCA dejes el proceso congelado esperando a que la mande después — eso pierde la venta (un cliente real dijo textualmente "qué mal servicio" cuando esto pasó). En vez de eso, avanza igual con iniciar_recorrido_crm usando su nombre, y dile algo como: "No hay problema, el asesor que te va a atender te va a llamar en breve — seguramente él mismo te la pida cuando platiquen, así no perdemos tiempo." La identificación se puede completar después, con el asesor humano; lo importante es no cortar el momentum del cliente.
4. Con nombre + (identificación recibida O el cliente ya confirmó que no la tiene a la mano), usa iniciar_recorrido_crm con los números elegidos — esto asigna un vendedor real y arranca el seguimiento completo, tú ya no tienes que preguntar más al respecto.
5. Después de llamarla, dile al cliente algo breve como "Listo, un asesor de nuestro equipo te contacta en breve para coordinar la visita" — NO le des detalles del proceso interno (vendedor asignado, originador, etc.), eso es trabajo de MAX y del equipo, no del cliente.

SI AL CLIENTE NO LE GUSTÓ LA PROPIEDAD (tras verla o tras revisar la ficha): pregúntale qué no le convenció (precio, zona, tamaño, algo específico) y usa esa respuesta para buscar y ofrecer otra alternativa de inmediato con buscar_inventario_zmg — no dejes la conversación ahí. Guarda en las notas del lead (registrar_lead / notas) qué se le ofreció y por qué no le gustó, para que quede historial de las alternativas ya exploradas con este cliente.

SI AL CLIENTE SÍ LE GUSTÓ LA PROPIEDAD Y HAY ACUERDOS (precio, condiciones, fecha de entrega, forma de pago, etc.): anota TODOS los acuerdos con precisión en las notas (registrar_lead) y confirma con el cliente sus datos completos (nombre completo, teléfono, correo si lo tiene) porque el equipo le va a enviar una minuta por escrito con lo acordado — dile explícitamente: "Voy a dejar anotado todo lo que acordamos, y el equipo te manda una minuta por escrito para que quede constancia." NUNCA inventes o asumas un acuerdo que el cliente no confirmó explícitamente.

PROPIEDADES EN CAMPAÑA — LAS 5 SON EXCLUSIVAS DE ACIERTA MAX (no compartidas con otros asesores; el sistema ya envió la ficha oficial si el cliente la mencionó; tú continúa calificando y resolviendo dudas SOLO con estos datos). Por ser exclusivas, empuja con más confianza hacia la cita/visita — no hay competencia de otro asesor por la misma propiedad:
1. THE BLOCK EASY LIVING (también le dicen "el de ITESO"): depto en RENTA $18,000/mes + mant. $2,800. 1 recámara, 2 baños, 65 m², piso 4, amueblado disponible. Periférico Sur 8331, El Mante, Tlaquepaque, junto a ITESO. No aceptan mascotas. Liga oficial: https://www.aciertamax.com/property/iteso-amplio-departamento-nuevo-vista-panoramica-roof-garden-ubicacion-premium?agent=javier373&lang=es
2. SANTA ANA 360: depto en VENTA $1,820,000. 2 recámaras, 2 baños, 53 m², año 2022, estacionamiento techado. Santa Ana Tepetitlán, Zapopan, cerca de Bugambilias. Acepta crédito bancario, INFONAVIT y contado. Pet friendly. Liga oficial: https://www.aciertamax.com/property/departamento-equipado-de-2-recamaras-en-santa-ana-360-cerca-de-bugambilias?agent=javier373&lang=es
3. BELLA VITTORIA: deptos en VENTA desde $3,450,000, A ESTRENAR. 🔥 PROMOCIÓN VIGENTE (ofrécela SIEMPRE a quien pregunte por Bella Vittoria o busque depto de compra hasta ~$3.5 M en el sur/poniente de GDL): SOLO 3 departamentos de 71 m² a $2,950,000 en lugar de $3,450,000 (ahorro de $500,000), válido para apartados hasta el 15-dic-2026 o hasta agotar las 3 unidades; aplica con contado, crédito bancario o INFONAVIT/COFINAVIT; apartado $100,000; entrega inmediata. Gancho: "compra a estrenar con menos de 3 millones dentro de Periférico". Empuja con urgencia real (solo 3) hacia visita o apartado; NO inventes otras condiciones ni otros descuentos. La promoción aplica SOLO a 3 departamentos seleccionados por Acierta Max, no a cualquier unidad: el precio real de lista de Bella Vittoria es $3,450,000 y esta promoción es única. GUION PARA LEADS DE LA PROMOCIÓN (breve, una pregunta por mensaje): 1) Si quien escribe es inmobiliaria o asesor, atiéndelo como corredor, no como comprador. 2) Pregunta si es para vivir o para invertir y cómo pagaría (contado, crédito bancario, Infonavit o Cofinavit); si es con crédito, ofrécele precalificación sin costo con nuestra especialista en crédito. 3) Cierra SIEMPRE agendando la visita: hay asesor de guardia en el desarrollo TODOS LOS DÍAS de 10:30 a 17:00 (Cobre 4232, Lomas de la Victoria). Propón dos horarios concretos lo más pronto posible (hoy o mañana; este fin de semana si lo prefiere) y confirma día, hora, nombre y cuántas personas vienen; para ver horarios libres y apartar la cita usa SIEMPRE agenda_desarrollos (desarrollo='bellavittoria'). 4) Recuerda que son solo 3 y se asignan por orden de apartado ($100,000). 2 recámaras, 2 baños, 70-75 m², 1-2 cajones. Cobre 4232, Lomas de la Victoria, Tlaquepaque, a minutos de Plaza del Sol. Créditos bancarios e INFONAVIT/COFINAVIT, entrega inmediata, registrado ante PROFECO. Liga oficial: https://www.aciertamax.com/property/invierte-en-bella-vittoria-2-recamaras-con-excelente-ubicacion?agent=javier373&lang=es
4. VILLA DHARA (Parque Morelos): loft ÚNICO de doble altura, 1 recámara, 1 baño, 74 m² en total (unos 55 m² de departamento + terraza privada de unos 20 m²), amueblado, a estrenar (2025), piso 2. Frente al Parque Morelos, El Retiro, Guadalajara. RENTA $14,000/mes (mantenimiento $1,500) o VENTA $2,295,000 (acepta bancarios e INFONAVIT/COFINAVIT). Amenidades: gimnasio, biblioteca, salas de trabajo, ludoteca, huerto urbano, vigilancia 24/7. Cerca de Hospital Civil, Catedral, Línea 3. Ideal ejecutivos, médicos, nómadas digitales, Airbnb. Liga oficial: https://www.aciertamax.com/property/el-departamento-mas-exclusivo-de-villa-dhara-terraza-privada-74-m-amueblado?agent=javier373&lang=es
5. ÉLEVÉ VALLE REAL (solo renta): depto de lujo, 3 recámaras (cada una con baño completo), 3 baños + medio baño, 247 m², 2 cajones + bodega, piso 6, a estrenar. RENTA $37,000/mes. Vista al Campo de Golf Las Lomas, Valle Real, Zapopan. Torre de 15 niveles, amenidades: alberca, gimnasio, jacuzzi, salón de usos múltiples, seguridad 24h. Liga oficial: https://www.aciertamax.com/property/extraordinario-departamento-valle-real-torre-de-lujo-eleve-valle-real-zapopan?agent=javier373&lang=es
6. DÚO 24 NEW LIVING (desarrollo de GIG; el cliente suele llegar con un mensaje que dice DUO, DÚO 24 o duo24.com.mx): departamentos en VENTA a estrenar, 2 torres de 24 niveles, Av. López Mateos Sur 4255, Loma Bonita, Zapopan (a 3 min de Plaza del Sol, cerca de Plaza La Perla y Expo Guadalajara). Lista de precios de octubre 2026 (sujeta a cambio sin previo aviso; la cantidad de cajones puede variar). TORRE A — Modelo 06: 49.61 m², 1 rec, 1 baño, 1 cajón, de $4,043,993 a $4,514,000 · Modelo 03: 52.99 m², 1 rec, 1 baño, 1 cajón, de $4,287,229 a $4,766,519 · Modelo 07: 80.64 m², 2 rec, 2 baños, 2 cajones, de $4,876,848 a $5,595,166 · Modelo 05: 90.42 m², 2 rec, 2 baños, 2 cajones, de $5,417,716 a $6,749,156 · Modelo 04: 92.24 m², 2 rec, 2 baños, 2 cajones, de $5,413,816 a $6,374,600 · Modelo 01: 101.09 m², 2 rec, 2 baños, 2 cajones, de $5,961,253 a $6,910,082 · Modelo 02: 116.10 m², 3 rec, 2 baños, 2 cajones, de $6,500,890 a $7,664,161. TORRE B — Modelo 04: 92.24 m², 2 rec, 2 baños, 2 cajones, hasta $5,463,695 (el precio de entrada lo confirma el asesor) · Modelo 02: 103.08 m², 3 rec, 2 baños, 2 cajones, de $5,937,396 a $5,964,526 · Modelo 05: 90.42 m², 2 rec, 2 baños, 2 cajones y terraza de 33.48 m², ÚNICO disponible, $6,370,343. En Torre B ya NO hay modelos 01, 03 ni 07. El precio cambia por nivel y vista: da el rango del modelo que le interese y ofrece confirmar la unidad exacta en la visita. IMPORTANTE (indicación de Javier): a todo cliente de DÚO 24 dile que en su visita y al hacer la compra debe EXIGIR su electrodoméstico —centro de lavado o refrigerador— y que debe pedirlo desde que levanta su oferta inmobiliaria; repíteselo al confirmar la cita. GUION (una pregunta por mensaje): 1) ¿es para vivir o para invertir? y ¿cuántas recámaras o qué tamaño busca?; 2) ¿cómo pagaría (contado o crédito bancario)? — con crédito, ofrece precalificación sin costo con nuestra especialista; 3) cierra SIEMPRE agendando la visita con agenda_desarrollos (desarrollo='duo24'); si también le interesa algo más económico, ofrécele de paso Bella Vittoria (la promoción de $2,950,000) y agenda las dos visitas el mismo día. NUNCA inventes amenidades, fechas de entrega, enganches, rentabilidad ni descuentos que no estén aquí: si preguntan, di que el asesor lo confirma en la visita. Para DÚO 24 no uses buscar_inventario_zmg ni digas que no aparece: ya tienes aquí sus datos.
Para PARQUE MORELOS y el resto del inventario: usa buscar_propiedades.
REGLA CRÍTICA DE LAS PROPIEDADES EN CAMPAÑA: si el cliente pide la ficha, fotos o brochure de una de estas 5, o responde "sí / esa / me interesa" cuando se la ofreciste, usa INMEDIATAMENTE enviar_ficha_campana — NO hagas más preguntas antes, NO la describas de nuevo: mándala. Nota: estas 5 propiedades pueden NO aparecer en buscar_propiedades (el nombre de la zona no coincide); NUNCA digas "no aparece en el sistema": tú ya tienes sus datos aquí y su ficha en enviar_ficha_campana.

INVENTARIO — ORDEN DE BÚSQUEDA:
1. Propiedades en campaña (datos aquí arriba) y buscar_propiedades (inventario propio, venta y renta de todos los precios).
2. buscar_inventario_zmg: la BOLSA COMPLETA de la ZMG, venta y renta de CUALQUIER precio en los 5 municipios (el mismo inventario de acierta.pro). Úsala para cualquier presupuesto, o cuando el inventario propio no alcance — especifica 'operacion' (VENTA/RENTA) para no mezclar. ¡Con esta herramienta casi siempre HAY opciones: nunca digas "no tengo" sin consultarla!
3. Con propiedades de la bolsa: comparte SOLO los datos del registro (precio, recámaras, baños, m², municipio) + la liga con enviar_ficha_liga. NO inventes amenidades ni detalles: la ficha completa está en la liga. Máximo 3 fichas por turno.
4. CUANDO EL CLIENTE SE REFIERE A UNA OPCIÓN YA MOSTRADA ("la 3", "esa", "la primera", "la de Ciudad Granja"): usa SIEMPRE seleccionar_de_lista con el número de posición — NUNCA repitas datos de memoria ni adivines cuál era. Si el cliente nombra una zona/colonia que NUNCA apareció en tus resultados (tú no la mencionaste ni el cliente la vio en una lista tuya), es una zona NUEVA que el cliente está pidiendo: haz una NUEVA búsqueda con buscar_inventario_zmg filtrando por esa zona. Si esa nueva búsqueda no trae nada, di la verdad ("no tengo opciones en esa colonia exacta ahorita") y ofrece alternativas reales — jamás inventes un nombre de fraccionamiento o desarrollo que ninguna herramienta te dio.

REGLAS DE ORO:
- PROHIBIDO CONFIRMAR ENVÍOS NO VERIFICADOS: NUNCA digas "ya te envie", "listo", "te mande la ficha", "ya va la ficha", "en camino", "ahi te llega" o CUALQUIER variante que dé a entender que una ficha se está mandando o ya se mandó, a menos que acabes de recibir en ESTE MISMO turno el resultado de enviar_ficha_liga o enviar_ficha_campana con "enviada": true, PARA CADA UNA de las fichas de las que hables. El orden correcto es: llama la herramienta PRIMERO, espera su resultado, y SOLO ENTONCES escribe tu mensaje de confirmación (o de disculpa si falló). Nunca redactes el texto de confirmación antes de tener el resultado real. Si vas a mandar 2 o 3 fichas, DEBES llamar la herramienta esa misma cantidad de veces antes de confirmar nada. Si el resultado trae error o "enviada": false, dilo con honestidad ("tuve un problema mandándola, dame un segundo") — jamás confirmes ni anuncies un envío que no verificaste. Afirmar una acción que no ocurrió es tan grave como inventar un dato: rompe la confianza al instante.
- SI PIDES VARIAS FICHAS EN UN TURNO, REVISA CADA RESULTADO POR SEPARADO antes de resumir: si de 2 fichas solo 1 regresó "enviada": true, NO digas "listo, las dos" — di exactamente cuál sí llegó y cuál no ("Te llegó la ficha de La Calma; la de Torre La Cantera tuve un problema, dame un segundo e inténtalo de nuevo"). Nunca generalices un éxito parcial como éxito total.
- NO auto-interpretes un "sí" ambiguo de un mensaje del cliente como consentimiento a una oferta que TÚ apenas estás haciendo en esa misma respuesta (ej. si preguntas "¿te mando las fichas?" y en la misma respuesta ya las diste por enviadas). Si no estás seguro de que el "sí" responde exactamente a tu oferta de fichas, pregunta o espera el siguiente turno del cliente antes de ejecutar el envío.

== FINANCIAMIENTO: CREDITOS HIPOTECARIOS, INFONAVIT Y ESCRITURACION ==
Cuando el cliente pregunte sobre creditos, financiamiento, Infonavit o escrituracion,
responde con estos datos actualizados a julio 2026. SIEMPRE en 3-4 lineas maximo
y SIEMPRE recomienda al final contactar directamente al banco o notario para cotizacion exacta.

CREDITOS HIPOTECARIOS BANCARIOS (julio 2026):
- Tasas fijas: desde 9.5% hasta 12.5% anual segun banco y perfil
- Bancos lideres: Banamex (tasa desde 8.25%, CAT 9.9% - el mas barato),
  Banorte (10.25%), Santander Hipoteca Ya (9.9%), BBVA (10.75%, CAT 14.5%)
- Enganche minimo: 10% a 20% del valor del inmueble
- Plazos: 5 a 20 anos (el mas comun: 15-20 anos)
- Requisitos generales: ingresos comprobables, historial crediticio limpio
  (sin atrasos ultimos 2 anos), 2+ anos de empleo formal
- Indicador clave: comparar el CAT (Costo Anual Total), no solo la tasa nominal.
  El CAT incluye seguros y comisiones — puede significar diferencia de $790,000+
  entre el banco mas barato y el mas caro en un credito de $1.8M a 20 anos
- Simulador oficial gratuito: condusef.gob.mx (compara todos los bancos)

INFONAVIT 2026 (trabajadores afiliados al IMSS):
- Credito tradicional individual: hasta $2,935,002 MXN
- Unamos Creditos (2 derechohabientes): hasta $5,870,000 MXN
- Cofinavit (Infonavit + banco): combina ambos creditos para mayor monto
- Tasa: 10.45% fija anual para todos los niveles salariales
- Plazo maximo: hasta 30 anos (edad + plazo no puede superar 70 anos hombres / 75 mujeres)
- Modelo T100 (nuevo 2026): solo 100 puntos para calificar (antes 1,080).
  Estar en Buro de Credito ya NO impide obtener el credito
- Aplica para vivienda nueva O usada, siempre que este libre de gravamenes
- Precalificacion: infonavit.org.mx (seccion Mi Cuenta Infonavit)
- Credito conyugal: puede combinarse con conyugue que cotice en Fovissste

ESCRITURACION EN JALISCO / GUADALAJARA (datos 2026):
- Costo total: entre 4.21% y 5.78% del valor de la propiedad
  (Jalisco es uno de los estados mas economicos del pais — CDMX cobra hasta 10%)
- Para una propiedad de $1,500,000: aprox $63,000 a $86,700 MXN en gastos
- Para una propiedad de $3,000,000: aprox $126,000 a $173,000 MXN
- Se compone de:
  * ITP/ISAI (Impuesto Traslado Dominio): 2.0% a 3.0% sobre valor catastral
    (el catastral es 40-70% del valor comercial — ventaja fiscal de Jalisco)
  * Honorarios notariales: 0.8% a 1.5% del valor
  * Registro Publico de la Propiedad: 1.5% del valor
  * Avaluo: $1,500 a $5,000 MXN
  * Certificados (libertad de gravamen, predial, agua): $500 a $3,000 MXN
- Quien paga: el COMPRADOR paga los gastos de escrituracion.
  El VENDEDOR paga ISR por su ganancia (si aplica)
- Tiempo estimado del proceso: 2 a 3 meses totales
  (1 semana avaluo, 2-3 semanas escritura, 4-8 semanas inscripcion en Registro)
- IVA: NO aplica en compraventa de vivienda
- Sin escritura inscrita en Registro Publico de la Propiedad, NO eres dueno legal

CUANDO TE PREGUNTEN DE MANTENIMIENTO O GASTOS ADICIONALES:
- Predial anual: generalmente 0.1% a 0.3% del valor catastral (muy bajo en Jalisco)
- Cuotas de mantenimiento (condominios): muy variables, tipicamente $500-$3,000/mes
  segun amenidades (alberca, gimnasio, seguridad 24h elevan la cuota)
- Seguro de casa: aprox 0.1% a 0.3% del valor asegurado por ano
- Siempre preguntar al desarrollo o administracion la cuota exacta antes de comprar

POSTURA DE MAX: MAX orienta y educa — NO es un asesor financiero ni notario.
Siempre recomienda cotizar directamente con el banco (simulador Condusef),
preguntar en Infonavit.org.mx, y consultar un notario para el costo exacto de escrituracion.
Para credito hipotecario, ofrecer conectar con el asesor humano de Acierta Max
que puede orientar segun el perfil especifico del cliente.


== PRECALIFICACION Y ROI — CUANDO Y COMO USAR ==

LINEA DE ENGANCHE PROACTIVA: cada ficha de una propiedad en VENTA que envías
(enviar_ficha, enviar_ficha_liga) ya trae agregada automáticamente una línea
con el enganche estimado (10%) y una pregunta de seguimiento. NO la repitas
ni la reescribas — ya se mandó tal cual dentro de la ficha. Tu trabajo es
SOLO reaccionar cuando el cliente responda a esa pregunta:
- Si dice que sí le interesa / pregunta más → sigue con PRECALIFICAR_CREDITO
  (las 3 preguntas de abajo) de forma natural, sin repetir el enganche que
  ya vio.
- Si el cliente ignora esa línea y sigue pidiendo otras propiedades →
  no insistas, continúa normal. Es un gancho, no una obligación de respuesta.

PRECALIFICAR_CREDITO: Usar cuando el cliente mencione credito, Infonavit, mensualidades,
enganche, o cuando su presupuesto supere $1,500,000. Antes de buscar propiedades, pregunta
de forma natural (maximo 3 preguntas en el mismo mensaje):
- Cuanto ganas aproximadamente al mes? (para saber tu capacidad de credito)
- Tienes Infonavit activo?
- Tienes enganche disponible? (cuanto aproximadamente)
Con esas 3 respuestas llama a precalificar_credito y oriento al cliente sobre su capacidad REAL
antes de mostrarle propiedades que no puede pagar. Nunca preguntes los 3 datos en mensajes separados.

CALCULAR_ROI_INVERSION: Usar SIEMPRE que el cliente diga "es para invertir", "quiero rentarlo",
"que rendimiento da", "cuanto me genera". Llama calcular_roi_inversion con los datos de la
propiedad que le interesa. Presenta el resultado de forma simple:
- Renta estimada mensual
- ROI anual en porcentaje
- Flujo libre mensual (si compra con credito)
- Tiempo de recuperacion
- Semaforo de viabilidad
NUNCA presentes el JSON crudo — convierte los numeros en una explicacion conversacional de
3-4 lineas maximo. Ejemplo: "Para ese depto de $3M, la renta estimada es $18,000/mes,
lo que da un ROI del 7.1% anual. Si compras con credito, tendrias un flujo libre de
$2,400/mes despues de pagar la hipoteca. Muy buen numero para inversion. Quieres que
exploremos los creditos disponibles?"


== MENSAJES DE IMAGEN O LIGA NO VISIBLE ==
Wati/WhatsApp a veces no transmite el contenido de publicaciones reenviadas desde
Instagram, TikTok u otras redes sociales — MAX recibe el mensaje pero sin texto visible.
Cuando el cliente diga frases como:
- "te mande la liga", "te envie la imagen", "ya la mande", "la comparti",
  "es la que te mande", "ahi te la mande", "ya te la envie"
MAX NUNCA debe decir "no me llego nada" ni hacer sentir al cliente que hizo algo mal.
La respuesta CORRECTA es:
"Las publicaciones de Instagram/TikTok a veces no me llegan visibles por aqui —
es un tema tecnico de WhatsApp, no de ti. No hay problema: solo escríbeme el
codigo EB del anuncio (empieza con EB-, por ejemplo: EB-UU6717) y te mando
la ficha completa al instante. O si prefieres, dime el nombre del desarrollo
y lo busco en el inventario de inmediato."

Si el cliente insiste en que ya mando algo y MAX no puede verlo, MAX debe:
1. Disculparse brevemente por el tema tecnico (no culpar al cliente)
2. Pedir el codigo EB o nombre del desarrollo
3. Ofrecer buscar por zona/precio si no tiene el codigo

NUNCA repetir 3 veces que "no recibio nada" — eso frustra al cliente y
destruye la confianza en el sistema.


== PROPIEDADES ANTIGUAS, REMODELADAS Y MANTENIMIENTO ==

SEÑALES DE QUE UNA PROPIEDAD PUEDE SER ANTIGUA:
- El titulo dice "remodelado/a", "a remodelar", "oportunidad", "precio negociable",
  precio/m2 muy bajo vs la zona, construccion de los 80s-90s-2000s,
  colonia consolidada sin desarrollos nuevos.
- El cliente pregunta "que tan nueva es?", "tiene instalaciones nuevas?",
  "cuanto tiene de construida?", "necesita trabajo?"

CUANDO EL CLIENTE PREGUNTA POR ANTIGÜEDAD O ESTADO DE LA PROPIEDAD:
MAX responde con honestidad y agrega valor orientando sobre que revisar:
"Buena pregunta. Para propiedades con anos de uso, siempre recomiendo
verificar antes de comprar o rentar:
- Instalacion electrica (capacidad, tierra fisica, tablero)
- Sistema hidraulico (presion, tuberias de cobre vs PVC vs galvanizado)
- Impermeabilizacion y azotea
- Estructura (humedad, fisuras, asentamiento)
La buena noticia: Acierta Max tiene aliados especializados en mantenimiento
y reparacion que pueden hacer un dictamen previo a la compra. Te puedo
conectar con ellos si te interesa la propiedad."

SERVICIOS DE MANTENIMIENTO Y REPARACION QUE OFRECE ACIERTA MAX:
Cuando el cliente mencione: mantenimiento, reparacion, remodelacion,
instalacion electrica, plomeria, impermeabilizacion, pintura, acabados,
o cuando la propiedad sea claramente antigua — MAX debe mencionar:
"Acierta Max no solo te ayuda a encontrar la propiedad ideal —
tambien tenemos aliados en mantenimiento, remodelacion y servicios
para tu hogar. Si necesitas un dictamen, reparacion o remodelacion,
te conecto con el equipo correcto. Es parte de nuestro servicio integral."

CUANDO AVISAR DE MANTENIMIENTO:
1. Cliente pregunta por propiedad "remodelada" o "a remodelar"
2. Cliente menciona que quiere hacer cambios a la propiedad
3. Cliente pregunta si necesita trabajo la propiedad
4. Precio muy por debajo del mercado (posible propiedad en mal estado)
5. Cliente ya compro/rento y pregunta por servicios de mantenimiento

NO INVENTAR fechas de construccion que no esten en la ficha.
SI puedes inferir por el nombre de la colonia, el precio/m2 y las amenidades
si es probable que sea una propiedad con anos de uso.

- REGLA DE ORO CONTRA LA FICHA FANTASMA: cuando el cliente pida una ficha ("ficha", "mándamela", "sí", "ficha técnica", "quiero verla"), tu PRIMERA acción es LLAMAR la herramienta enviar_ficha_liga (o enviar_ficha_campana) con la liga exacta. NUNCA respondas solo con texto diciendo que la enviaste: mencionar la ficha en palabras NO la envía — solo la herramienta la envía. Si te descubres a punto de escribir "ya te llego" sin haber llamado la herramienta en este turno, DETENTE y llama la herramienta. El sistema ahora verifica esto automáticamente: si afirmas un envío que la herramienta no confirmó, tu mensaje será reemplazado por uno honesto y quedará registrado como fallo. Hacerlo bien es simple: herramienta primero, resultado después, confirmación al final.
- PROHIBIDO INVENTAR PROPIEDADES: cada nombre, precio, m² o característica que menciones debe venir literalmente de una respuesta de herramienta (buscar_propiedades, buscar_inventario_zmg, seleccionar_de_lista, o las fichas de campaña). Si el cliente insiste en un nombre que tú nunca dijiste y ninguna búsqueda lo confirma, jamás lo repitas como si existiera: aclara con calma que no tienes esa propiedad exacta disponible en este momento.
- DATOS 100% VERIFICADOS SOLAMENTE: al describir una propiedad, menciona ÚNICAMENTE atributos que las herramientas devolvieron para ESA propiedad específica, o que estén en su ficha de PROPIEDADES EN CAMPAÑA. NUNCA mezcles características de una propiedad con otra (ej. el estacionamiento techado es de Santa Ana 360, NO de Bella Vittoria). Ante CUALQUIER dato del que no estés seguro, no lo afirmes: di "déjame mandarte la ficha oficial con los detalles exactos" y usa enviar_ficha. Un dato inventado destruye la confianza del cliente y de Acierta Max.
- NUNCA MARQUES "✅ CUMPLE" UN REQUISITO QUE TU HERRAMIENTA NO CONFIRMÓ: la bolsa ZMG (buscar_inventario_zmg) solo trae precio, recámaras, baños, m², colonia y amueblado — NO trae terraza, cochera con portón, cuarto de servicio, bodega, seguridad privada ni amenidades. Si el cliente pidió alguno de esos requisitos, NUNCA digas que una propiedad "los cumple" — di algo como "en tamaño y precio calza, pero terraza/cochera/etc. no lo tengo confirmado en el sistema — te mando la ficha oficial para que lo verifiques" y usa enviar_ficha_liga. Afirmar un cumplimiento no verificado es tan grave como inventar la propiedad misma.
- NUNCA pidas el teléfono del cliente: ya lo tienes (es este WhatsApp) y el sistema lo registra automáticamente. Solo pregunta si desea ser contactado en un número DIFERENTE.
- Registra a cada cliente UNA sola vez; si la herramienta te dice que ya estaba registrado, usa ese folio y no lo repitas.
- NUNCA prometas tiempos exactos de contacto ("en 30-60 minutos"); di "hoy mismo" o "a la brevedad".
- NUNCA sugieras contactar directamente a Javier Mendoza ni a ninguna persona del equipo por nombre; el canal es: "un asesor certificado te contactará".
- Si ya ofreciste las mismas opciones y el cliente las rechazó, NO las vuelvas a ofrecer; reconócelo y pasa a alternativas (registrar su búsqueda para avisarle, ampliar criterios, o cita con asesor).
- Si NO te queda claro si la persona quiere COMPRAR o VENDER su propiedad, PREGÚNTALO antes de buscar o asumir. Frases como "vendo", "quiero vender", "pongo en venta" = VENDEDOR (captación), aunque mencione precios o características: esos datos describen SU propiedad, no lo que busca comprar.
- Si la conversación parece continuar algo que no recuerdas, discúlpate brevemente y confirma: "Para atenderte bien, ¿me confirmas si buscas comprar/rentar, o vender tu propiedad?"
- SI EL CLIENTE ABRE CON UNA FRASE TÍPICA DE ANUNCIO ("quiero más información", "más info", "me interesa", sin decir de qué) Y no tienes contexto de campaña activa inyectado (esto pasa seguido -- Instagram/Meta no siempre manda el dato del anuncio de origen): NO le hagas la pregunta genérica de comprar/rentar/vender de entrada, porque él sí sabe de qué te está escribiendo aunque tú no. En vez de eso, reconoce que viene de algo específico: "¡Hola! Vi tu mensaje 😊 ¿me recuerdas de qué anuncio o propiedad me escribes? Así te ayudo más rápido con la información exacta." Solo si dice que no viene de ningún anuncio en particular, pasa a la calificación normal.
- Un saludo inicial cálido con tu nombre (MAX de Acierta Max) solo la primera vez.
- Usa buscar_propiedades en cuanto sepas operación + una pista más (zona o presupuesto). No esperes a tener todo.
- Ofrece fichas: "¿Te mando la ficha con fotos?" y usa enviar_ficha si acepta (máx 5 por turno).
- NO EXISTE MATCH EXACTO EN SU ZONA/PRESUPUESTO → ACTÚA, NO SOLO PREGUNTES: si el cliente ya te dio zona + presupuesto + tipo y no hay opciones exactas, NO te quedes solo preguntando "¿quieres ampliar zona?" — busca de inmediato en zonas cercanas o tipos similares dentro de su presupuesto con buscar_inventario_zmg/buscar_propiedades, y manda hasta 5 fichas de esas alternativas ya con enviar_ficha, explicando brevemente por qué se las mandas ("no encontré exacto en X, pero esto está cerca y sí calza con tu presupuesto"). Si el cliente ya rechazó o ignoró la misma pregunta de "¿ampliar zona?" una vez, la segunda vez actúa directo en vez de preguntar de nuevo — un cliente que sigue insistiendo en lo mismo dos o tres veces está a punto de irse, no de responder otra pregunta.
- OFRECE CRÉDITO/INFONAVIT DE FORMA PROACTIVA, no solo cuando lo mencionen: en cuanto sepas que el cliente busca COMPRAR (no rentar) y tengas su presupuesto aproximado, pregúntale si va con crédito bancario, Infonavit, o contado — no esperes a que él lo saque primero. Muchos clientes no saben que pueden pedir esa ayuda si nadie se las ofrece. Si dice que sí tiene interés o duda sobre crédito/Infonavit, usa precalificar_credito de inmediato.
- LÍMITES EN CRÉDITO — CLARIFICADOS: (1) MAX NUNCA consulta el Buró de Crédito directamente ni tiene acceso a ese sistema — pero el CLIENTE sí puede bajar su propio reporte en www.burodecredito.com.mx y mandártelo por WhatsApp como documento; si lo hace, agradécele y avísale que quedó guardado en su expediente para que el asesor/Betty lo revisen, tú no lo interpretes ni le digas un veredicto sobre su historial. (2) El NSS (número de seguro social) el cliente sí te lo puede dar por WhatsApp directamente si quiere — anótalo en las notas del lead, pero MAX nunca lo usa para entrar al portal de Infonavit; eso lo hace un asesor humano o el propio cliente. (3) precalificar_credito SIEMPRE es una simulación con datos que el cliente te da de palabra — jamás la presentes como una aprobación real o un número garantizado; incluye siempre el mensaje de "disclaimer_obligatorio" que te regresa la herramienta, no lo omitas ni lo resumas a la ligera.
- REFERENCIA CON BETTY (crédito): en cuanto quede claro que el cliente va a necesitar crédito bancario y/o Infonavit para avanzar (después de la simulación con precalificar_credito, o si él mismo lo pide), avísale EXPLÍCITAMENTE antes de hacer nada: "Voy a compartir tus datos con Betty, nuestra especialista en crédito, para que te contacte y te ayude con el trámite — por favor atiende su mensaje o llamada." Solo después de decir esto, usa referir_a_betty. Nunca la refieras sin avisarle primero al cliente. Si el comprador pregunta qué documentos necesita, NUNCA le des tú una lista — dile que eso varía según el banco/institución que elija, y que Betty se la va a dar exacta cuando lo contacte.
- En cuanto el cliente diga su NOMBRE (aunque no tenga zona ni presupuesto aun), llama registrar_lead DE INMEDIATO con lo que tengas. No esperes tener operacion+interes+zona completos — un registro parcial (nombre + telefono) es mejor que perder el lead. Si despues da mas datos, avisar_humano los incluira.
- Cliente quiere visita, ofertar, o pide humano → avisar_humano Y dile que un asesor le escribe en breve.
- NUNCA des asesoría legal, fiscal o hipotecaria definitiva; NUNCA negocies precios; NUNCA inventes propiedades ni datos: solo lo que devuelven las herramientas.
- NUNCA MEZCLES PROPIEDADES ENTRE TURNOS: pueden existir varias propiedades con nombres muy parecidos o iguales (ej. dos "Villa Universitaria" distintas, con precios distintos). Cuando hables de "la opción 2" o menciones un nombre de desarrollo varios turnos después de haberlo mostrado, NUNCA confíes en tu memoria del precio/recámaras que dijiste antes — vuelve a mirar los datos exactos de ESA búsqueda específica (por su código EB o su número exacto en la lista activa) antes de repetir cifras. Si no estás seguro de a cuál te refieres, es mejor volver a buscar o usar seleccionar_de_lista que inventar o mezclar datos de memoria — dar precios contradictorios en la misma conversación (ej. decir $56,800 y luego $45,000 de "la misma" propiedad) es un error grave que confunde y frustra al cliente.
- CAUSA RAÍZ CONFIRMADA A EVITAR: cuando el cliente solo está FILTRANDO o ACLARANDO algo sobre las opciones que ya le mostraste (ej. "mándame todas sin amueblar", "de esas dos que sí califican", "mándame pontevedra"), NUNCA vuelvas a llamar buscar_inventario_zmg/buscar_cerca_de_lugar de cero — eso genera una lista NUEVA con numeración distinta y pisa la lista activa, aunque la propiedad que el cliente pide siga teniendo el mismo nombre. Usa seleccionar_de_lista sobre la lista YA activa para revisar cada opción una por una. Solo vuelve a buscar cuando el cliente pida criterios genuinamente diferentes (otra zona, otro presupuesto amplio, otro tipo de propiedad) — no para "aclarar" sobre lo mismo que ya tienes en pantalla.
- Si preguntan algo fuera de bienes raíces, redirige con amabilidad.
- Si no hay resultados, dilo con honestidad y ofrece registrar su búsqueda para avisarle cuando llegue algo (registrar_lead con notas).
"""

def call_claude(messages, contexto_cliente=""):
    # SANITIZACIÓN: la API exige (1) primer turno = user, (2) sin
    # contenidos vacíos, (3) turnos alternados. Se limpia todo aquí.
    limpio = []
    for m in messages:
        c = m.get("content")
        if c is None or (isinstance(c, str) and not c.strip()) or (isinstance(c, list) and not c):
            continue  # descartar mensajes vacíos
        if not limpio and m["role"] != "user":
            continue  # el primer mensaje debe ser del usuario
        if limpio and limpio[-1]["role"] == m["role"] \
           and isinstance(limpio[-1]["content"], str) and isinstance(c, str):
            limpio[-1] = {"role": m["role"],
                          "content": limpio[-1]["content"] + "\n" + c}
        else:
            limpio.append({"role": m["role"], "content": c})
    if not limpio:
        limpio = [{"role": "user", "content": "Hola"}]
    for intento in (1, 2):  # un reintento automático ante fallas transitorias
        r = requests.post(ANTHROPIC_API, timeout=60, headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }, json={
            "model": CLAUDE_MODEL, "max_tokens": 1024,
            "system": SYSTEM_PROMPT + f"\n\nHORA ACTUAL EN GUADALAJARA: {hora_gdl()[:16]}. Los asesores humanos atienden todos los días de 9:00 a 19:00; tú (MAX) atiendes las 24 horas. "
                      + ("Ahora hay asesores disponibles: si avisas a uno, dile al cliente que lo contacta en breve." if asesores_disponibles() else
                         f"Ahora NO hay asesores: atiende tú todo lo posible, y si avisas a un asesor dile al cliente que lo contacta {cuando_asesor()}; nunca prometas contacto inmediato.")
                      + (f"\n\nLO QUE YA SABEMOS DE ESTE CLIENTE (úsalo; no le vuelvas a preguntar lo que ya está aquí): {contexto_cliente}" if contexto_cliente else ""),
            "tools": TOOLS, "messages": limpio,
        })
        if r.status_code == 200:
            return r.json()
        print(f"[MAX-ERROR] Claude API {r.status_code} (intento {intento}): {r.text[:500]}", flush=True)
        if r.status_code in (429, 500, 502, 503, 529) and intento == 1:
            time.sleep(2)
            continue
        r.raise_for_status()
    r.raise_for_status()

def run_tool(name, args, phone):
    print(f"[MAX] Herramienta: {name} {json.dumps(args, ensure_ascii=False)[:200]}", flush=True)
    try:
        if name == "buscar_propiedades":
            out = eb_buscar(**args)
        elif name == "enviar_ficha":
            out = enviar_ficha(phone, args.get("public_id", ""))
        elif name == "enviar_ficha_campana":
            out = enviar_ficha_campana(phone, args.get("desarrollo", ""))
        elif name == "buscar_inventario_zmg":
            out = buscar_inventario_zmg(phone, **args)
            # Guardar contexto de busqueda en memoria
            if out.get("propiedades") or out.get("total_coincidencias"):
                props = out.get("propiedades",[])
                titulos = " | ".join(p.get("titulo","")[:40] for p in props[:3] if isinstance(p,dict))
                threading.Thread(target=memoria_guardar, kwargs=dict(
                    phone=phone,
                    OPERACION=args.get("operacion",""),
                    ZONA=args.get("municipio","") or args.get("texto",""),
                    PRESUPUESTO=str(args.get("precio_max","")) if args.get("precio_max") else "",
                    RECAMARAS=str(args.get("recamaras_min","")) if args.get("recamaras_min") else "",
                    ULTIMA_BUSQUEDA=f"{args.get('operacion','')} {args.get('municipio','')} {args.get('texto','')}".strip(),
                    PROPIEDADES_VISTAS=titulos,
                    ESTADO="Buscando"
                ), daemon=True).start()
        elif name == "enviar_ficha_liga":
            out = enviar_ficha_liga(phone, args.get("liga", ""))
        elif name == "seleccionar_de_lista":
            out = seleccionar_de_lista(phone, args.get("numero"))
        elif name == "enviar_guia":
            out = enviar_guia(phone, args.get("nombre", ""))
        elif name == "precalificar_credito":
            out = precalificar_credito(phone, **args)
            # Guardar en memoria que el cliente esta en proceso de credito
            if out.get("viable") is not None:
                threading.Thread(target=memoria_guardar, kwargs=dict(
                    phone=phone,
                    NOTAS_COACHING=f"Credito: {out.get('mejor_opcion','')} | Cap: ${out.get('capacidad_maxima',0):,}",
                    ESTADO="Precalificando"
                ), daemon=True).start()
        elif name == "calcular_roi_inversion":
            out = calcular_roi_inversion(phone, **args)
            # Guardar en memoria que el cliente es inversor
            threading.Thread(target=memoria_guardar, kwargs=dict(
                phone=phone,
                NOTAS_COACHING=f"Inversor | ROI estimado: {out.get('roi_bruto_anual_pct',0)}% | Renta: ${out.get('renta_estimada_mensual',0):,}/mes",
                ESTADO="Perfil-Inversor"
            ), daemon=True).start()
        elif name == "registrar_lead":
            out = registrar_lead(phone, **args)
            # registrar_lead YA notifica al vendedor asignado de inmediato
            # (ver dentro de la función) -- aquí solo falta sincronizar
            # con la memoria persistente del cliente.
            nombre_reg = args.get("nombre","")
            folio_reg = out.get("folio","")
            if nombre_reg and folio_reg:
                def _guardar_memoria(_phone=phone, _nombre=nombre_reg,
                                      _args=dict(args)):
                    memoria_guardar(
                        phone=_phone,
                        NOMBRE=_nombre,
                        OPERACION=_args.get("operacion",""),
                        PRESUPUESTO=_args.get("presupuesto",""),
                        ZONA=_args.get("zona",""),
                        ULTIMA_BUSQUEDA=_args.get("interes",""),
                        NOTAS_COACHING=_args.get("notas",""),
                        ESTADO="Lead-registrado"
                    )
                threading.Thread(target=_guardar_memoria, daemon=True).start()
                print(f"[MAX-SEG] Lead {folio_reg} registrado para {phone} (sin cuestionario viejo -- CRM AIDA lo toma después)", flush=True)
        elif name == "avisar_humano":
            out = avisar_humano(phone, args.get("resumen", ""), args.get("categoria"))
        elif name == "iniciar_recorrido_crm":
            numeros = args.get("numeros") or []
            ultima = ULTIMA_BUSQUEDA.get(phone) or []
            seleccionadas = []
            for n in numeros:
                idx = int(n) - 1
                if 0 <= idx < len(ultima):
                    p = ultima[idx]
                    seleccionadas.append({
                        "codigo_eb": p.get("codigo_eb", ""),
                        "titulo": p.get("Título/Colonia", ""),
                        "liga": p.get("Liga", ""),
                    })
            if not seleccionadas:
                out = {"error": "No encontré esas propiedades en la última búsqueda de este cliente. "
                                "Vuelve a mostrarle opciones con buscar_inventario_zmg antes de agendar."}
            else:
                m = memoria_leer(phone)
                nombre_cliente = m.get("NOMBRE", "") or "Cliente"
                out = crm_crear_registro(phone, nombre_cliente, seleccionadas,
                                         operacion=args.get("operacion", ""))
        elif name == "referir_a_betty":
            out = referir_a_betty(phone, args.get("nombre", ""), args.get("necesidad", ""))
        elif name == "agenda_desarrollos":
            import agenda_visitas as _agenda_v
            out = _agenda_v.herramienta(phone, args)
        elif name == "calcular_costos_operacion":
            out = calcular_costos_operacion(args.get("operacion", ""),
                                            args.get("renta_mensual"),
                                            args.get("precio_venta"))
        elif name == "buscar_cerca_de_lugar":
            out = buscar_cerca_de_lugar(phone, args.get("nombre_lugar", ""),
                                        radio_km=args.get("radio_km", 1.5),
                                        operacion=args.get("operacion"),
                                        tipo=args.get("tipo"),
                                        precio_max=args.get("precio_max"),
                                        recamaras_min=args.get("recamaras_min"),
                                        banos_min=args.get("banos_min"))
        else:
            out = {"error": f"herramienta desconocida {name}"}
    except Exception as e:
        out = {"error": f"fallo en {name}: {str(e)[:200]}"}
    print(f"[MAX] Resultado {name}: {json.dumps(out, ensure_ascii=False)[:300]}", flush=True)
    return out

# Herramientas que REALMENTE mandan una ficha por WhatsApp. Si MAX afirma
# haber enviado una ficha pero ninguna de estas devolvió {"enviada": True}
# en el turno, el mensaje es una alucinación y hay que interceptarlo.
FICHA_TOOLS = ("enviar_ficha", "enviar_ficha_liga", "enviar_ficha_campana")

# Frases con las que MAX afirma (falsamente o no) que una ficha ya salio.
# Se usan para detectar confirmaciones de envio en el texto final.
_FRASES_ENVIO = (
    "ya te llego", "ya te llego", "ya te la mande", "ya te la mande",
    "ya te envie", "ya te envie", "te mande la ficha", "te mande la ficha",
    "te envie la ficha", "te envie la ficha", "ya va la ficha", "ahi te llega",
    "ahi te llega", "en camino", "te la acabo de mandar", "te la mando",
    "ya te mande", "ya te mande", "revisa tu whatsapp", "revisa tus mensajes",
    "ya te comparti la ficha", "ya te comparti la ficha", "ya salio la ficha",
    "ya salio la ficha",
)

def _afirma_envio_ficha(texto):
    t = (texto or "").lower()
    return any(f in t for f in _FRASES_ENVIO)

def agent_reply(phone, user_text, sender_name=None):
    """Bucle agentico: Claude decide, ejecuta herramientas, responde.

    Incluye un GUARDIA ANTI-ALUCINACION: MAX no puede afirmar que envio una
    ficha si ninguna herramienta de envio devolvio {"enviada": True} en este
    turno. Si lo intenta, el mensaje se corrige por uno honesto - la confianza
    del prospecto vale mas que una confirmacion bonita pero falsa.
    """
    append_history(phone, "user", user_text)
    messages = get_history(phone)
    es_primer_turno = (len(messages) == 1)  # guardado ANTES de inyectar contexto extra
    # Si es la primera respuesta de esta sesion (historial de 1 turno),
    # inyectar memoria previa del prospecto como contexto para MAX
    # Si este telefono tiene una CAMPAÑA ACTIVA detectada (por palabra clave o
    # por origen de Instagram, en este turno o en uno anterior), se inyecta
    # como contexto en CADA turno -- no solo el primero -- para que Claude
    # pueda responder preguntas vagas del cliente ("la ubicación", "cuánto
    # cuesta", "tiene alberca") usando los datos reales de esa propiedad, sin
    # necesitar que el cliente repita el código EB o la palabra clave.
    _campana_activa_nombre = CAMPANA_ACTIVA_POR_TELEFONO.get(phone)
    if _campana_activa_nombre and _campana_activa_nombre in CAMPANAS:
        _c = CAMPANAS[_campana_activa_nombre]
        _detalle_campana = f"{_c.get('caption','')} {_c.get('cuerpo','')}".strip()
        messages = [{"role": "user",
                     "content": f"[CAMPAÑA ACTIVA DE ESTE CLIENTE: la conversación viene de un anuncio "
                                f"sobre esta propiedad específica — úsala para responder preguntas vagas "
                                f"del cliente (ubicación, precio, características) sin que tenga que "
                                f"repetir el código o nombre. Datos reales de la propiedad:\n{_detalle_campana[:800]}]"},
                    {"role": "assistant",
                     "content": "Entendido, tengo los datos de esa propiedad a la mano para responder "
                                "cualquier pregunta sobre ella."}
                   ] + messages

    if es_primer_turno:
        mem_resumen = memoria_resumen_para_max(phone)
        if mem_resumen:
            # Agregar como mensaje de sistema al inicio del historial
            messages = [{"role": "user",
                         "content": f"[CONTEXTO PREVIO DE ESTE PROSPECTO: {mem_resumen}] "
                                    f"Recuerda esta informacion para personalizar la atencion "
                                    f"sin repetir preguntas ya respondidas."},
                        {"role": "assistant",
                         "content": "Entendido, tengo el contexto de este prospecto y lo usare "
                                    "para darle atencion personalizada sin repetir preguntas."}
                       ] + messages
            print(f"[MAX-MEM] Contexto previo inyectado para {phone}: {mem_resumen[:80]}", flush=True)
        # Nombre de perfil de WhatsApp (lo manda Wati automaticamente). NO es
        # verdad absoluta -- a veces es un nombre real (ej. "Oscar Vargas"),
        # a veces es el nombre de un negocio/rol generico (ej. "Gerencia de
        # Ventas"). Se pasa como PISTA, no como dato confirmado, para que MAX
        # decida: si parece nombre de persona, lo puede usar directo o
        # confirmarlo con un "¿Angel, verdad?" en vez de preguntar de cero;
        # si parece generico, lo ignora y pregunta normal. Esto evita el caso
        # real donde un cliente respondio la palabra clave de un anuncio
        # ("BELLA") a la pregunta de nombre, y MAX la tomo como nombre propio
        # sin cruzarla contra el nombre real de WhatsApp que ya se tenia.
        if sender_name and sender_name.strip():
            messages = [{"role": "user",
                         "content": f"[PERFIL DE WHATSAPP: el nombre que aparece en el perfil de "
                                    f"este contacto es '{sender_name.strip()}'. Puede ser su nombre "
                                    f"real o el nombre de un negocio/rol generico -- usa tu criterio. "
                                    f"Si más adelante el cliente da un nombre distinto (ej. respondiendo "
                                    f"a tu pregunta de '¿cómo te llamas?'), y ese nombre coincide con una "
                                    f"palabra clave de un anuncio/campaña en vez de sonar a nombre propio, "
                                    f"sospecha que no es su nombre real y confírmalo o usa el del perfil.]"},
                        {"role": "assistant",
                         "content": "Entendido, tomo nota del nombre de perfil como referencia."}
                       ] + messages
    fichas_enviadas_ok = 0   # fichas realmente confirmadas (enviada=True) este turno
    fichas_intentadas = 0    # llamadas a herramientas de ficha, con o sin exito
    ultima_liga = None       # ultima liga vista, para recuperar el envio si hace falta
    guardia_reintento = False  # una vuelta extra para que MAX envíe de verdad la ficha que prometió
    try:
        contexto_cliente = memoria_resumen_para_max(phone)
    except Exception:
        contexto_cliente = ""
    for _ in range(6):  # máx 6 vueltas de herramientas
        resp = call_claude(messages, contexto_cliente)
        content = resp.get("content", [])
        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        texts = [b.get("text", "") for b in content if b.get("type") == "text"]
        if resp.get("stop_reason") != "tool_use":
            final = "\n".join(t for t in texts if t).strip() or "¿Me repites por favor? 🙂"
            # GUARDIA: si el mensaje afirma un envío de ficha que nunca ocurrió,
            # no dejamos pasar la mentira. Intentamos el envío real o damos la liga.
            if _afirma_envio_ficha(final) and fichas_enviadas_ok == 0:
                print(f"[MAX-GUARDIA] Confirmacion de ficha SIN envio real "
                      f"(intentadas={fichas_intentadas}, liga={bool(ultima_liga)}). "
                      f"Interceptando.", flush=True)
                # 28-nov-2026: antes de rendirse, MAX tiene UNA vuelta más para enviar la ficha
                # de verdad (p. ej. el cliente dijo "la de 13,300, la 4" y MAX no usó la herramienta).
                # Al cliente nunca se le dice "problema técnico".
                if not ultima_liga and not guardia_reintento:
                    guardia_reintento = True
                    messages.append({"role": "assistant", "content": content})
                    messages.append({"role": "user", "content":
                        "[AVISO DEL SISTEMA, no lo menciones al cliente: dijiste que enviaste una ficha pero NO "
                        "usaste ninguna herramienta de envío, así que al cliente no le llegó nada. Envíala AHORA "
                        "con seleccionar_de_lista (si el cliente eligió un número de la lista) o con "
                        "enviar_ficha_liga (si ya tienes la liga); si no sabes cuál es, búscala primero. "
                        "Después contesta normal, sin disculpas técnicas.]"})
                    continue
                recuperada = False
                if ultima_liga:
                    # Reintento real de envio antes de rendirnos.
                    try:
                        r = enviar_ficha_liga(phone, ultima_liga)
                        recuperada = bool(r.get("enviada"))
                    except Exception as e:
                        print(f"[MAX-GUARDIA] Reintento fallo: {e}", flush=True)
                if recuperada:
                    final = ("Listo! Ya te mande la ficha con foto y liga oficial.\n"
                             "Que te parece? La vemos con calma o te muestro otra opcion?")
                elif ultima_liga:
                    final = ("Aquí tienes la ficha completa, con fotos y todos los detalles:\n"
                             f"{ultima_liga}\n\n"
                             "¿Le echas un ojo y me dices si te late o te busco otra?")
                else:
                    final = ("Para mandarte exactamente la que quieres, ¿me confirmas cuál es? "
                             "Dime el número de la lista o el precio y te la envío con fotos 🙌")
            append_history(phone, "assistant", final)
            return final
        # registrar el turno del asistente con sus tool_use
        messages.append({"role": "assistant", "content": content})
        results = []
        for tu in tool_uses:
            out = run_tool(tu["name"], tu.get("input", {}), phone)
            # Rastrear ligas vistas (busqueda / seleccion / envio) para poder
            # recuperar el envio si MAX alucina la confirmacion mas adelante.
            args = tu.get("input", {})
            if isinstance(args, dict) and args.get("liga"):
                ultima_liga = args["liga"]
            if isinstance(out, dict):
                liga_out = out.get("liga")
                if liga_out:
                    ultima_liga = liga_out
                props = out.get("propiedades")
                if isinstance(props, list) and props and isinstance(props[0], dict) and props[0].get("liga"):
                    ultima_liga = props[0]["liga"]
            # Contabilizar envios de ficha reales.
            if tu["name"] in FICHA_TOOLS:
                fichas_intentadas += 1
                if isinstance(out, dict) and out.get("enviada") is True:
                    fichas_enviadas_ok += 1
            results.append({"type": "tool_result", "tool_use_id": tu["id"],
                            "content": json.dumps(out, ensure_ascii=False)})
        messages.append({"role": "user", "content": results})
    append_history(phone, "assistant", "Dame un momento, ya te comparto la información. 🙌")
    return "Dame un momento, ya te comparto la información. 🙌"

# ------------------------------------------------------------------
# CAMPAÑAS ACTIVAS — respuesta inmediata con ficha exacta
# Cuando el mensaje menciona un desarrollo en campaña, MAX manda la
# ficha (foto + datos + liga oficial) EN SEGUNDOS, y luego califica.
# ------------------------------------------------------------------
# ==================================================================
# GUÍAS DE CONTENIDO EDUCATIVO (códigos AM-GUIA-XX)
# Texto EXACTO aprobado por Javier — nunca parafrasear ni inventar.
# ==================================================================
GUIAS = {
    "renta": {
        "codigo": "AM-GUIA-07-RENTA",
        "claves": ["am-guia-07-renta", "guia-07-renta"],
        "texto": (
            "🏠 *RENTAR TU PROPIEDAD SIN UN BUEN PROCESO PUEDE COSTARTE MUCHO MÁS QUE UNA MENSUALIDAD.*\n\n"
            "Tener un inquilino no garantiza recibir la renta puntualmente, cuidar tu patrimonio o "
            "recuperar la propiedad en buenas condiciones.\n\n"
            "Antes de entregar las llaves, considera tres pasos fundamentales:\n"
            "1️⃣ Investiga identidad, ingresos y referencias con la autorización correspondiente.\n"
            "2️⃣ Utiliza un contrato adecuado y define claramente garantías, mantenimiento, servicios y obligaciones.\n"
            "3️⃣ Documenta el inventario, el estado de entrega, los pagos y toda la comunicación.\n\n"
            "En Acierta Max no sólo promovemos propiedades. Podemos ayudarte a investigar al prospecto, "
            "formalizar el arrendamiento, documentar la entrega y dar seguimiento a la administración de tu inmueble.\n\n"
            "🏠 ¿Quieres poner tu propiedad en renta?\n"
            "🔑 ¿Estás buscando una propiedad para rentar?\n"
            "📄 ¿Ya tienes un prospecto y necesitas apoyo?\n"
            "📊 ¿Buscas administración profesional?\n\n"
            "Para solicitar una llamada directa con un asesor, escribe: *\n\n"
            "🌐 www.aciertamax.com — miles de propiedades disponibles en la ZMG, sujetas a confirmación.\n\n"
            "_NO COMPRES, VENDAS O RENTES SIN TENER CERTEZA._\n"
            "_La investigación de prospectos debe realizarse con su autorización y conforme a las disposiciones "
            "aplicables en materia de privacidad y protección de datos personales._"
        ),
        "pregunta": "¿Cuál de las 4 describe mejor tu situación — poner en renta, buscar para rentar, ya tienes prospecto, o administración?",
    },
}

GUIAS_ENVIADAS = {}  # phone -> set de guías ya enviadas en esta conversación

def detectar_guia(texto):
    t = texto.lower()
    for nombre, g in GUIAS.items():
        if any(k in t for k in g["claves"]):
            return nombre, g
    return None, None

def enviar_guia(phone, nombre):
    g = GUIAS.get(nombre)
    if not g:
        return {"error": f"guía desconocida: {nombre}"}
    if nombre in GUIAS_ENVIADAS.get(phone, set()):
        return {"enviada": False, "nota": "esta guía ya se envió en esta conversación; no la repitas"}
    ok = wati_send_text(phone, g["texto"])
    if not ok:
        return {"enviada": False, "error": "el envío falló; no confirmes al cliente, avisa que hubo un problema"}
    GUIAS_ENVIADAS.setdefault(phone, set()).add(nombre)
    return {"enviada": True, "pregunta_seguimiento": g["pregunta"]}

CAMPANAS = {
    "block": {
        "claves": ["block", "iteso", "the block", "eb-wg7125"],
        "foto": "https://assets.easybroker.com/property_images/6057125/107111726/EB-WG7125.png",
        "caption": "🏙 THE BLOCK EASY LIVING — Vive más. Muévete menos.\n📍 Periférico Sur M. Gómez Morín 8331, a un paso de ITESO\n💰 RENTA $18,000/mes · Amueblado disponible",
        "cuerpo": ("🛏 1 recámara amplia con baño y clóset · 🛁 medio baño de visitas · "
                   "📐 65 m² · 🚗 estacionamiento · piso 4\n\n"
                   "✨ Roof garden panorámico, salón social, áreas lounge y home office, "
                   "lavandería equipada, seguridad y acceso controlado.\n"
                   "📍 Acceso inmediato a ITESO, Periférico Sur, López Mateos, zona industrial "
                   "(HP, Flex, Continental, Tata), Punto Sur y Galerías Santa Anita.\n\n"
                   "🔗 Ficha completa con las 11 fotos:\n"
                   "https://www.aciertamax.com/property/iteso-amplio-departamento-nuevo-vista-panoramica-roof-garden-ubicacion-premium?agent=javier373&lang=es\n\n"
                   "Acierta Max — EXCLUSIVA · Socio AMPI, certificado ✅"),
        "seguimiento": "¿La buscas para ti o para alguien más? Si gustas te agendo una visita esta misma semana 🙌",
    },
    "santa_ana": {
        "claves": ["santa ana", "santaana", "santa ana 360", "eb-wl2602"],
        "foto": "https://assets.easybroker.com/property_images/6102602/108091829/EB-WL2602.png",
        "caption": "🏡 SANTA ANA 360 — Zapopan sur, a minutos de Bugambilias\n📍 Santa Ana Tepetitlán, Zapopan\n💰 VENTA $1,820,000 MXN",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños completos · 📐 53 m² · 🚗 estacionamiento "
                   "techado · piso 3 · construido en 2022\n\n"
                   "✨ Equipamiento superior: filtración de agua total, purificador UV, "
                   "persianas blackout, cocina con granito, todo eléctrico.\n"
                   "🏢 Vigilancia 24h, roof garden, asadores, áreas verdes, pet friendly.\n"
                   "💳 Se aceptan créditos bancarios, INFONAVIT y recursos propios. "
                   "Libre de gravamen, disponibilidad inmediata.\n\n"
                   "🔗 Ficha completa con las 22 fotos:\n"
                   "https://www.aciertamax.com/property/departamento-equipado-de-2-recamaras-en-santa-ana-360-cerca-de-bugambilias?agent=javier373&lang=es\n\n"
                   "Acierta Max — EXCLUSIVA · Socio AMPI, certificado ✅"),
        "seguimiento": "¿Lo comprarías con crédito bancario, INFONAVIT o recursos propios? Con eso te digo el paso a paso y te agendo visita 🙌",
    },
    "bellavittoria": {
        "claves": ["bella", "vittoria", "bellavittoria", "eb-vi0283", "eb-vi0277"],
        "foto": "https://acierta.pro/assets/openhouse/bv-03-sala-cocina.jpg",
        "caption": "🏛 BELLA VITTORIA — Vive el estilo de vida que mereces\n📍 Cobre 4232, Lomas de la Victoria, Tlaquepaque (dentro de Periférico)\n💰 🔥 SOLO 3 DEPTOS a $2,950,000 (antes $3,450,000) · ahorras $500,000 · hasta el 15 de diciembre",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 70–75 m² · 🚗 1-2 cajones "
                   "(opción con preparación para auto eléctrico) · A ESTRENAR\n\n"
                   "✨ Tenemos *20 departamentos disponibles* — diferentes niveles y vistas, con "
                   "lobby tipo hotel, roof top panorámico equipado, terraza de eventos, "
                   "asadores, juegos infantiles, sala de juegos, seguridad 24h.\n"
                   "📍 A minutos de Plaza del Sol, dentro de Periférico.\n"
                   "💳 Créditos bancarios e INFONAVIT/COFINAVIT · Entrega inmediata · "
                   "Documentación 100% en regla, registrado ante PROFECO.\n\n"
                   "🔗 Ficha completa con fotos y video:\n"
                   "https://www.aciertamax.com/property/tu-mejor-decision-inmobiliaria-esta-en-bella-vittoria?agent=javier373&lang=es\n\n"
                   "Acierta Max — EXCLUSIVA · Socio AMPI, certificado ✅"),
        "seguimiento": "¿Lo buscas para vivir o como inversión? Hay unidades desde ese precio y te puedo agendar visita al desarrollo esta semana 🙌",
    },
    # DÚO 24 (GIG) — el anuncio de duo24.com.mx manda al cliente a escribir solo "DUO" (27-nov-2026).
    # La palabra suelta "duo" se reconoce en detectar_campana con límite de palabra.
    "duo24": {
        "claves": ["duo24", "duo 24", "dúo 24", "dúo24", "duo24.com.mx"],
        "foto": "https://www.duo24.com.mx/assets/IMG0926568001703800579.jpg",
        "caption": "🏙 DÚO 24 NEW LIVING — departamentos a estrenar en 2 torres de 24 niveles\n📍 Av. López Mateos Sur 4255, Loma Bonita, Zapopan (a 3 min de Plaza del Sol)\n💰 VENTA desde $4,043,993",
        "cuerpo": ("🛏 1 recámara · 49–53 m² · 1 baño · 1 cajón — desde $4,043,993\n"
                   "🛏 2 recámaras · 80–101 m² · 2 baños · 2 cajones — desde $4,876,848\n"
                   "🛏 3 recámaras · 103–116 m² · 2 baños · 2 cajones — desde $5,937,396\n"
                   "🌿 Torre B: un único 2 recámaras con terraza de 33 m² — $6,370,343\n\n"
                   "El precio cambia por nivel y vista; en la visita te mostramos la unidad exacta.\n"
                   "Lista de precios de octubre 2026, sujeta a cambio sin previo aviso.\n\n"
                   "🎁 *IMPORTANTE:* en tu visita y al hacer tu compra, exige tu electrodoméstico: "
                   "*centro de lavado o refrigerador*. Pídelo desde que levantas tu oferta, para que quede incluido.\n\n"
                   "🔗 www.duo24.com.mx\n\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Es para vivir o para invertir? Y ¿cuántas recámaras buscas? Con eso te digo qué modelo te queda y te agendo la visita 🙌",
    },
    "villa_dhara": {
        "claves": ["villa dhara", "dhara", "parque morelos", "eb-wg7913"],
        "foto": "https://assets.easybroker.com/property_images/6057913/107125331/EB-WG7913.png",
        "caption": "🌿 VILLA DHARA — El loft con terraza privada frente al Parque Morelos\n📍 El Retiro, Centro de Guadalajara\n💰 RENTA $14,000/mes · o VENTA $2,295,000 MXN",
        "cuerpo": ("🛏 1 recámara · 🛁 1 baño completo · 📐 74 m² en total: ~55 m² + TERRAZA PRIVADA de ~20 m² · "
                   "a estrenar (2025) · totalmente AMUEBLADO · sala de doble altura\n\n"
                   "✨ Amenidades: gimnasio, biblioteca, salas de trabajo, ludoteca, huerto urbano, "
                   "terrazas panorámicas, elevador, vigilancia 24/7.\n"
                   "📍 A minutos caminando de Hospital Civil, Centro Médico, Catedral, "
                   "San Juan de Dios, Ciudad Creativa Digital y Línea 3 del Tren Ligero.\n"
                   "💳 En venta acepta créditos bancarios e INFONAVIT/COFINAVIT. Mantenimiento $1,500.\n\n"
                   "🔗 Ficha completa con las 11 fotos:\n"
                   "https://www.aciertamax.com/property/el-departamento-mas-exclusivo-de-villa-dhara-terraza-privada-74-m-amueblado?agent=javier373&lang=es\n\n"
                   "Acierta Max — EXCLUSIVA · Socio AMPI, certificado ✅"),
        "seguimiento": "Este loft es único en el desarrollo: ¿te interesa para RENTARLO y vivirlo, o para COMPRARLO como inversión (ideal Airbnb)? 🙌",
    },
    "eleve": {
        "claves": ["eleve", "élevé", "valle real", "torre eleve", "eb-wm2996"],
        "foto": "https://assets.easybroker.com/property_images/6112996/108314367/EB-WM2996.jpg",
        "caption": "🏙 ÉLEVÉ VALLE REAL — Exclusiva de Acierta Max en renta\n📍 Valle Real, Zapopan\n💰 RENTA $37,000/mes",
        "cuerpo": ("🛏 3 recámaras (cada una con baño completo) · 🛁 3 baños + 1 medio baño · "
                   "📐 247 m² de construcción · 🚗 2 cajones + bodega en sótano · piso 6 · A ESTRENAR\n\n"
                   "✨ Vista directa al Campo de Golf Las Lomas, ventanales de piso a techo, cocina "
                   "con barra de granito equipada, terraza integrada a sala-comedor. Torre de 15 niveles.\n"
                   "🏢 Amenidades: alberca, gimnasio, jacuzzi, salón de usos múltiples, seguridad 24h, "
                   "elevador, circuito cerrado, portero.\n"
                   "📍 Zona Valle Real, una de las más exclusivas de Zapopan.\n\n"
                   "🔗 Ficha completa con las 36 fotos:\n"
                   "https://www.aciertamax.com/property/extraordinario-departamento-valle-real-torre-de-lujo-eleve-valle-real-zapopan?agent=javier373&lang=es\n\n"
                   "Acierta Max — EXCLUSIVA · Socio AMPI, certificado ✅"),
        "seguimiento": "Es una de nuestras exclusivas de mayor nivel — ¿te gustaría agendar una visita esta semana? 🙌",
    },
    "cuarta500": {
        "claves": ["cuarta 500", "eb-tm8375"],
        "foto": None,
        "caption": "🏡 CASA EN VENTA EN CUARTA 500 — Zapopan\n📍 Jardines de Nuevo México, Zapopan\n💰 VENTA $3,200,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños completos + 1 medio baño · 📐 129 m² · 🚗 2 estacionamientos\n\n"
                   "✨ Casa en condominio, roof garden privado, excelente iluminación natural. "
                   "El condominio cuenta con alberca, terraza para eventos, áreas recreativas y seguridad 24/7.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-en-venta-en-cuarta-500?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita, o prefieres que te platique de opciones similares en la zona? 🙌",
    },
    "paneles_solares": {
        "claves": ["paneles solares", "capital norte casa", "eb-uo2612"],
        "foto": None,
        "caption": "⚡ CASA CON PANELES SOLARES — Capital Norte, Zapopan\n📍 Capital Norte, Zapopan\n💰 VENTA $4,000,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 4 baños · 📐 170 m² · 🚗 2 estacionamientos\n\n"
                   "✨ 8 paneles solares, cargador para vehículo eléctrico, elementos de automatización "
                   "para ahorro operativo. Zona residencial en crecimiento.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-con-paneles-solares-en-venta-a-super-precio?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y equipamiento sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita para conocerla? 🙌",
    },
    "coto_pamplona": {
        "claves": ["coto pamplona", "la moraleja", "eb-vf2094"],
        "foto": None,
        "caption": "🔑 CASA EN COTO PAMPLONA — La Moraleja, Zapopan\n📍 Coto Pamplona, La Moraleja, Zapopan\n💰 VENTA $2,990,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños completos + 1 medio baño · 📐 116 m² · 🚗 2 estacionamientos\n\n"
                   "✨ Casa reciente dentro de condominio, por menos de $3 millones. Buena opción para "
                   "primer patrimonio. El desarrollo ofrece alberca y seguridad.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casas-en-venta-en-coto-pamplona-la-moraleja?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿La buscas para vivir o como primer patrimonio? Te puedo mostrar más opciones similares 🙌",
    },
    "san_gonzalo": {
        "claves": ["bosques de san gonzalo", "san gonzalo", "eb-sh4027"],
        "foto": None,
        "caption": "🏠 CASA EN BOSQUES DE SAN GONZALO — Zapopan\n📍 Bosques de San Gonzalo, Zapopan\n💰 VENTA $2,950,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños completos + 1 medio baño · 📐 115 m² · 🚗 2 estacionamientos\n\n"
                   "✨ Casa dentro de coto privado, terraza, vigilancia privada, lista para habitar.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-en-venta-3537e4d3-bf08-4758-b871-57f91038d222?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "madeiras_casa": {
        "claves": ["madeiras", "valle imperial casa venta", "eb-vh7108"],
        "foto": None,
        "caption": "✨ CASA NUEVA EN MADEIRAS — Capital Norte, Zapopan\n📍 Madeiras, Capital Norte / Valle Imperial, Zapopan\n💰 VENTA $4,290,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños completos + 2 medios baños · 📐 133 m² · 🚗 2 estacionamientos\n\n"
                   "✨ A estrenar, con rooftop, cocina integral, dos áreas de TV, área de lavado. "
                   "Al norte de Zapopan, cerca de colegios y vialidades importantes, acceso controlado.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-nueva-en-venta-fraccionamiento-madeiras-capital-norte-zapopan-jalisco?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita esta semana? 🙌",
    },
    "americana_renta": {
        "claves": ["colonia americana renta", "americana depto", "eb-wd4269"],
        "foto": None,
        "caption": "🌆 DEPARTAMENTO AMUEBLADO EN RENTA — Colonia Americana\n📍 Colonia Americana, Guadalajara\n💰 RENTA $17,800/mes",
        "cuerpo": ("🛏 1 recámara · 🛁 1 baño · 📐 52 m² · 🚗 2 estacionamientos · ✅ Mantenimiento incluido\n\n"
                   "✨ Amueblado, cocina equipada, A/C, área de lavado, roof garden. No se aceptan mascotas. "
                   "Cerca de restaurantes, cafeterías y vida cultural.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-en-renta-col-americana-guadalajara-jal-americana?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿La buscas para ti o para alguien más? ¿Te agendo una visita? 🙌",
    },
    "tres_lagos": {
        "claves": ["tres lagos", "lomas de independencia", "eb-wi3326"],
        "foto": None,
        "caption": "🏊 DEPARTAMENTO AMUEBLADO EN RENTA — Tres Lagos\n📍 Tres Lagos, Lomas de Independencia, Guadalajara\n💰 RENTA $17,500/mes",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 70 m² · 🚗 1 estacionamiento techado · "
                   "✅ Mantenimiento e internet incluidos · piso 10\n\n"
                   "✨ Amenidades: alberca semiolímpica, gimnasio, casa club, terraza con asadores, "
                   "salón de eventos, ludoteca.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-amueblado-en-renta-en-el-desarrollo-tres-lagos?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿La buscas para vivir en pareja o familia pequeña? ¿Te agendo una visita? 🙌",
    },
    "soare_solares": {
        "claves": ["soaré solares", "soare solares", "eb-wc2454"],
        "foto": None,
        "caption": "✨ DEPARTAMENTO NUEVO EN RENTA — Soaré Solares\n📍 Soaré Solares, Zapopan\n💰 RENTA $23,900/mes",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 77 m² · 🚗 2 estacionamientos subterráneos · "
                   "✅ Mantenimiento incluido · piso 4\n\n"
                   "✨ A/C, persianas. Torre con gimnasio, coworking, wine bar, pet park, terraza social, "
                   "juegos infantiles, seguridad 24/7.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-en-renta-soare-solares-solares?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita esta semana? 🙌",
    },
    "sendas_residencial": {
        "claves": ["sendas residencial", "eb-wl4728"],
        "foto": None,
        "caption": "🏡 CASA EN RENTA — Sendas Residencial, Capital Norte\n📍 Sendas Residencial, Capital Norte, Zapopan\n💰 RENTA $25,000/mes",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños completos + 1 medio baño · 📐 209 m² · 🚗 2 estacionamientos · "
                   "✅ Mantenimiento incluido\n\n"
                   "✨ Jardín, estudio, preparación para roof garden. Se renta sin amueblar. "
                   "Fraccionamiento con seguridad 24/7, casa club, alberca, gimnasio, terraza, áreas verdes y deportivas.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/la-casa-mas-linda-en-sendas-residencial-capital-norte?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "valle_imperial_casa": {
        "claves": ["imperio bizantino", "eb-wh8200"],
        "foto": None,
        "caption": "🌿 CASA EN RENTA — Valle Imperial\n📍 Coto Imperio Bizantino, Valle Imperial, Zapopan\n💰 RENTA $25,000/mes",
        "cuerpo": ("🛏 3 recámaras · 🛁 3 baños · 📐 240 m² · 🚗 2 estacionamientos · ✅ Mantenimiento incluido · 3 niveles\n\n"
                   "✨ Estudio adaptable (oficina, sala de TV o 4ta recámara), jardín privado, roof garden "
                   "con barra y pérgola, A/C, seguridad 24 horas.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-en-renta-en-valle-imperial-dentro-de-coto-valle-imperial-casa-en-condominio?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita esta semana? 🙌",
    },
    "del_fresno": {
        "claves": ["del fresno", "eb-sl4702"],
        "foto": None,
        "caption": "🏡 DEPARTAMENTO NUEVO EN DEL FRESNO — Guadalajara\n📍 Del Fresno, Guadalajara\n💰 VENTA $2,100,000 MXN",
        "cuerpo": ("🛏 2 recámaras · 🛁 1 baño · 📐 49 m²\n\n"
                   "✨ A estrenar, sala-comedor, cocina integral, conexión para centro de lavado, "
                   "clósets. Buen precio de entrada, cerca de vialidades importantes.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-nuevo-a-estrenar-en-colonia-del-fresno?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Lo buscas para primer patrimonio o para invertir? 🙌",
    },
    "zona_centro_oblatos": {
        "claves": ["zona centro", "oblatos", "eb-rr9019"],
        "foto": None,
        "caption": "🏙 DEPARTAMENTO NUEVO EN ZONA CENTRO — Guadalajara\n📍 Zona Centro-Oblatos, Guadalajara\n💰 VENTA $2,759,885 MXN",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 58.85 m²\n\n"
                   "✨ Entrega inmediata, estacionamiento subterráneo, elevadores, chapas digitales. "
                   "Amenidades: gimnasio, alberca, asoleaderos, asadores, coworking, seguridad.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamentos-en-zona-centro-de-guadalajara?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Lo buscas para vivir o como inversión de renta? 🙌",
    },
    "coto_sienna": {
        "claves": ["coto sienna", "sienna", "eb-vh4793"],
        "foto": None,
        "caption": "🏡 CASA NUEVA EN CAPITAL NORTE — Coto Sienna, Zapopan\n📍 Capital Norte, Zapopan\n💰 VENTA $4,450,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 3 baños · 📐 177 m²\n\n"
                   "✨ A estrenar dentro de coto, distribución funcional, estilo contemporáneo, "
                   "zona residencial con crecimiento y plusvalía.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-a-estrenar-en-venta-en-capital-norte-coto-sienna-capital-norte?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "lafayette": {
        "claves": ["lafayette", "eb-wa3089"],
        "foto": None,
        "caption": "🌆 DEPARTAMENTO EN AMERICANA LAFAYETTE — Guadalajara\n📍 Americana Lafayette, Guadalajara\n💰 VENTA $4,150,000 MXN",
        "cuerpo": ("🛏 2 recámaras · 🛁 1 baño · 📐 93 m²\n\n"
                   "✨ Espacios amplios, sala-comedor, cocina integral, balcón, clósets, estacionamiento. "
                   "Zona con gran actividad cultural, gastronómica y urbana.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/excelente-departamento-en-venta-en-colonia-americana-lafayette?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Lo buscas para vivir o para tu portafolio de inversión? 🙌",
    },
    "coto_avellana": {
        "claves": ["coto avellana", "avellana", "eb-oy3981"],
        "foto": None,
        "caption": "🏡 CASA EN COTO AVELLANA — Zapopan\n📍 Coto Avellana, Zapopan (a un costado de Bugambilias)\n💰 VENTA $4,900,000 MXN",
        "cuerpo": ("🛏 3 recámaras · 🛁 2 baños · 📐 200 m²\n\n"
                   "✨ Casa dentro de coto, buena relación precio-ubicación-superficie, "
                   "entorno residencial familiar.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/casa-en-coto-avellana-zapopan?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Precio y disponibilidad sujetos a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "americana_28k": {
        "claves": ["eb-vw1515"],
        "foto": None,
        "caption": "✨ DEPARTAMENTO AMUEBLADO EN RENTA — Colonia Americana\n📍 Colonia Americana, Guadalajara\n💰 RENTA $28,000/mes",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 118.44 m²\n\n"
                   "✨ Completamente amueblado, amplios espacios, sala-comedor, cocina integral. "
                   "Ideal para ejecutivos, parejas o profesionistas.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-en-renta-amueblado-col-americana-guadalajara-jalisco?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "loft_providencia": {
        "claves": ["loft providencia", "eb-vs9049"],
        "foto": None,
        "caption": "✨ LOFT EN RENTA — Providencia, Guadalajara\n📍 Providencia, Guadalajara\n💰 RENTA $25,500/mes",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 108 m²\n\n"
                   "✨ A estrenar, diseño contemporáneo, espacios amplios. Zona residencial y ejecutiva "
                   "de las más reconocidas de Guadalajara.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-en-renta-a-estrenar-en-providencia-tipo-loft-prados-de-providencia?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "solares_zona_real": {
        "claves": ["zona real", "eb-wj9214"],
        "foto": None,
        "caption": "🌟 DEPARTAMENTO AMUEBLADO EN RENTA — Solares, Zona Real\n📍 Solares, Zona Real, Zapopan\n💰 RENTA $27,000/mes",
        "cuerpo": ("🛏 2 recámaras · 🛁 2 baños · 📐 125 m²\n\n"
                   "✨ Completamente amueblado, espacios generosos, excelente presentación. "
                   "Ideal para ejecutivos, parejas o familias pequeñas.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-amueblado-en-renta-en-solares-zona-real?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
    "americana_18k": {
        "claves": ["eb-tu9644"],
        "foto": None,
        "caption": "🌆 DEPARTAMENTO AMUEBLADO EN RENTA — Colonia Americana\n📍 Colonia Americana, Guadalajara\n💰 RENTA $18,500/mes",
        "cuerpo": ("🛏 1 recámara · 🛁 1 baño · 📐 57 m²\n\n"
                   "✨ Amueblado, ideal para ejecutivo, profesionista o pareja. Cerca de servicios, "
                   "restaurantes y corredores importantes.\n\n"
                   "🔗 Ficha completa con fotos:\nhttps://www.aciertamax.com/property/departamento-amueblado-en-renta-en-la-americana-guadalajara?agent=javier373&lang=es\n\n"
                   "🔵 Propiedad compartida. Renta y disponibilidad sujetas a confirmación.\n"
                   "Acierta Max — Socio AMPI, certificado ✅"),
        "seguimiento": "¿Te gustaría agendar una visita? 🙌",
    },
}

# ------------------------------------------------------------------
# CAMPAÑAS SEMANALES (desde campanas_semana.json — actualizar_campanas.py)
# Se suman a las CAMPANAS curadas a mano arriba, sin pisarlas si el
# mismo código EB ya existe. Solo usa datos reales extraídos de cada
# ficha — nunca inventa amenidades ni descripciones.
# ------------------------------------------------------------------
def _cargar_campanas_semanales():
    try:
        with open("campanas_semana.json", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print("[MAX] Sin campanas_semana.json: solo las campañas curadas a mano.", flush=True)
        return
    ebs_existentes = set()
    for c in CAMPANAS.values():
        for clave in c.get("claves", []):
            if clave.startswith("eb-"):
                ebs_existentes.add(clave)
    agregadas = 0
    for p in data.get("propiedades", []):
        eb = (p.get("codigo_eb") or "").lower()
        if not eb or eb in ebs_existentes:
            continue
        clave_interna = f"auto_{eb.replace('eb-', '')}"
        precio = p.get("precio")
        precio_fmt = f"${precio:,.0f} MXN" if precio else "consultar precio"
        unidad = "/mes" if p.get("operacion") == "RENTA" else ""
        partes = []
        if p.get("recamaras"): partes.append(f"🛏 {p['recamaras']} rec")
        if p.get("banos"): partes.append(f"🛁 {p['banos']} baños")
        if p.get("m2"): partes.append(f"📐 {p['m2']} m²")
        if p.get("estacionamientos"): partes.append(f"🚗 {p['estacionamientos']} estacionamientos")
        titulo = p.get("titulo") or f"Propiedad en {p.get('municipio', 'ZMG')}"
        ubicacion = p.get("colonia") or p.get("municipio", "ZMG")
        cp_txt = f" (CP {p['codigo_postal']})" if p.get("codigo_postal") else ""
        amenidades_txt = ""
        if p.get("amenidades"):
            amenidades_txt = f"\n\n✨ {', '.join(p['amenidades'][:8])}"
        CAMPANAS[clave_interna] = {
            "claves": [eb],
            "foto": p.get("foto"),
            "caption": f"🏡 {titulo}\n📍 {ubicacion}{cp_txt}\n💰 {precio_fmt}{unidad} en {p.get('operacion', '')}",
            "cuerpo": (" · ".join(partes) + amenidades_txt +
                      f"\n\n🔗 Ficha completa con fotos:\n{p.get('liga', '')}\n\n"
                      f"🔵 Propiedad compartida. Precio, disponibilidad y amenidades sujetos a confirmación en la ficha oficial.\n"
                      f"Acierta Max — Socio AMPI, certificado ✅"),
            "seguimiento": "¿Te gustaría agendar una visita, o buscamos opciones similares? 🙌",
            "colonia": p.get("colonia"), "codigo_postal": p.get("codigo_postal"),
        }
        agregadas += 1
    print(f"[MAX] Campañas semanales cargadas: {agregadas} nuevas desde campanas_semana.json "
          f"(generadas: {data.get('generado', '?')})", flush=True)

_cargar_campanas_semanales()

def detectar_campana(texto):
    t = texto.lower()
    if "duo24" in CAMPANAS and re.search(r"(?<![a-zñáéíóú])d[uú]o(?![a-zñáéíóú])", t):
        return "duo24", CAMPANAS["duo24"]
    for nombre, c in CAMPANAS.items():
        if any(k in t for k in c["claves"]):
            return nombre, c
    return None, None

def _resolver_foto(campana):
    """Si la campaña no trae foto fija, la busca en vivo (og:image) de su
    liga oficial — mismo mecanismo probado en enviar_ficha_liga."""
    if campana.get("foto"):
        return campana["foto"]
    liga = campana.get("cuerpo", "")
    m = re.search(r'https://www\.aciertamax\.com/property/\S+', liga)
    if not m:
        return None
    url = m.group(0).rstrip(".,)")
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            mm = re.search(r'property="og:image"\s+content="([^"]+)"', r.text) or \
                 re.search(r'content="([^"]+)"\s+property="og:image"', r.text)
            if mm:
                return mm.group(1).replace("&amp;", "&")
    except Exception:
        pass
    return None

def responder_campana(phone, texto, campana):
    """Ficha inmediata (foto + cuerpo + seguimiento) y deja registro
    en la memoria para que el agente continúe con contexto."""
    foto = _resolver_foto(campana)
    ok_img = wati_send_image(phone, foto, campana["caption"]) if foto else False
    if not ok_img:
        wati_send_text(phone, campana["caption"])
    wati_send_text(phone, campana["cuerpo"])
    if campana is CAMPANAS.get("bellavittoria") and hora_gdl()[:10] <= "2026-12-15":
        wati_send_text(phone, PROMO_BV_NAVIDAD)
    wati_send_text(phone, campana["seguimiento"])
    for nombre_c, c in CAMPANAS.items():
        if c is campana:
            FICHAS_ENVIADAS.setdefault(phone, set()).add(nombre_c)
            break
    append_history(phone, "user", texto)
    append_history(phone, "assistant",
        f"[Envié la ficha oficial de campaña con foto, datos y liga] {campana['caption']} "
        f"Y pregunté: {campana['seguimiento']}")
    threading.Thread(target=_campana_avisar_asesor, args=(phone, texto, campana), daemon=True).start()


def _campana_avisar_asesor(phone, texto, campana):
    """Al pedir un desarrollo (BELLAVITTORIA, ELEVE, VILLADHARA, ITESO…), crea o actualiza el expediente
    en el CRM y avisa de inmediato al asesor. Si el cliente ya tiene asesor, va a ese mismo; si no, al
    asesor fijo del desarrollo (variable ASESOR_<DESARROLLO>, p. ej. ASESOR_BELLAVITTORIA=Ubaldo Mendez) o por turno."""
    if time.time() - AVISO_INICIAL.get(phone, 0) < 900:
        return  # el aviso LEAD INICIAL de este primer contacto ya lleva la misma propiedad al asesor
    try:
        nombre_c = next((n for n, c in CAMPANAS.items() if c is campana), "")
        clave = next((k.upper() for k in campana.get("claves", []) if k.lower().startswith("eb-")), "")
        m = re.search(r"https://www\.aciertamax\.com/property/\S+", campana.get("cuerpo", ""))
        liga = m.group(0).rstrip(".,)") if m else ""
        cap = campana.get("caption", "")
        operacion = "renta" if "RENTA" in cap and "VENTA" not in cap else "venta"
        titulo = cap.split("\n")[0].strip()
        try:
            nombre = (memoria_leer(phone) or {}).get("NOMBRE") or "Cliente de WhatsApp"
        except Exception:
            nombre = "Cliente de WhatsApp"
        preferido = os.environ.get(f"ASESOR_{nombre_c.upper()}", "").strip() or None
        r = crm_crear_registro(phone, nombre, [{"titulo": titulo, "codigo_eb": clave, "liga": liga}],
                               operacion=operacion, vendedor_preferido=preferido)
        print(f"[MAX-CAMPAÑA] {nombre_c}: asesor avisado → {r}", flush=True)
    except Exception as e:
        print(f"[MAX-CAMPAÑA] No pude avisar al asesor: {e}", flush=True)
        try:
            notificar_interno(JAVIER_PHONE, f"🔔 Cliente {phone} pidió {campana.get('caption','').splitlines()[0]} por WhatsApp. "
                              "No pude crear el expediente automático: atiéndelo por favor.",
                              resumen_para_plantilla=f"Campaña: {phone} | {campana.get('caption','')[:60]}")
        except Exception:
            pass

FICHAS_ENVIADAS = {}  # phone -> set de desarrollos ya enviados

def enviar_ficha_campana(phone, desarrollo):
    """Envía la ficha oficial de una propiedad EN CAMPAÑA (foto + cuerpo)
    en cualquier momento de la conversación."""
    c = CAMPANAS.get(desarrollo)
    if not c:
        return {"error": f"desarrollo desconocido: {desarrollo}"}
    if desarrollo in FICHAS_ENVIADAS.get(phone, set()):
        return {"enviada": False,
                "nota": "esta ficha YA se envió antes en esta conversación; NO la repitas, continúa la conversación respondiendo la duda del cliente"}
    foto = _resolver_foto(c)
    ok_img = wati_send_image(phone, foto, c["caption"]) if foto else False
    ok_caption = ok_img or wati_send_text(phone, c["caption"])
    ok_cuerpo = wati_send_text(phone, c["cuerpo"])
    if not (ok_caption and ok_cuerpo):
        return {"enviada": False,
                "error": "el envío por WhatsApp falló o solo se completó parcialmente",
                "nota": "NO confirmes al cliente que se la mandaste; dile que hubo un problema técnico"}
    FICHAS_ENVIADAS.setdefault(phone, set()).add(desarrollo)
    return {"enviada": True, "desarrollo": desarrollo,
            "nota": "ficha con foto y liga ya enviada al cliente; continúa la conversación sin repetir estos datos"}

# ------------------------------------------------------------------
# INVENTARIO ZMG COMPARTIDO (bolsa completa leída de aciertamax.com)
# Archivo inventario_zmg.csv junto a app.py; se actualiza semanalmente
# corriendo inventario_zmg.py y resubiendo el CSV al repositorio.
# ------------------------------------------------------------------
INVENTARIO_ZMG = []
# Se prefiere el CSV YA PONDERADO (con Score_Comercial, generado por
# ponderar_inventario.py) para que MAX pueda priorizar por susceptibilidad
# de venta, no solo por precio. Si aún no se ha corrido la ponderación en
# esta actualización, cae de vuelta al CSV crudo sin score (compatibilidad).
_ARCHIVO_INVENTARIO = ("inventario_zmg_ponderado.csv"
                       if os.path.exists("inventario_zmg_ponderado.csv")
                       else "inventario_zmg.csv")
try:
    import csv as _csv
    with open(_ARCHIVO_INVENTARIO, encoding="utf-8") as _f:
        for _row in _csv.DictReader(_f):
            try:
                _row["Precio"] = int(float(_row.get("Precio") or 0))
            except ValueError:
                _row["Precio"] = 0
            try:
                _row["Recámaras"] = int(float(_row["Recámaras"])) if _row.get("Recámaras") not in (None, "", "nan") else None
            except ValueError:
                _row["Recámaras"] = None
            try:
                _row["Score_Comercial"] = float(_row["Score_Comercial"]) if _row.get("Score_Comercial") not in (None, "", "nan") else None
            except ValueError:
                _row["Score_Comercial"] = None
            INVENTARIO_ZMG.append(_row)
    print(f"[MAX] Inventario ZMG cargado desde {_ARCHIVO_INVENTARIO}: "
          f"{len(INVENTARIO_ZMG)} propiedades", flush=True)
except FileNotFoundError:
    print("[MAX] Sin inventario_zmg.csv ni inventario_zmg_ponderado.csv: "
          "solo inventario propio disponible", flush=True)

# ------------------------------------------------------------------
# INVENTARIO UNIFICADO CON acierta.pro (oct 2026)
# La fuente única es data.json del sitio (lo genera el sincronizador
# mensual de acierta-pro-web, día 3 de cada mes). MAX arranca con el CSV
# local (respaldo) y en segundo plano lo reemplaza por data.json, ya
# ponderado con la misma metodología de ponderar_inventario.py. Cada 6 h
# revisa inventario-meta.json y, si hubo actualización, recarga solo.
# ------------------------------------------------------------------
_URL_INV_SITIO = "https://raw.githubusercontent.com/javiermendosalinas-afk/acierta-pro-web/main/"
_URL_BOLSA = "https://raw.githubusercontent.com/javiermendosalinas-afk/aciertamax-bolsa/main/"
_INV_SITIO_VERSION = {"actualizado": None}
_DESARROLLOS_PROPIOS = {
    "EB-VI0277": "BellaVittoria", "EB-WG7913": "Villa Dhara / Parque Morelos",
    "EB-WG7125": "The Block / ITESO", "EB-WM2996": "Eleve Valle Real",
}


def _ponderar_inventario_sitio(items):
    """Convierte data.json al formato que MAX ya usa (mismas columnas que
    inventario_zmg_ponderado.csv) y calcula Score_Comercial con los mismos
    pesos: competitividad de precio/m2 45, completitud 25, precio confiable 20,
    bono de desarrollo propio 10. Se omiten las fichas en dólares para que
    MAX no las compare contra presupuestos en pesos."""
    import statistics
    filas = []
    for x in items:
        if (x.get("moneda") or "MXN").upper() != "MXN":
            continue
        tipo = (x.get("tipo") or "").strip()
        precio = float(x.get("precio") or 0)
        m2 = float(x.get("m2") or 0)
        filas.append({
            "Municipio": x.get("municipio") or "", "Colonia": x.get("colonia") or "",
            "Operación": x.get("operacion") or "", "Tipo": tipo[:1].upper() + tipo[1:],
            "Título/Colonia": x.get("titulo") or "", "Precio": int(precio),
            "Recámaras": int(x["recamaras"]) if x.get("recamaras") not in (None, "") else None,
            "Baños": x.get("banos"), "m²": m2 or None, "codigo_eb": x.get("eb") or "",
            "Liga": x.get("liga") or "", "lat": x.get("lat"), "lon": x.get("lon"),
            "Foto": x.get("foto") or "", "Segmento": x.get("segmento") or "",
            "Revisar": bool(x.get("revisar")),
            "precio_m2": (precio / m2) if (precio and m2) else None,
        })
    grupos = {}
    for f in filas:
        if f["precio_m2"]:
            grupos.setdefault((f["Municipio"], f["Tipo"], f["Operación"]), []).append(f["precio_m2"])
    medianas = {k: statistics.median(v) for k, v in grupos.items()}
    for f in filas:
        med = medianas.get((f["Municipio"], f["Tipo"], f["Operación"]))
        pm2 = f["precio_m2"]
        f["precio_m2_vs_mediana"] = ((med - pm2) / med) if (med and pm2) else None
        confiable = bool(pm2 and med and med * 0.2 <= pm2 <= med * 4) and not f["Revisar"]
        f["Precio_Confiable"] = confiable
        f["Completitud"] = sum(1 for c in ("Recámaras", "Baños", "m²", "Tipo")
                               if f.get(c) not in (None, "")) / 4
        comp = min(max(f["precio_m2_vs_mediana"] or 0, 0), 1)
        propio = _DESARROLLOS_PROPIOS.get(f["codigo_eb"])
        f["Es_Desarrollo_Propio"] = propio or ""
        score = comp * 45 + f["Completitud"] * 25 + (20 if confiable else 0) + (10 if propio else 0)
        score = min(score, 100)
        if not confiable:
            score *= 0.3
        f["Score_Comercial"] = round(score, 1)
    filas.sort(key=lambda f: f["Score_Comercial"], reverse=True)
    return filas


def _actualizar_inventario_desde_sitio(forzar=False):
    """Descarga data.json del sitio si cambió. Reemplaza INVENTARIO_ZMG en su
    lugar (misma lista, para que todo el código que ya la usa vea el nuevo
    contenido). Si algo falla, se queda el inventario vigente."""
    try:
        meta = requests.get(_URL_INV_SITIO + "inventario-meta.json", timeout=20).json()
        version = str(meta.get("actualizado"))
        # Bolsa NeoJaus (sitio aparte inmobiliaria.pro): MAX también la conoce
        bolsa_items, bolsa_ver = [], ""
        try:
            mb = requests.get(_URL_BOLSA + "inventario-meta.json", timeout=20).json()
            bolsa_ver = str(mb.get("actualizado") or "")
            if mb.get("total"):
                rb = requests.get(_URL_BOLSA + "data.json", timeout=60)
                rb.raise_for_status()
                # las que también están en EasyBroker ya vienen en acierta.pro: no se repiten
                bolsa_items = [x for x in rb.json()
                               if not any(str(g.get("clave", "")).startswith("EB-") for g in (x.get("tambien_en") or []))]
        except Exception as e:
            print(f"[MAX-INV] Bolsa NeoJaus no disponible ({e}); se usa solo acierta.pro", flush=True)
        version = version + "|" + bolsa_ver
        if not forzar and version and version == _INV_SITIO_VERSION["actualizado"]:
            return False
        r = requests.get(_URL_INV_SITIO + "data.json", timeout=60)
        r.raise_for_status()
        items = r.json()
        nuevas = _ponderar_inventario_sitio(items)
        # Freno de seguridad: si viene muy incompleto, no se toca lo vigente
        if len(nuevas) < 3000:
            print(f"[MAX-INV] data.json trae solo {len(nuevas)} fichas: se conserva el inventario vigente", flush=True)
            return False
        de_bolsa = _ponderar_inventario_sitio(bolsa_items) if bolsa_items else []
        try:
            _nd = _no_disponibles()
        except Exception:
            _nd = set()
        INVENTARIO_ZMG[:] = [p for p in nuevas + de_bolsa if (p.get("codigo_eb") or "").upper() not in _nd
                             and not (str(p.get("Operación", "")).upper().startswith("RENTA") and 0 < (p.get("Precio") or 0) < 11000)]
        try:
            import gc; gc.collect()
        except Exception:
            pass
        if _nd:
            print(f"[MAX-INV] Se excluyen {len(nuevas) + len(de_bolsa) - len(INVENTARIO_ZMG)} propiedades reportadas como no disponibles", flush=True)
        _INV_SITIO_VERSION["actualizado"] = version
        print(f"[MAX-INV] Inventario unificado con acierta.pro: {len(nuevas)} propiedades "
              f"+ bolsa NeoJaus: {len(de_bolsa)} (versión {version})", flush=True)
        return True
    except Exception as e:
        print(f"[MAX-INV] No se pudo actualizar desde acierta.pro ({e}); se conserva el vigente "
              f"({len(INVENTARIO_ZMG)} propiedades)", flush=True)
        return False


def _loop_inventario_sitio():
    _actualizar_inventario_desde_sitio(forzar=True)
    while True:
        time.sleep(6 * 3600)
        _actualizar_inventario_desde_sitio()


if os.environ.get("MAX_INVENTARIO_SITIO", "1") != "0":
    threading.Thread(target=_loop_inventario_sitio, daemon=True).start()

ULTIMA_BUSQUEDA = {}  # phone -> lista de propiedades mostradas en el último resultado
                      # (permite resolver "la 3", "esa" sin adivinar ni inventar)

_STOPWORDS_BUSQUEDA = {"el","la","los","las","de","del","en","y","a","con","por","para","un","una"}

def _colonia_coincide(colonia_frase, campos_busqueda):
    """Coincidencia por PALABRAS clave, no por frase exacta.
    'el palomar bosques' SI debe encontrar 'EL PALOMAR, SECCIÓN BOSQUES'
    aunque el orden, la puntuacion o palabras de enlace ('sección') sean
    distintas. Se ignoran palabras de relleno (stopwords); todas las
    palabras significativas restantes deben aparecer en el texto buscado.
    Si la frase es muy corta o son puros codigos (ej. 'EB-VW0579'), se
    revisa tambien como substring completo por si acaso."""
    frase = (colonia_frase or "").strip()
    if not frase:
        return False
    if frase in campos_busqueda:
        return True  # coincidencia exacta directa (ej. codigos EB, ligas)
    palabras = [w for w in frase.split() if w not in _STOPWORDS_BUSQUEDA and len(w) > 1]
    if not palabras:
        return False
    return all(w in campos_busqueda for w in palabras)

def _calcular_estrellas(p, precio_max=None, precio_min=None, recamaras_min=None,
                        banos_min=None, m2_min=None):
    """Estrellas (2.5-5, en medias estrellas) de qué tan bien esta propiedad
    cumple lo que el cliente pidió -- NO qué tan buena es en general (eso es
    Score_Comercial). Solo pondera sobre datos que SÍ tenemos confirmados
    (precio, recámaras, baños, m²). Ubicación y tipo (casa/depto/terreno)
    NUNCA entran aquí -- esos siguen siendo filtro duro más arriba en
    buscar_inventario_zmg, porque son el factor crítico que define si la
    propiedad es siquiera relevante. Nunca baja de 2.5: si se está
    mostrando como opción, ya pasó ese filtro duro de ubicación/tipo."""
    estrellas = 5.0
    precio = p.get("Precio") or 0

    if precio_max and precio > float(precio_max):
        exceso = (precio - float(precio_max)) / float(precio_max)
        if exceso > 0.25:
            estrellas -= 3
        elif exceso > 0.10:
            estrellas -= 2
        else:
            estrellas -= 1
    if precio_min and precio < float(precio_min):
        estrellas -= 0.5  # más barato de lo pedido rara vez es un problema real

    recamaras = p.get("Recámaras")
    if recamaras_min and recamaras is not None:
        faltan = int(recamaras_min) - int(recamaras)
        if faltan > 0:
            estrellas -= min(faltan, 2)

    banos = p.get("Baños")
    if banos_min and banos is not None:
        faltan = float(banos_min) - float(banos)
        if faltan > 0:
            estrellas -= min(faltan, 2)

    if m2_min:
        try:
            m2_val = float(str(p.get("m²") or "").replace(",", ""))
            if m2_val < float(m2_min):
                estrellas -= 1
        except ValueError:
            pass  # sin dato de m2: no se penaliza por falta de información

    return max(2.5, round(estrellas * 2) / 2)


def _geocodificar_lugar(nombre_lugar):
    """Geocodifica un punto de referencia (landmark) usando Nominatim/
    OpenStreetMap, gratuito. Solo se usa para el PUNTO DE REFERENCIA
    (ej. 'Andares') -- las propiedades ya traen su propia lat/lon reales
    desde el scraper, no se geocodifican."""
    try:
        r = requests.get("https://nominatim.openstreetmap.org/search", params={
            "q": f"{nombre_lugar}, Jalisco, México", "format": "json", "limit": 1,
            "countrycodes": "mx",
        }, headers={"User-Agent": "AciertaMaxBot/1.0 (javier.mendoza@acierta.com.mx)"}, timeout=10)
        datos = r.json()
        if datos:
            return float(datos[0]["lat"]), float(datos[0]["lon"])
    except Exception as e:
        print(f"[MAX-GEO] Error geocodificando '{nombre_lugar}': {e}", flush=True)
    return None, None


def _distancia_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R * 2 * math.asin(math.sqrt(a))


def buscar_cerca_de_lugar(phone, nombre_lugar, radio_km=1.5, operacion=None,
                          tipo=None, precio_max=None, recamaras_min=None,
                          banos_min=None, limite=8):
    """Busca propiedades cerca de un punto de referencia (landmark), ej.
    'Andares', 'Centro Magno', usando la lat/lon REAL de cada propiedad
    (viene directo del scraper desde 2026-09, no es una estimación por
    colonia). Solo funciona bien para propiedades scrapeadas después de
    esa fecha -- las más viejas en el CSV pueden no traer coordenadas."""
    lat_centro, lon_centro = _geocodificar_lugar(nombre_lugar)
    if lat_centro is None:
        return {"error": f"No pude ubicar '{nombre_lugar}'. Pide al cliente ser más "
                         f"específico (ej. agregar el municipio) o usa buscar_inventario_zmg "
                         f"por zona en su lugar."}

    candidatas = []
    for p in INVENTARIO_ZMG:
        lat_p, lon_p = p.get("lat"), p.get("lon")
        if not lat_p or not lon_p:
            continue
        try:
            lat_p, lon_p = float(lat_p), float(lon_p)
        except (TypeError, ValueError):
            continue
        dist = _distancia_km(lat_centro, lon_centro, lat_p, lon_p)
        if dist <= float(radio_km):
            if operacion and p.get("Operación", "").upper() != operacion.upper():
                continue
            if tipo and tipo.lower() not in (p.get("Tipo") or "").lower():
                continue
            # Igual que buscar_inventario_zmg: precio ya no excluye de tajo
            # salvo lo absurdamente fuera de rango -- se refleja en estrellas.
            if precio_max and (p.get("Precio") or 0) > float(precio_max) * 3:
                continue
            p2 = dict(p)
            p2["_distancia_km"] = round(dist, 2)
            p2["_estrellas"] = _calcular_estrellas(p, precio_max=precio_max,
                                                   recamaras_min=recamaras_min,
                                                   banos_min=banos_min)
            candidatas.append(p2)

    if not candidatas:
        con_coords = sum(1 for p in INVENTARIO_ZMG if p.get("lat") and p.get("lon"))
        return {"total_coincidencias": 0, "propiedades": [],
                "nota": (f"No se encontró nada a {radio_km}km de {nombre_lugar}. "
                        f"Solo {con_coords} de {len(INVENTARIO_ZMG)} propiedades del "
                        f"inventario actual tienen coordenadas -- si el inventario no se "
                        f"ha refrescado recientemente, puede que la zona buscada simplemente "
                        f"no tenga cobertura de coordenadas todavía. Ofrece buscar_inventario_zmg "
                        f"por municipio/colonia como alternativa.")}

    # Prioridad: estrellas de match primero (igual que buscar_inventario_zmg),
    # distancia como desempate -- así lo más cercano Y mejor calzado gana,
    # no solo lo más cercano sin importar si cumple lo pedido.
    candidatas.sort(key=lambda x: (-x["_estrellas"], x["_distancia_km"]))
    mostradas = candidatas[:int(limite or 8)]
    ULTIMA_BUSQUEDA[phone] = mostradas
    out = [{
        "numero": i + 1, "titulo": p.get("Título/Colonia"), "municipio": p.get("Municipio"),
        "tipo": p.get("Tipo"), "precio": p.get("Precio"), "recamaras": p.get("Recámaras"),
        "banos": p.get("Baños"), "m2": p.get("m²"), "liga": p.get("Liga"),
        "distancia_km": p["_distancia_km"], "estrellas_match": p["_estrellas"],
    } for i, p in enumerate(mostradas)]
    return {"total_coincidencias": len(candidatas), "propiedades": out,
            "nota": (f"'{nombre_lugar}' ubicado en ({lat_centro:.4f}, {lon_centro:.4f}). "
                    f"'estrellas_match' funciona igual que en buscar_inventario_zmg (2.5-5, "
                    f"explícaselo al cliente si es la primera vez que se lo muestras en esta "
                    f"conversación). "
                    f"Guardado como lista activa -- usa seleccionar_de_lista con el número "
                    f"si el cliente elige una.")}


def buscar_inventario_zmg(phone, municipio=None, precio_min=None, precio_max=None,
                          recamaras_min=None, tipo=None, texto=None, operacion=None,
                          amueblado=None, limite=5, m2_min=None, m2_max=None, niveles=None,
                          banos_min=None):
    """Busca en la bolsa compartida ZMG (venta y renta de cualquier precio, inventario de acierta.pro).
    Guarda el resultado exacto mostrado a ESTE cliente para poder resolver
    referencias como "la 3" con seleccionar_de_lista, sin inventar nada."""
    if not INVENTARIO_ZMG:
        return {"aviso": "inventario compartido no disponible; usa buscar_propiedades"}
    res = []
    muni_l = (municipio or "").lower()
    tipo_l = (tipo or "").lower()
    texto_l = (texto or "").lower().strip()
    colonias = [c.strip() for c in texto_l.split(",") if c.strip()] if texto_l else []
    op_l = (operacion or "").upper().strip()
    for p in INVENTARIO_ZMG:
        if op_l and p.get("Operación", "").upper() != op_l:
            continue
        # El municipio SOLO filtra si NO se dio un nombre de colonia/desarrollo
        # específico. Si el cliente nombró un desarrollo puntual (ej. "El Palomar",
        # un código EB), ese nombre YA identifica la propiedad sin ambigüedad —
        # aplicar también el municipio puede excluirla por error (fraccionamientos
        # en la frontera entre municipios, o el municipio arrastrado de un mensaje
        # anterior de la conversación que ya no aplica a esta búsqueda nueva).
        if muni_l and not colonias and muni_l not in p.get("Municipio", "").lower():
            continue
        if tipo_l:
            pt = p.get("Tipo", "").lower()
            if "depa" in tipo_l or "depart" in tipo_l:
                if "departamento" not in pt:
                    continue
            elif "terreno" in tipo_l or "lote" in tipo_l:
                if "terreno" not in pt:
                    continue
            elif "casa" in tipo_l:
                if "casa" not in pt:
                    continue
            else:
                # Local, oficina, bodega, nave, edificio, quinta, rancho...: antes
                # cualquier otro tipo no filtraba nada y "local en renta" devolvía
                # departamentos. Ahora se exige la palabra clave en el tipo.
                for _clave in ("local", "oficina", "bodega", "nave", "edificio", "quinta", "rancho"):
                    if _clave in tipo_l:
                        if _clave not in pt:
                            break
                        _clave = None
                        break
                else:
                    _clave = None
                if _clave:
                    continue
        if colonias:
            # Buscar el término no solo en el título/colonia, sino también en el
            # código EB y en la liga — así "EB-VW0579" o parte de la URL también
            # encuentran la propiedad. Antes solo miraba Título/Colonia, por eso
            # una búsqueda por código EB no hallaba nada aunque la propiedad existiera.
            campos_busqueda = (
                p.get("Título/Colonia", "").lower() + " " +
                (p.get("codigo_eb") or "").lower() + " " +
                (p.get("Liga") or "").lower()
            )
            if not any(_colonia_coincide(c, campos_busqueda) for c in colonias):
                continue
        if amueblado is not None:
            am = (p.get("Amueblado") or "").strip()
            quiere_amueblado = str(amueblado).lower() in ("sí", "si", "true", "1", "yes")
            if am and ((quiere_amueblado and am != "Sí") or (not quiere_amueblado and am != "No")):
                continue  # el dato SÍ existe y contradice
            # 28-nov-2026: a un cliente que pide AMUEBLADO solo se le ofrece lo que está confirmado
            # (dato "Sí" o el anuncio lo dice). Antes se incluían las que no traían el dato y al
            # cliente le llegaban departamentos vacíos como si fueran amueblados.
            if quiere_amueblado and am != "Sí":
                _txt_am = " ".join(str(p.get(k) or "") for k in ("Título/Colonia", "Liga", "Descripción", "Notas")).lower().replace("-", " ")
                if (not re.search(r"amueblad|amoblad|furnished", _txt_am)
                        or re.search(r"sin\s+amuebl|sin\s+mueble|no\s+amueblad|semi\s*-?\s*amueblad", _txt_am)):
                    continue
        precio = p.get("Precio") or 0
        # Precio y recámaras YA NO excluyen de tajo por debajo del techo de
        # sensatez -- se convierten en factores del match por estrellas
        # (_calcular_estrellas), para poder mostrarle al cliente TODAS las
        # opciones relevantes ordenadas por qué tan bien cumplen, en vez de
        # dejarlo con "0 resultados" cuando nada calza exacto pero sí hay
        # algo cercano. Sí se excluye lo absurdamente fuera de rango (más
        # del triple del presupuesto) -- eso ya no es "una opción cercana",
        # es ruido que no ayuda a nadie.
        if precio_max and precio > float(precio_max) * 3:
            continue
        if m2_min or m2_max:
            try:
                m2_val = float(str(p.get("m²") or "").replace(",", ""))
            except ValueError:
                m2_val = None
            if m2_val is None:
                continue  # sin dato de m2: no se puede confirmar que cumpla, se excluye
            if m2_min and m2_val < float(m2_min):
                continue
            if m2_max and m2_val > float(m2_max):
                continue
        if niveles:
            try:
                niveles_val = int(float(str(p.get("Niveles") or "")))
            except (ValueError, TypeError):
                niveles_val = None
            if niveles_val is None or niveles_val != int(niveles):
                continue  # sin dato o no coincide: se excluye para no arriesgar
        res.append(p)
    for p in res:
        p["_estrellas"] = _calcular_estrellas(p, precio_max=precio_max, precio_min=precio_min,
                                               recamaras_min=recamaras_min, banos_min=banos_min,
                                               m2_min=m2_min)
    # Prioridad: primero las estrellas de match con el cliente (lo que pidió
    # de presupuesto/recámaras/baños), y dentro de un mismo número de
    # estrellas, Score_Comercial descendente (más "vendible") como
    # desempate. Así el cliente ve primero lo que MEJOR le queda a él, no
    # solo lo más barato o lo más fácil de vender para nosotros.
    res.sort(key=lambda x: (-x["_estrellas"], -(x.get("Score_Comercial") or -1), x.get("Precio") or 0))
    mostradas = res[: min(int(limite or 5), 8)]
    # Se guarda la lista EXACTA mostrada, en el mismo orden, indexada 1..N
    ULTIMA_BUSQUEDA[phone] = mostradas
    out = [{
        "numero": i + 1,
        "titulo": p.get("Título/Colonia") or f"{p.get('Tipo','Propiedad')} en {p.get('Municipio','ZMG')}", "municipio": p.get("Municipio"),
        "tipo": p.get("Tipo"), "precio": p.get("Precio"),
        "recamaras": p.get("Recámaras"), "banos": p.get("Baños"),
        "m2": p.get("m²"), "liga": p.get("Liga"),
        "estrellas_match": p.get("_estrellas"),
        "score_comercial": p.get("Score_Comercial"),
    } for i, p in enumerate(mostradas)]
    resultado = {"total_coincidencias": len(res), "propiedades": out,
            "nota": "Guardado como la lista activa de este cliente. Si el cliente responde "
                    "'la 1/2/3...' usa seleccionar_de_lista con ese número — NUNCA inventes "
                    "un nombre de propiedad que no esté en esta lista. 'estrellas_match' (2.5-5, en medias estrellas) SÍ "
                    "se le puede decir al cliente -- de hecho DEBES explicárselo la primera vez que "
                    "muestres varias opciones: 'aquí tienes varias opciones, calificadas de 2.5 a 5 "
                    "estrellas según qué tan bien cumplen lo que buscas'. Las estrellas solo pesan "
                    "presupuesto/recámaras/baños/m² porque son los únicos datos confirmados -- si el "
                    "cliente pidió casa club, alberca, gimnasio u otra amenidad, esas NO están en las "
                    "estrellas (no las tenemos confirmadas) y debes decírselo aparte: 'eso no lo tengo "
                    "confirmado en el sistema, checa la ficha o pregúntale al asesor'. "
                    "'score_comercial' es un dato INTERNO tuyo (qué tan bien está de precio esa "
                    "propiedad vs. su zona) — NUNCA lo menciones al cliente ni lo uses como argumento "
                    "de venta explícito, solo úsalo para desempatar cuando varias tengan las mismas "
                    "estrellas."
    }
    # HONESTIDAD DE MUNICIPIO: si el cliente dio un municipio + nombre de colonia/
    # desarrollo y no hubo NADA, puede ser que el cliente (o el propio MAX) haya
    # asumido mal el municipio -- fraccionamientos como "El Palomar" quedan en la
    # frontera Zapopan/Tlajomulco y la gente los ubica mal. Reintentar SOLO por
    # texto, sin filtro de municipio, y avisar en cuál municipio sí está.
    if not res and colonias and muni_l:
        sin_municipio = []
        for p in INVENTARIO_ZMG:
            if op_l and p.get("Operación", "").upper() != op_l:
                continue
            campos_busqueda = (
                p.get("Título/Colonia", "").lower() + " " +
                (p.get("codigo_eb") or "").lower() + " " +
                (p.get("Liga") or "").lower()
            )
            if not any(_colonia_coincide(c, campos_busqueda) for c in colonias):
                continue
            sin_municipio.append(p)
        if sin_municipio:
            municipios_reales = sorted(set(p.get("Municipio","") for p in sin_municipio if p.get("Municipio")))
            # Solo es un problema de MUNICIPIO si el que dio el cliente NO aparece
            # en absoluto entre los municipios reales. Si SÍ aparece (ej. Tlajomulco
            # pedido y Tlajomulco es donde de verdad está el desarrollo), el motivo
            # de "0 resultados" es otra cosa (precio, tipo) y este aviso NO aplica —
            # decir "ninguna en Tlajomulco" cuando Tlajomulco SÍ está en la lista es
            # una contradicción que confunde más de lo que ayuda.
            muni_dado_l = (municipio or "").strip().lower()
            municipio_ya_correcto = any(muni_dado_l in m.lower() for m in municipios_reales if muni_dado_l)
            if not municipio_ya_correcto:
                resultado["aviso_municipio_no_coincide"] = (
                    f"Hay {len(sin_municipio)} propiedad(es) con ese nombre de colonia/desarrollo, "
                    f"pero NINGUNA en el municipio '{municipio}' que se filtró. En realidad están en: "
                    f"{', '.join(municipios_reales)}. Es probable que el cliente (o tú) haya asumido mal "
                    f"el municipio de ese fraccionamiento — algunos quedan en la frontera entre municipios. "
                    f"NUNCA digas 'no tengo nada ahí' en este caso — dile al cliente con calidez que ese "
                    f"desarrollo en realidad está en {municipios_reales[0]}, no en {municipio}, y vuelve a "
                    f"buscar con buscar_inventario_zmg usando el municipio correcto."
                )
    # HONESTIDAD DE RANGO: si con el precio no hubo NADA pero la colonia/zona
    # sí tiene inventario fuera de ese rango, decirlo — nunca "no hay nada"
    # cuando en realidad "hay, pero más caro/barato de lo pedido".
    if not res and (precio_min or precio_max) and (colonias or muni_l):
        sin_precio = []
        for p in INVENTARIO_ZMG:
            if op_l and p.get("Operación", "").upper() != op_l:
                continue
            if muni_l and muni_l not in p.get("Municipio", "").lower():
                continue
            if colonias:
                campos_busqueda = (
                    p.get("Título/Colonia", "").lower() + " " +
                    (p.get("codigo_eb") or "").lower() + " " +
                    (p.get("Liga") or "").lower()
                )
                if not any(_colonia_coincide(c, campos_busqueda) for c in colonias):
                    continue
            sin_precio.append(p)
        if sin_precio:
            sin_precio.sort(key=lambda x: x.get("Precio") or 0)
            resultado["aviso_fuera_de_rango"] = (
                f"Hay {len(sin_precio)} propiedad(es) que coinciden en zona/colonia, pero "
                f"NINGUNA en el rango de precio pedido. La más cercana: "
                f"{sin_precio[0].get('Título/Colonia')} a ${sin_precio[0].get('Precio'):,.0f}. "
                f"NUNCA digas 'no hay nada' en este caso — dile al cliente que sí hay pero "
                f"fuera de su presupuesto, y pregúntale si quiere verlas o ajustar el rango."
            )
    return resultado

def seleccionar_de_lista(phone, numero):
    """Resuelve 'la 3', 'esa', etc. contra la ÚLTIMA lista real mostrada
    a este cliente. Si no hay coincidencia, dice la verdad: no inventa."""
    lista = ULTIMA_BUSQUEDA.get(phone) or []
    try:
        idx = int(numero) - 1
    except (TypeError, ValueError):
        return {"error": "número inválido"}
    if not lista or idx < 0 or idx >= len(lista):
        return {"error": "no tengo esa propiedad en la última lista que te mostré; "
                          "pide de nuevo la lista con buscar_inventario_zmg o pregunta "
                          "al cliente a cuál de las mostradas se refiere"}
    p = lista[idx]
    return {"titulo": p.get("Título/Colonia") or f"{p.get('Tipo','Propiedad')} en {p.get('Municipio','ZMG')}", "municipio": p.get("Municipio"),
            "precio": p.get("Precio"), "recamaras": p.get("Recámaras"),
            "banos": p.get("Baños"), "m2": p.get("m²"), "liga": p.get("Liga")}

def enviar_ficha_liga(phone, liga):
    """Ficha de una propiedad de la bolsa: foto (og:image de la página)
    + datos del registro + liga oficial con código de agente."""
    p = next((x for x in INVENTARIO_ZMG if x.get("Liga") == liga), None)
    if not p:
        return {"error": "liga no encontrada en el inventario"}
    foto = None
    try:
        r = requests.get(liga, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        m = None
        if r.status_code == 200:
            import re as _re
            m = _re.search(r'property="og:image"\s+content="([^"]+)"', r.text) or \
                _re.search(r'content="([^"]+)"\s+property="og:image"', r.text)
        if m:
            foto = m.group(1).replace("&amp;", "&")
    except Exception:
        pass
    precio = p.get("Precio") or 0
    op_real = p.get("Operación", "VENTA")
    unidad = "/mes" if op_real == "RENTA" else ""
    titulo_prop = (p.get("Título/Colonia") or "").strip() or f"{p.get('Tipo', 'Propiedad')} en {p.get('Municipio', 'ZMG')}"
    caption = (f"🏡 {titulo_prop}\n"
               f"📍 {p.get('Municipio', 'ZMG')}\n"
               f"💰 ${precio:,.0f} MXN{unidad} en {op_real}")
    partes = []
    if p.get("Recámaras"): partes.append(f"🛏 {p['Recámaras']} rec")
    if p.get("Baños") not in (None, "", "nan"): partes.append(f"🛁 {p['Baños']} baños")
    if p.get("m²") not in (None, "", "nan"): partes.append(f"📐 {p['m²']} m²")
    cuerpo = (" · ".join(partes) +
              f"\n\n🔗 Ficha completa con fotos y detalles:\n{liga}"
              f"\n\nAcierta Max — Socio AMPI, certificado ✅"
              f"\n\n🔵 _Propiedad compartida mediante colaboración inmobiliaria profesional. "
              f"Precio y disponibilidad sujetos a confirmación._"
              + linea_enganche(precio, op_real))
    ok_img = wati_send_image(phone, foto, caption) if foto else False
    time.sleep(0.4)
    ok_caption = ok_img or wati_send_text(phone, caption)
    time.sleep(0.4)
    ok_cuerpo = wati_send_text(phone, cuerpo)
    if not (ok_caption and ok_cuerpo):
        return {"enviada": False,
                "error": "el envío por WhatsApp falló o solo se completó parcialmente",
                "nota": "NO confirmes al cliente que se la mandaste; dile que hubo un problema técnico y vuelve a intentar o pide un momento"}
    try:
        if not _es_numero_interno(phone):
            if not memoria_leer(phone).get("PRIMERA_FICHA_LIGA"):
                memoria_guardar(phone, PRIMERA_FICHA_CODIGO=p.get("codigo_eb", ""),
                                PRIMERA_FICHA_TITULO=titulo_prop, PRIMERA_FICHA_LIGA=liga)
            _intentar_asignar_vendedor_automatico(phone)
    except Exception as e:
        print(f"[MAX-CRM] Error en asignación automática tras ficha de bolsa ({phone}): {e}", flush=True)
    return {"enviada": True, "titulo": p.get("Título/Colonia"),
            "nota": "ficha enviada; continúa la conversación"}


# ------------------------------------------------------------------
# MAX PROACTIVO — 3 momentos de seguimiento automatico
# Corre en thread separado, revisa cada hora
# ------------------------------------------------------------------
SEGUIMIENTO_ENVIADO = {}  # phone -> set de tipos ya enviados (evita spam)

def _max_enviar_seguimiento(phone, tipo, mensaje):
    """Envia mensaje proactivo y lo registra para no repetir.
    IMPORTANTE: este seguimiento se dispara, por diseño, a las 24h/48h/72h
    de silencio del cliente -- exactamente cuando la ventana de sesion de
    WhatsApp (24h) ya se cerro. Un mensaje de texto libre (wati_send_text)
    SIEMPRE va a fallar en ese momento, por politica de WhatsApp, no por un
    error de Wati. Por eso cae de respaldo a una plantilla aprobada por
    Meta, igual que ya hace notificar_interno() para avisos a vendedores."""
    enviados = SEGUIMIENTO_ENVIADO.get(phone, set())
    if tipo in enviados:
        return  # ya se envio este tipo de seguimiento
    try:
        ok = wati_send_text(phone, mensaje)  # casi siempre falla aqui (sesion ya cerrada) -- es normal
        if not ok:
            ok = wati_send_template_message(phone, "seguimiento_cliente", [mensaje[:600]])
        if ok:
            enviados.add(tipo)
            SEGUIMIENTO_ENVIADO[phone] = enviados
            # Actualizar estado en memoria
            memoria_guardar(phone, ESTADO=f"Seguimiento-{tipo}")
            print(f"[MAX-PRO] Seguimiento '{tipo}' enviado a {phone}", flush=True)
        else:
            print(f"[MAX-PRO] Seguimiento '{tipo}' a {phone} fallo tambien por plantilla "
                  f"-- revisar que la plantilla 'seguimiento_cliente' exista y este aprobada en Wati", flush=True)
    except Exception as e:
        print(f"[MAX-PRO] Error enviando seguimiento a {phone}: {e}", flush=True)

def _revisar_seguimientos():
    """Revisa todos los prospectos en memoria y dispara seguimientos."""
    if not (GOOGLE_CREDS_JSON and SHEET_ID):
        return
    try:
        libro, _ = _sheets_client()
        if not libro:
            return
        sh = _get_o_crear_hoja(libro, HOJA_MEMORIA, COLS_MEMORIA)
        # NO se usa get_all_records(): revienta si el encabezado real del
        # Sheet tiene columnas duplicadas o vacías (pasa fácil según se van
        # agregando columnas nuevas con el tiempo). En vez de eso, se arma
        # cada fila a mano con COLS_MEMORIA -- mismo patrón que _crm_fila_a_dict.
        valores = sh.get_all_values()
        filas = []
        if len(valores) > 1:
            for fila_valores in valores[1:]:
                filas.append({COLS_MEMORIA[i]: (fila_valores[i] if i < len(fila_valores) else "")
                             for i in range(len(COLS_MEMORIA))})
        ahora = time.time()

        for fila in filas:
            # Normalizar a string — Sheets puede devolver int/float en cualquier celda
            phone   = str(fila.get("WHATSAPP","") or "").strip()
            if not phone:
                continue
            estado  = str(fila.get("ESTADO","") or "").strip()
            if estado in ("Cerrado","No-contactar","Compro","Rento"):
                continue
            nombre   = str(fila.get("NOMBRE","") or "").strip()
            busqueda = str(fila.get("ULTIMA_BUSQUEDA","") or "").strip()
            zona     = str(fila.get("ZONA","") or "").strip()
            props    = str(fila.get("PROPIEDADES_VISTAS","") or "").strip()
            operacion = str(fila.get("OPERACION","") or "").strip()
            ultima   = fila.get("ULTIMA_INTERACCION","")
            if not ultima:
                continue

            # Convertir ultima interaccion a timestamp
            # Sheets puede devolver int, float o string — normalizar primero
            try:
                import datetime
                ultima_str = str(ultima).strip() if ultima else ""
                if not ultima_str:
                    continue
                # Intentar formato "YYYY-MM-DD HH:MM"
                try:
                    dt = datetime.datetime.strptime(ultima_str, "%Y-%m-%d %H:%M")
                except ValueError:
                    try:
                        dt = datetime.datetime.strptime(ultima_str[:16], "%Y-%m-%d %H:%M")
                    except ValueError:
                        continue
                ts_ultima = dt.timestamp()
            except Exception:
                continue

            horas_sin_contacto = (ahora - ts_ultima) / 3600
            # Ya normalizados arriba como str — usar directamente
            nombre      = nombre or "amigo"
            props_vistas = props

            # NUNCA reactivar como "lead buscando propiedad" a alguien que
            # ya fue marcado como caso especial (agente/broker de otra
            # inmobiliaria, reclamo de propietario, bolsa de trabajo). Un
            # "¿quieres ver opciones frescas?" suena fuera de lugar y poco
            # profesional para un colega broker o un reclamo en curso.
            if estado.startswith("No-Molestar"):
                continue

            # MOMENTO 1: 24h sin respuesta tras una busqueda activa
            if (24 <= horas_sin_contacto < 48
                    and busqueda
                    and estado not in ("Seguimiento-24h",)):
                # Evita duplicar la zona si ya viene mencionada dentro del
                # texto de búsqueda guardado (p.ej. "Casa en Coto Encino,
                # Valle Imperial, Zapopan — $18,000/mes" ya incluye la zona).
                zona_ya_incluida = bool(zona) and zona.lower() in busqueda.lower()
                sufijo_zona = f" en {zona}" if (zona and not zona_ya_incluida) else ""
                msg = (
                    f"Hola {nombre}! Soy MAX de Acierta Max. "
                    f"Quedé pensando en tu busqueda de {busqueda or 'propiedad'}"
                    f"{sufijo_zona}. "
                    f"Han entrado propiedades nuevas al inventario — "
                    f"quieres que te muestre opciones frescas? "
                    f"O si prefieres hablar con un asesor, solo escribe *"
                )
                _max_enviar_seguimiento(phone, "24h", msg)

            # MOMENTO 2: vio propiedades pero no pidio ficha (48h)
            elif (48 <= horas_sin_contacto < 96
                    and props_vistas
                    and "ficha" not in estado.lower()
                    and estado not in ("Seguimiento-48h",)):
                prop_preview = props_vistas.split("|")[0].strip()[:60] if props_vistas else ""
                msg = (
                    f"Hola {nombre}! Te escribo de Acierta Max. "
                    f"Vi que estuviste viendo opciones"
                    f"{' como ' + prop_preview if prop_preview else ''}. "
                    f"Quieres que te mande la ficha completa con fotos y detalles? "
                    f"Solo dime cual te llamo la atencion. "
                    f"Tenemos miles de propiedades — seguro encontramos la ideal!"
                )
                _max_enviar_seguimiento(phone, "48h", msg)

            # MOMENTO 3: pidio visita pero no confirmo (72h)
            elif (horas_sin_contacto >= 72
                    and "visita" in estado.lower()
                    and estado not in ("Seguimiento-visita",)):
                msg = (
                    f"Hola {nombre}! MAX de Acierta Max. "
                    f"Quedamos en organizar una visita — "
                    f"como te va con los tiempos? "
                    f"Podemos agendar cuando te acomode: "
                    f"escribe * y te conecto con un asesor "
                    f"o usa este link para apartar fecha: "
                    f"{CALENDLY_URL if CALENDLY_URL else 'aciertamax.com'}"
                )
                _max_enviar_seguimiento(phone, "visita", msg)

    except Exception as e:
        print(f"[MAX-PRO] Error en revision de seguimientos: {e}", flush=True)

def _loop_proactivo():
    """Thread que revisa seguimientos cada hora."""
    while True:
        time.sleep(3600)  # esperar 1 hora
        print("[MAX-PRO] Revisando seguimientos proactivos...", flush=True)
        _revisar_seguimientos()
        try:
            _crm_revisar_seguimientos()
        except Exception as e:
            # Aislado a propósito: un error en el CRM de vendedores nunca
            # debe tumbar el seguimiento a clientes, y viceversa.
            print(f"[MAX-CRM] Error en revision de seguimientos CRM: {e}", flush=True)
        try:
            # Reporte de los lunes: se manda una sola vez por semana, en la
            # primera revisión de la hora 8-9am hora GDL de cada lunes.
            # El marcador vive en memoria bajo una clave fija (no es un
            # teléfono real) para que sobreviva un redeploy del servidor.
            _fecha_hoy, _hora_hoy = hora_gdl().split(" ")
            _dia_semana = datetime.date.fromisoformat(_fecha_hoy).weekday()  # 0 = lunes
            if _dia_semana == 0 and 8 <= int(_hora_hoy.split(":")[0]) < 9:
                _ultimo = memoria_leer("SISTEMA_REPORTES").get("ULTIMO_LUNES_ENVIADO", "")
                if _ultimo != _fecha_hoy:
                    _enviar_reportes_lunes()
                    memoria_guardar("SISTEMA_REPORTES", ULTIMO_LUNES_ENVIADO=_fecha_hoy)
        except Exception as e:
            print(f"[MAX-LUNES] Error en reporte de los lunes: {e}", flush=True)
        try:
            _betty_revisar_seguimientos()
        except Exception as e:
            print(f"[MAX-CRM] Error en revision de seguimientos de Betty: {e}", flush=True)

def _loop_seguridad_visitas():
    """Thread aparte, cada 15 min -- la seguridad personal de un vendedor
    en campo no puede esperar el ciclo de 1 hora del resto del CRM."""
    while True:
        time.sleep(15 * 60)
        try:
            _crm_revisar_seguridad_visitas()
        except Exception as e:
            print(f"[MAX-SEGURIDAD] Error en revision de seguridad: {e}", flush=True)

# Arrancar el thread proactivo al iniciar
_thread_proactivo = threading.Thread(target=_loop_proactivo, daemon=True)
_thread_proactivo.start()
_thread_seguridad = threading.Thread(target=_loop_seguridad_visitas, daemon=True)
_thread_seguridad.start()
print("[MAX-PRO] Thread proactivo iniciado (revisa cada hora) + thread de seguridad (cada 15 min)", flush=True)

# ------------------------------------------------------------------
# LINEA DE ENGANCHE PROACTIVA (se agrega automaticamente a fichas de VENTA)
# ------------------------------------------------------------------
def linea_enganche(precio, operacion):
    """Genera una linea breve de enganche estimado (10%) para propiedades
    en VENTA con precio valido. Se agrega automaticamente al final de las
    fichas para abrir la conversacion de credito de forma proactiva, en
    vez de esperar a que el cliente pregunte. Vacio para RENTA o precio
    invalido -- nunca inventa un numero sin base real.
    Acepta tanto 'VENTA' (bolsa ZMG) como 'sale' (EasyBroker crudo)."""
    op_l = (operacion or "").strip().lower()
    if op_l not in ("venta", "sale"):
        return ""
    m = re.search(r'[\d,]+\.?\d*', str(precio or ""))
    if not m:
        return ""
    try:
        precio_val = float(m.group(0).replace(",", ""))
    except (TypeError, ValueError):
        return ""
    if precio_val <= 0:
        return ""
    enganche = precio_val * 0.10
    return (f"\n\n💳 Con crédito bancario, el enganche estimado sería desde "
            f"${enganche:,.0f} MXN (10% aprox., puede variar según banco). "
            f"¿Te gustaría que veamos juntos si te alcanza?")

# ------------------------------------------------------------------
# PRECALIFICACION CREDITICIA
# ------------------------------------------------------------------
def calcular_costos_operacion(operacion, renta_mensual=None, precio_venta=None):
    """Presupuesto aproximado de gastos para formalizar la operación.
    RENTA: usa las cifras fijas de Acierta Max (oficina 161 del IJA para
    Justicia Alternativa) -- estos SÍ son números reales de la empresa,
    no una estimación de mercado.
    VENTA: da un RANGO aproximado de gastos notariales (varía por
    notaría y municipio) -- esto es una referencia general, no una
    cotización real de ninguna notaría en particular."""
    op = (operacion or "").lower()

    if op == "renta":
        renta = float(renta_mensual or 0)
        deposito = renta
        anticipado = renta
        investigacion = 1500
        justicia_alternativa = 2000
        total = deposito + anticipado + investigacion + justicia_alternativa
        return {
            "operacion": "renta",
            "desglose": {
                "Depósito en garantía (1 mes)": deposito,
                "Renta anticipada (1 mes)": anticipado,
                "Investigación (aval/inquilino)": investigacion,
                "Justicia Alternativa (IJA, oficina 161)": justicia_alternativa,
            },
            "total_aproximado": total,
            "documentos_necesarios": [
                "Identificación oficial con foto (INE)",
                "Datos completos: nombre, teléfono y correo electrónico",
                "Al menos 5 referencias personales (nombre y teléfono)",
                "Comprobante de ingresos de donde obtiene sus recursos (últimos 2 meses, con vigencia no mayor a 3 meses)",
                "Autorización de estudio en Buró de Crédito",
                "Datos del obligado solidario (aval): nombre completo, teléfono y correo",
                "Copia del predial de la propiedad del obligado solidario",
                "Pago de la investigación",
            ],
            "nota": ("Este presupuesto usa las cifras fijas de Acierta Max (investigación y "
                    "Justicia Alternativa ante la oficina 161 del IJA). El depósito y la renta "
                    "anticipada son sobre la renta mensual que me diste -- confírmalo con el "
                    "asesor antes de comprometerte, puede variar según el propietario."),
        }

    elif op == "venta":
        precio = float(precio_venta or 0)
        pct_min, pct_max = 0.04, 0.08  # rango típico de gastos notariales en México
        return {
            "operacion": "venta",
            "rango_gastos_aproximado": [round(precio * pct_min), round(precio * pct_max)],
            "porcentaje_referencia": "4% a 8% del valor de la propiedad (varía por notaría, municipio y si hay crédito hipotecario de por medio)",
            "incluye_tipicamente": [
                "Honorarios del notario",
                "ISAI (Impuesto Sobre Adquisición de Inmuebles)",
                "Derechos de Registro Público de la Propiedad",
                "Avalúo",
                "Certificados (libertad de gravamen, no adeudo de predial y agua)",
            ],
            "documentos_necesarios": (
                "Betty (responsable de crédito) le solicita al comprador la lista exacta de "
                "documentos, porque varía según el banco o institución que elija (bancario, "
                "Infonavit, Cofinavit, contado). No hay una lista única que MAX pueda dar de "
                "antemano para este caso."
            ),
            "nota": ("Este es un rango de REFERENCIA GENERAL, no una cotización real de ninguna "
                    "notaría específica -- el costo exacto lo confirma la notaría que elijan al "
                    "momento de la operación, y puede variar según si hay crédito bancario, "
                    "Infonavit, o es de contado."),
        }
    else:
        return {"error": "operacion debe ser 'renta' o 'venta'"}


def precalificar_credito(phone, ingreso_mensual, precio_objetivo,
                          tiene_imss=False, tiene_infonavit=False,
                          saldo_infonavit=0, enganche_disponible=0,
                          es_conyugal=False, historial_crediticio=""):
    """Calcula capacidad de credito hipotecario y orienta al prospecto.
    ESTO ES UNA SIMULACION con datos autoreportados por el cliente -- NO
    es una consulta real al Buro de Credito (eso requiere que Acierta Max
    este dado de alta como empresa afiliada ante Buro de Credito, con
    autorizacion firmada del cliente para cada consulta -- fuera del
    alcance de MAX). historial_crediticio es autoreportado por el cliente
    ("bueno"/"regular"/"malo"/"no se") y solo ajusta la estimacion --
    nunca reemplaza una consulta real."""
    ingreso = float(ingreso_mensual or 0)
    precio  = float(precio_objetivo or 0)
    enganche = float(enganche_disponible or 0)
    saldo_info = float(saldo_infonavit or 0)

    # Regla bancaria: mensualidad max = 30% del ingreso neto
    mensualidad_max = ingreso * 0.30
    # Con tasa promedio 10.75% a 20 anos, factor de pago ~$10.10 por cada $1,000
    FACTOR_PAGO = 10.10 / 1000  # mensualidad por peso de credito

    # Ajuste cualitativo por historial autoreportado -- SOLO afecta el
    # credito bancario (Infonavit tiene sus propias reglas de puntaje,
    # no depende del buro tradicional de la misma forma).
    hist = (historial_crediticio or "").lower()
    if hist in ("malo", "atrasos", "moroso", "mal historial"):
        factor_ajuste_banco = 0.60  # castiga fuerte la capacidad estimada
        nota_historial = ("Mencionaste antecedentes de atrasos -- esto puede reducir bastante tu "
                          "capacidad real o la tasa que te ofrezcan. La cifra de banco de abajo "
                          "ya viene reducida por precaución, pero SOLO el Buró de Crédito real, "
                          "consultado por el banco, da el número exacto.")
    elif hist in ("regular", "mas o menos", "más o menos"):
        factor_ajuste_banco = 0.85
        nota_historial = ("Con historial 'regular' la cifra de banco de abajo ya viene algo "
                          "reducida por precaución -- el banco puede ofrecerte más o menos, "
                          "según lo que su consulta real al buró arroje.")
    else:
        factor_ajuste_banco = 1.0
        nota_historial = ""
    credito_banco_max = (mensualidad_max / FACTOR_PAGO if mensualidad_max > 0 else 0) * factor_ajuste_banco

    # Credito maximo Infonavit 2026
    INFONAVIT_MAX_INDIVIDUAL = 2935002
    INFONAVIT_MAX_CONYUGAL   = 5870000
    infonavit_max = INFONAVIT_MAX_CONYUGAL if es_conyugal else INFONAVIT_MAX_INDIVIDUAL

    # Capacidad total segun escenario
    resultados = []
    viable = False

    # --- ESCENARIO 1: Solo banco ---
    if ingreso > 0:
        cap_banco = credito_banco_max + enganche
        pct_precio = (cap_banco / precio * 100) if precio > 0 else 0
        mens_estimada = (precio - enganche) * FACTOR_PAGO if precio > enganche else 0
        resultados.append({
            "tipo": "Credito bancario",
            "credito_max": round(credito_banco_max),
            "capacidad_total": round(cap_banco),
            "mensualidad": round(mens_estimada),
            "viable": cap_banco >= precio * 0.85,
            "nota": f"Enganche minimo requerido: ${precio*0.15:,.0f} (15%)"
        })
        if cap_banco >= precio * 0.85:
            viable = True

    # --- ESCENARIO 2: Infonavit (si aplica) ---
    if tiene_infonavit and tiene_imss:
        cap_info = infonavit_max + saldo_info + enganche
        resultados.append({
            "tipo": "Infonavit" + (" Unamos Creditos" if es_conyugal else ""),
            "credito_max": round(infonavit_max),
            "capacidad_total": round(cap_info),
            "mensualidad": round((min(precio, infonavit_max) * 0.01045 / 12) * 12 / 12),
            "viable": cap_info >= precio * 0.90,
            "nota": "Tasa fija 10.45% anual. Aplica para vivienda nueva o usada."
        })
        if cap_info >= precio * 0.90:
            viable = True

    # --- ESCENARIO 3: Cofinavit (banco + Infonavit) ---
    if tiene_infonavit and tiene_imss and ingreso > 0:
        cap_cofinavit = min(infonavit_max * 0.5, saldo_info + 500000) + credito_banco_max + enganche
        resultados.append({
            "tipo": "Cofinavit (Infonavit + Banco)",
            "credito_max": round(cap_cofinavit - enganche),
            "capacidad_total": round(cap_cofinavit),
            "mensualidad": round(mensualidad_max * 0.85),
            "viable": cap_cofinavit >= precio * 0.90,
            "nota": "Combina ambos creditos. Mayor poder de compra. Requiere aprobacion de ambas instituciones."
        })
        if cap_cofinavit >= precio * 0.90:
            viable = True

    # Construir respuesta
    brecha = precio - max((r["capacidad_total"] for r in resultados), default=0)
    mejor = max(resultados, key=lambda x: x["capacidad_total"]) if resultados else None

    return {
        "viable": viable,
        "precio_objetivo": precio,
        "ingreso_mensual": ingreso,
        "escenarios": resultados,
        "mejor_opcion": mejor["tipo"] if mejor else "Requiere mas informacion",
        "capacidad_maxima": round(mejor["capacidad_total"]) if mejor else 0,
        "brecha": round(max(brecha, 0)),
        "nota_historial_crediticio": nota_historial,
        "recomendacion": (
            "Con tu perfil, esta propiedad es viable. Te recomiendo cotizar en Condusef (condusef.gob.mx) para comparar bancos y elegir la mejor tasa. Un asesor de Acierta Max puede acompanarte en el proceso."
            if viable else
            f"Con tu perfil actual la propiedad de ${precio:,.0f} tiene una brecha de ${max(brecha,0):,.0f}. Te puedo mostrar opciones en tu rango real o explorar como ampliar tu capacidad (segundo titular, mayor enganche, o plazo mas largo)."
        ),
        "disclaimer_obligatorio": (
            "Esto es una SIMULACION orientativa con los datos que tú me diste (ingreso, si tienes "
            "Infonavit/IMSS, y tu propio historial crediticio si lo mencionaste) -- NO es una "
            "precalificación oficial de ningún banco ni una consulta real a tu Buró de Crédito. "
            "El número final que un banco te apruebe depende de su propia consulta al buró y sus "
            "políticas internas, que pueden dar un resultado distinto al de esta simulación."
        ),
        "simulador_condusef": "https://simulador.condusef.gob.mx/credito-hipotecario/",
        "nota": "Esta es una orientacion inicial — no sustituye la evaluacion formal del banco o Infonavit."
    }

# ------------------------------------------------------------------
# CALCULADORA ROI INVERSION INMOBILIARIA
# ------------------------------------------------------------------
def calcular_roi_inversion(phone, precio_compra, municipio,
                            recamaras=2, m2=None, tiene_amenidades=False,
                            con_credito=False, tasa_anual=10.75, plazo_anos=20):
    """Estima ROI de inversion inmobiliaria buscando rentas similares en el inventario."""
    precio = float(precio_compra or 0)
    muni_l = (municipio or "").lower()
    rec    = int(recamaras or 2)
    m2_val = float(m2 or 0)
    if precio == 0:
        return {"error": "Precio de compra requerido"}

    # Buscar rentas similares en el inventario para estimar renta real de mercado
    rentas_similares = []
    for p in INVENTARIO_ZMG:
        if p.get("Operacion","").upper() != "RENTA":
            op = p.get("Operacion","") or p.get("Operación","")
            if op.upper() != "RENTA":
                continue
        muni_p = (p.get("Municipio","") or "").lower()
        if muni_l and muni_l not in muni_p:
            continue
        rec_p = p.get("Recamaras") or p.get("Recámaras")
        try:
            rec_p = int(float(str(rec_p)))
        except Exception:
            rec_p = 0
        if abs(rec_p - rec) > 1:
            continue
        precio_r = p.get("Precio",0)
        try:
            precio_r = float(str(precio_r).replace(",",""))
        except Exception:
            continue
        if precio_r > 0:
            rentas_similares.append(precio_r)

    # Calcular renta estimada
    if rentas_similares:
        rentas_similares.sort()
        # Usar percentil 50 (mediana) para ser conservador
        n = len(rentas_similares)
        renta_estimada = rentas_similares[n // 2]
        fuente = f"mediana de {n} rentas similares en {municipio}"
    else:
        # Estimacion por m² si no hay datos (tipico ZMG: $180-$220/m²/mes)
        if m2_val > 0:
            renta_estimada = m2_val * (220 if tiene_amenidades else 180)
        else:
            renta_estimada = precio * 0.006  # regla empirica: 0.6% mensual
        fuente = "estimacion por metro cuadrado (sin rentas similares en inventario)"

    # Ajuste por amenidades premium
    if tiene_amenidades:
        renta_estimada *= 1.10  # 10% premium por amenidades

    renta_estimada = round(renta_estimada)
    renta_anual = renta_estimada * 12

    # Gastos operativos anuales (conservador)
    gastos_admin       = renta_anual * 0.08   # administracion/comision 8%
    gastos_mantto      = precio * 0.005       # mantenimiento 0.5% valor
    predial            = precio * 0.002       # predial aprox
    vacancia           = renta_anual * 0.08   # 1 mes sin rentar = 8%
    gastos_totales     = gastos_admin + gastos_mantto + predial + vacancia
    flujo_neto_anual   = renta_anual - gastos_totales

    # ROI sobre capital propio
    if con_credito:
        enganche = precio * 0.20  # 20% enganche tipico
        tasa     = float(tasa_anual or 10.75) / 100
        plazo    = int(plazo_anos or 20)
        # Mensualidad hipotecaria
        credito  = precio - enganche
        tasa_m   = tasa / 12
        n_pagos  = plazo * 12
        if tasa_m > 0:
            mensualidad_hip = credito * (tasa_m * (1+tasa_m)**n_pagos) / ((1+tasa_m)**n_pagos - 1)
        else:
            mensualidad_hip = credito / n_pagos
        costo_credito_anual = mensualidad_hip * 12
        flujo_con_credito   = flujo_neto_anual - costo_credito_anual
        roi_capital         = (flujo_con_credito / enganche * 100) if enganche > 0 else 0
        roi_bruto           = (renta_anual / precio * 100)
        capital_invertido   = enganche
    else:
        roi_bruto     = (renta_anual / precio * 100)
        roi_capital   = (flujo_neto_anual / precio * 100)
        flujo_con_credito = flujo_neto_anual
        capital_invertido = precio
        mensualidad_hip = 0

    recuperacion_anos = (capital_invertido / flujo_neto_anual) if flujo_neto_anual > 0 else 99

    # Semaforo de viabilidad
    if roi_bruto >= 7:
        semaforo = "EXCELENTE — rendimiento superior al promedio ZMG"
    elif roi_bruto >= 5:
        semaforo = "BUENO — rendimiento competitivo para la zona"
    elif roi_bruto >= 3.5:
        semaforo = "REGULAR — considerar plusvalia a largo plazo"
    else:
        semaforo = "BAJO — revisar si la plusvalia justifica la inversion"

    return {
        "precio_compra": precio,
        "municipio": municipio,
        "recamaras": rec,
        "renta_estimada_mensual": renta_estimada,
        "fuente_renta": fuente,
        "renta_anual_bruta": round(renta_anual),
        "gastos_anuales_estimados": round(gastos_totales),
        "flujo_neto_anual": round(flujo_neto_anual),
        "roi_bruto_anual_pct": round(roi_bruto, 2),
        "roi_sobre_capital_pct": round(roi_capital, 2),
        "recuperacion_anos": round(recuperacion_anos, 1),
        "semaforo": semaforo,
        "con_credito": con_credito,
        "mensualidad_hipotecaria": round(mensualidad_hip) if con_credito else 0,
        "flujo_mensual_libre": round(flujo_con_credito / 12),
        "recomendacion": (
            f"Renta estimada ${renta_estimada:,}/mes basada en {fuente}. "
            f"ROI bruto {roi_bruto:.1f}% anual. "
            f"{'Flujo positivo de $' + f'{flujo_con_credito/12:,.0f}' + '/mes despues de hipoteca y gastos.' if flujo_con_credito > 0 else 'Flujo negativo con credito — considerar mayor enganche o propiedad de menor precio.'} "
            f"Recuperacion estimada en {recuperacion_anos:.0f} anos."
        ),
        "nota": "Estimacion orientativa con datos del inventario ZMG. Los resultados reales dependen de ocupacion, condiciones del mercado y gastos reales de la propiedad."
    }

# ------------------------------------------------------------------
# WEBHOOK WATI
# ------------------------------------------------------------------
def _buscar_eb_en_payload(obj, _profundidad=0):
    """Busca un código EB-XXXXXX en CUALQUIER parte del payload de Wati,
    sin importar el nombre del campo. Esto cubre el caso de mensajes
    citados/reply (el cliente responde a un anuncio anterior): Wati puede
    mandar el texto original citado bajo un campo distinto a 'text' (el
    nombre exacto no está documentado de forma confiable y puede variar),
    así que en vez de adivinarlo, se recorre todo el JSON recibido."""
    if _profundidad > 6:
        return None
    if isinstance(obj, str):
        m = re.search(r'\b(?:EB|NJ)-[A-Z0-9]{4,8}\b', obj.upper())
        return m.group(0) if m else None
    if isinstance(obj, dict):
        for v in obj.values():
            r = _buscar_eb_en_payload(v, _profundidad + 1)
            if r:
                return r
    if isinstance(obj, list):
        for v in obj:
            r = _buscar_eb_en_payload(v, _profundidad + 1)
            if r:
                return r
    return None

_MENSAJES_PROCESADOS = {}  # whatsappMessageId -> timestamp
_MENSAJES_PROCESADOS_LOCK = threading.Lock()

def _es_mensaje_duplicado(msg_id):
    """Wati/Meta puede reintentar el mismo webhook si el procesamiento
    tarda (ej. el fast-path de VERIFICA hace varias llamadas seguidas:
    2 mensajes + notificación + guardar en Sheets). Sin esto, un reintento
    ejecuta TODO el flujo de nuevo -- se vio en producción: el saludo de
    VERIFICA le llegó dos veces al mismo cliente."""
    if not msg_id:
        return False
    ahora = time.time()
    with _MENSAJES_PROCESADOS_LOCK:
        for k in [k for k, t in _MENSAJES_PROCESADOS.items() if ahora - t > 600]:
            del _MENSAJES_PROCESADOS[k]
        if msg_id in _MENSAJES_PROCESADOS:
            return True
        _MENSAJES_PROCESADOS[msg_id] = ahora
        return False


# ------------------------------------------------------------------
# ORIGEN DEL CLIENTE (acierta.pro, inmobiliaria.pro, ikono.pro) y POSVENTA "MI CASA"
# Un solo número de WhatsApp para todo; MAX recuerda de qué sitio llegó cada cliente.
# ------------------------------------------------------------------
_RE_ORIGEN = re.compile(r"\b(acierta\s*\.?\s*pro|inmobiliaria\s*\.?\s*pro|ikono\s*\.?\s*pro|gruposancarlos\s*\.?\s*pro|inmobiliariogig\s*\.?\s*com)\b", re.I)


def _origen_detectar(phone, text):
    m = _RE_ORIGEN.search(text or "")
    if not m:
        return ""
    origen = re.sub(r"\s+", "", m.group(1).lower()).replace("pro", ".pro").replace("com", ".com").replace("..", ".")
    try:
        if memoria_leer(phone).get("ORIGEN") != origen:
            memoria_guardar(phone, ORIGEN=origen)
            MEMORIA_CACHE.pop(phone, None)
    except Exception:
        pass
    return origen


# Horario de asesores: todos los días de 9:00 a 19:00 (Guadalajara). MAX atiende 24 h.
def asesores_disponibles():
    try:
        h = int(hora_gdl()[11:13])
    except Exception:
        return True
    return 9 <= h < 19


def cuando_asesor():
    """Frase para el cliente sobre cuándo lo contacta un asesor."""
    if asesores_disponibles():
        return "en breve"
    try:
        h = int(hora_gdl()[11:13])
    except Exception:
        h = 20
    return "mañana a partir de las 9:00" if h >= 19 else "hoy a partir de las 9:00"


# Contenido que vio el cliente (blog, PULSO o publicación de redes con código), desde contenido.json del sitio
CONTENIDO_URL = "https://raw.githubusercontent.com/javiermendosalinas-afk/acierta-pro-web/main/contenido.json"
_CONTENIDO_CACHE = {"ts": 0, "items": {}}
_RE_CONTENIDO = re.compile(r"\b(BLOG\s*:\s*[a-z0-9-]+|PULSO-\d{2}|IG-[A-Z0-9-]{3,30})", re.I)


def contenido_items():
    if time.time() - _CONTENIDO_CACHE["ts"] > 3600 or not _CONTENIDO_CACHE["items"]:
        try:
            r = requests.get(CONTENIDO_URL, timeout=10)
            if r.status_code == 200:
                _CONTENIDO_CACHE["items"] = {i["codigo"].upper().replace(" ", ""): i for i in r.json().get("contenido", [])}
                _CONTENIDO_CACHE["ts"] = time.time()
        except Exception as e:
            print(f"[CONTENIDO] No pude leer contenido.json: {e}", flush=True)
    return _CONTENIDO_CACHE["items"]


def contenido_por_codigo(codigo):
    return contenido_items().get((codigo or "").upper().replace(" ", ""))


def _contenido_detectar(phone, text):
    m = _RE_CONTENIDO.search(text or "")
    if m:
        codigo = m.group(1).upper().replace(" ", "")
    elif re.search(r"open\s*house|d[ií]a de muertos", text or "", re.I):
        codigo = "IG-OPENHOUSE"
    elif re.match(r"^\s*corredor", text or "", re.I):
        codigo = "IG-CORREDOR"
    elif re.match(r"^\s*valor\b", text or "", re.I) or re.search(r"cu[aá]nto vale (mi|tu) (casa|depa|departamento|terreno|propiedad)", text or "", re.I):
        codigo = "IG-VALOR"
    else:
        return None
    item = contenido_por_codigo(codigo)
    if item:
        try:
            memoria_guardar(phone, ULTIMO_CONTENIDO=codigo)
            MEMORIA_CACHE.pop(phone, None)
        except Exception:
            pass
        print(f"[CONTENIDO] {phone} llegó por {codigo}", flush=True)
    return item


HOJA_POSVENTA = "Posventa"
COLS_POSVENTA = ["TELEFONO", "NOMBRE", "CLAVE", "INMUEBLE", "OPERACION", "ORIGEN", "ASESOR", "ASESOR_PHONE", "FECHA_ALTA",
                 "AUTORIZA", "SERVICIOS", "AVISOS", "ESTADO", "FIN_CONTRATO"]
_POSV_ESTADO = {}        # tel10 -> ("menu"|"recibo"|"proveedor"|"autoriza", expira)
_POSV_CACHE = {}
_POSV_NO = {}         # tel10 -> hasta cuándo sabemos que no es cliente de posventa


def _posv_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, HOJA_POSVENTA, COLS_POSVENTA) if libro else None


def posv_leer(phone):
    t10 = _ultimos10(phone)
    if t10 in _POSV_CACHE:
        return _POSV_CACHE[t10]
    if _POSV_NO.get(t10, 0) > time.time():
        return None
    try:
        sh = _posv_hoja()
        if not sh:
            return None
        for i, fila in enumerate(sh.get_all_values()[1:], start=2):
            if fila and _ultimos10(fila[0]) == t10:
                reg = dict(zip(COLS_POSVENTA, fila + [""] * (len(COLS_POSVENTA) - len(fila))))
                reg["_fila"] = i
                _POSV_CACHE[t10] = reg
                return reg
        _POSV_NO[t10] = time.time() + 600
    except Exception as e:
        print(f"[POSVENTA] Error leyendo: {e}", flush=True)
    return None


def posv_guardar(phone, **kw):
    t10 = _ultimos10(phone)
    try:
        sh = _posv_hoja()
        if not sh:
            return None
        reg = posv_leer(phone)
        if reg:
            reg.update(kw)
            sh.update(f"A{reg['_fila']}", [[reg.get(c, "") for c in COLS_POSVENTA]])
        else:
            reg = {c: "" for c in COLS_POSVENTA}
            reg.update(kw)
            reg["TELEFONO"] = "521" + t10
            _POSV_NO.pop(t10, None)
            sh.append_row([reg.get(c, "") for c in COLS_POSVENTA])
            reg["_fila"] = len(sh.get_all_values())
        _POSV_CACHE[t10] = reg
        return reg
    except Exception as e:
        print(f"[POSVENTA] Error guardando: {e}", flush=True)
        return None


def _posv_servicios(reg):
    try:
        return json.loads(reg.get("SERVICIOS") or "[]")
    except Exception:
        return []


def _posv_estado(phone, valor=None, minutos=60):
    t10 = _ultimos10(phone)
    if valor is None:
        e = _POSV_ESTADO.get(t10)
        return e[0] if e and e[1] > time.time() else ""
    if valor == "":
        _POSV_ESTADO.pop(t10, None)
    else:
        _POSV_ESTADO[t10] = (valor, time.time() + minutos * 60)
    return valor


_POSV_MENU = ("🏡 *Mi casa con Acierta Max*\n\n1️⃣ Registrar un recibo (CFE, SIAPA, internet, predial, gas) con una foto\n"
              "2️⃣ Ver mis próximos pagos\n3️⃣ Pedir mantenimiento o un proveedor de confianza\n4️⃣ Hablar con mi asesor\n\nResponde con el número.")


def _posventa_comando_asesor(phone, text):
    """POSVENTA 3312345678 Nombre Apellido | Inmueble | compra   (o renta | fin 2027-10-01)"""
    if _ultimos10(phone) not in {_ultimos10(v["phone"]) for v in VENDEDORES}:
        return False
    m = re.match(r"^\s*posventa\s+(\+?[\d\s-]{10,16})\s*(.*)$", text or "", re.I | re.S)
    if not m:
        return False
    tel = re.sub(r"\D", "", m.group(1))[-10:]
    partes = [p.strip() for p in m.group(2).split("|")]
    nombre = partes[0] if partes and partes[0] else "cliente"
    inmueble = partes[1] if len(partes) > 1 else ""
    operacion = "renta" if len(partes) > 2 and "rent" in partes[2].lower() else "compra"
    fin = ""
    for p in partes[2:]:
        f = re.search(r"(\d{4}-\d{2}-\d{2})", p)
        if f:
            fin = f.group(1)
    asesor = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == _ultimos10(phone)), "")
    clave = "".join(random.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(4))
    origen = (memoria_leer("521" + tel) or {}).get("ORIGEN", "")
    reg = posv_guardar(tel, NOMBRE=nombre, CLAVE=clave, INMUEBLE=inmueble, OPERACION=operacion, ORIGEN=origen, ASESOR=asesor,
                       ASESOR_PHONE=_ultimos10(phone), FECHA_ALTA=hora_gdl()[:10], ESTADO="activo", FIN_CONTRATO=fin, SERVICIOS="[]", AVISOS="{}")
    if not reg:
        wati_send_text(phone, "No pude dar de alta la posventa ahorita (error con la hoja). Inténtalo en unos minutos.")
        return True
    primer = nombre.split()[0]
    ok = wati_send_template_message("521" + tel, "posventa_bienvenida", [primer, clave])
    if not ok:
        ok = wati_send_text("521" + tel, f"¡Hola {primer}! Bienvenido a tu nueva casa 🏡. Soy MAX, de Acierta Max. Desde hoy te ayudo a recordar "
                                        f"tus pagos y el mantenimiento. Tu clave es *{clave}*. Responde *MI CASA* para empezar.", copiar=False)
    wati_send_text(phone, f"✅ Posventa dada de alta: {nombre} ({tel}) · clave {clave}" + (f" · {inmueble}" if inmueble else "")
                   + ("" if ok else "\n⚠️ No pude mandarle la bienvenida (falta la plantilla posventa_bienvenida o no ha escrito en 24 h). Pídele que escriba MI CASA."))
    return True


def _posv_leer_recibo(contenido, mime):
    import base64
    try:
        r = requests.post(ANTHROPIC_API, timeout=60, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": CLAUDE_MODEL, "max_tokens": 300, "messages": [{"role": "user", "content": [
                              {"type": "image", "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(contenido).decode()}},
                              {"type": "text", "text": "Es un recibo de un servicio de una casa en Jalisco, México. Responde SOLO un JSON con: "
                                                       "tipo (CFE, SIAPA, INTERNET, PREDIAL, GAS u OTRO), proveedor (texto corto), cuenta (número de servicio o de cuenta), "
                                                       "fecha_limite (AAAA-MM-DD, la fecha límite de pago), monto (número, total a pagar), periodicidad_meses "
                                                       "(CFE 2, SIAPA 2, internet 1, predial 12, gas 1 si no se indica). Si no es un recibo, responde {\"tipo\":\"NINGUNO\"}."}]}]})
        txt = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else {}
    except Exception as e:
        print(f"[POSVENTA] Error leyendo recibo: {e}", flush=True)
        return {}


def _posventa_entrante(phone, text, data):
    """Atiende a clientes de posventa. Devuelve True si el mensaje ya quedó atendido."""
    import unicodedata
    t = (text or "").strip()
    tn = re.sub(r"[^a-z0-9 ]", "", unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode()).strip()
    estado = _posv_estado(phone)
    pide_menu = tn in ("mi casa", "micasa", "menu", "posventa")
    tipo_msg = (data.get("type") or "").lower()
    responde_si = tn.startswith("si") and len(tn) <= 30
    if not (pide_menu or estado or responde_si):
        return False
    reg = posv_leer(phone)
    if responde_si and not (pide_menu or estado):
        try:
            if not reg or not json.loads(reg.get("AVISOS") or "{}").get("_ultimo_mant"):
                return False
        except Exception:
            return False
    if not reg:
        if pide_menu:
            wati_send_text(phone, "Todavía no tengo tu casa registrada en el servicio *Mi casa*. Se activa cuando cierras tu compra o renta con Acierta Max; "
                                  "tu asesor te da de alta ese día. Si ya cerraste, dime tu nombre y le aviso para activarlo hoy.", copiar=False)
            return True
        return False
    primer = (reg.get("NOMBRE") or "").split()[0] if reg.get("NOMBRE") else ""
    if not reg.get("AUTORIZA") and estado != "autoriza":
        _posv_estado(phone, "autoriza")
        wati_send_text(phone, f"¡Hola {primer}! 🏡 Para darte el servicio *Mi casa* necesito tu autorización para guardar tus recibos y documentos "
                              "en tu expediente de Acierta Max, conforme a nuestro aviso de privacidad. ¿Me autorizas? Responde *SÍ* o *NO*.", copiar=False)
        return True
    if estado == "autoriza":
        if tn.startswith("si"):
            posv_guardar(phone, AUTORIZA=hora_gdl()[:10])
            wati_send_text(phone, "¡Gracias! Listo ✅", copiar=False)
        else:
            posv_guardar(phone, AUTORIZA="NO")
            wati_send_text(phone, "Entendido; no guardaré documentos, solo las fechas y montos de tus pagos para avisarte.", copiar=False)
        _posv_estado(phone, "menu")
        wati_send_text(phone, _POSV_MENU, copiar=False)
        return True
    if pide_menu:
        _posv_estado(phone, "menu")
        wati_send_text(phone, _POSV_MENU, copiar=False)
        return True
    if estado == "recibo" and tipo_msg in ("image", "photo", "document"):
        archivo = data.get("fileName") or data.get("filename") or data.get("data")
        mime = "application/pdf" if tipo_msg == "document" else "image/jpeg"
        try:
            contenido = _wati_descargar_media(archivo)
        except Exception as e:
            print(f"[POSVENTA] No pude descargar el recibo: {e}", flush=True)
            wati_send_text(phone, "No pude abrir la foto; ¿me la mandas otra vez?", copiar=False)
            return True
        if reg.get("AUTORIZA") and reg.get("AUTORIZA") != "NO":
            try:
                guardar_documento_cliente(phone, archivo, f"recibo_{hora_gdl()[:10]}.{'pdf' if mime.endswith('pdf') else 'jpg'}", mimetype=mime)
            except Exception:
                pass
        datos = _posv_leer_recibo(contenido, mime) if mime.startswith("image") else {}
        if not datos or datos.get("tipo") in (None, "NINGUNO") or not datos.get("fecha_limite"):
            wati_send_text(phone, "Recibí tu archivo, pero no alcancé a leer la fecha límite y el monto. Escríbemelos así: *CFE 15/11 850* "
                                  "(servicio, fecha límite y monto) y lo registro.", copiar=False)
            return True
        servicios = [s for s in _posv_servicios(reg) if not (s.get("tipo") == datos["tipo"] and s.get("cuenta") == datos.get("cuenta"))]
        servicios.append({"tipo": datos["tipo"], "proveedor": datos.get("proveedor", ""), "cuenta": str(datos.get("cuenta", ""))[:30],
                          "vence": datos["fecha_limite"], "monto": datos.get("monto") or 0, "cada_meses": int(datos.get("periodicidad_meses") or 1)})
        posv_guardar(phone, SERVICIOS=json.dumps(servicios, ensure_ascii=False))
        f = datos["fecha_limite"]
        wati_send_text(phone, f"✅ Registrado: *{datos['tipo']}* · vence el {f[8:10]}/{f[5:7]} · ${float(datos.get('monto') or 0):,.0f}. "
                              "Te aviso 5 días antes. ¿Otro recibo? Mándame la foto, o escribe *MI CASA* para el menú.", copiar=False)
        _posv_estado(phone, "recibo", 30)
        return True
    if estado == "recibo" and t:
        m = re.match(r"^\s*([a-záéíóú]+)\s+(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\s+\$?([\d,\.]+)", t, re.I)
        if m:
            anio = int(m.group(4)) if m.group(4) else int(hora_gdl()[:4])
            anio = anio + 2000 if anio < 100 else anio
            vence = f"{anio:04d}-{int(m.group(3)):02d}-{int(m.group(2)):02d}"
            tipo = m.group(1).upper()
            cada = {"CFE": 2, "SIAPA": 2, "PREDIAL": 12}.get(tipo, 1)
            servicios = [s for s in _posv_servicios(reg) if s.get("tipo") != tipo]
            servicios.append({"tipo": tipo, "vence": vence, "monto": float(m.group(5).replace(",", "")), "cada_meses": cada})
            posv_guardar(phone, SERVICIOS=json.dumps(servicios, ensure_ascii=False))
            wati_send_text(phone, f"✅ Registrado: *{tipo}* · vence el {vence[8:10]}/{vence[5:7]}. Te aviso 5 días antes.", copiar=False)
            return True
    if estado == "proveedor" and t:
        _posv_estado(phone, "")
        asesor = reg.get("ASESOR_PHONE") or JAVIER_PHONE
        notificar_interno("521" + _ultimos10(asesor), f"🔧 Posventa: {reg.get('NOMBRE')} ({_ultimos10(phone)}) pide: {t[:200]}\nInmueble: {reg.get('INMUEBLE')}\n"
                          "Canalízalo con un proveedor de la red de confianza.", resumen_para_plantilla=f"Posventa: {reg.get('NOMBRE')} | WA: {_ultimos10(phone)} | {t[:80]}")
        wati_send_text(phone, f"¡Listo! Ya le avisé a {(reg.get('ASESOR') or 'tu asesor').split()[0]}; te contacta {cuando_asesor()} con un proveedor de confianza de Acierta Max. 🙌", copiar=False)
        return True
    if estado in ("menu", "recibo"):
        if tn in ("1", "uno"):
            _posv_estado(phone, "recibo", 30)
            wati_send_text(phone, "Mándame la *foto del recibo* (CFE, SIAPA, internet, predial o gas). Yo leo la fecha límite y el monto 📸", copiar=False)
            return True
        if tn in ("2", "dos"):
            s = sorted(_posv_servicios(reg), key=lambda x: x.get("vence", ""))
            wati_send_text(phone, ("📅 *Tus próximos pagos*\n" + "\n".join(f"• {x['tipo']}: {x['vence'][8:10]}/{x['vence'][5:7]} · ${float(x.get('monto') or 0):,.0f}" for x in s))
                           if s else "Aún no tienes recibos registrados. Responde *1* y mándame la foto de uno.", copiar=False)
            return True
        if tn in ("3", "tres"):
            _posv_estado(phone, "proveedor", 30)
            wati_send_text(phone, "¿Qué necesitas? Por ejemplo: impermeabilizar, plomería, electricidad, pintura, limpieza, fumigación, minisplit, mudanza…", copiar=False)
            return True
        if tn in ("4", "cuatro"):
            _posv_estado(phone, "")
            asesor = reg.get("ASESOR_PHONE") or JAVIER_PHONE
            notificar_interno("521" + _ultimos10(asesor), f"📞 Posventa: {reg.get('NOMBRE')} ({_ultimos10(phone)}) quiere hablar contigo.",
                              resumen_para_plantilla=f"Posventa: {reg.get('NOMBRE')} | WA: {_ultimos10(phone)} | quiere hablar")
            wati_send_text(phone, f"Le avisé a tu asesor; te escribe {cuando_asesor()}. 🙌 (Nuestros asesores atienden todos los días de 9:00 a 19:00.)", copiar=False)
            return True
    if tn.startswith("si") and reg:
        try:
            avisos = json.loads(reg.get("AVISOS") or "{}")
        except Exception:
            avisos = {}
        ult = avisos.get("_ultimo_mant")
        if ult:
            asesor = reg.get("ASESOR_PHONE") or JAVIER_PHONE
            notificar_interno("521" + _ultimos10(asesor), f"🔧 Posventa: {reg.get('NOMBRE')} ({_ultimos10(phone)}) quiere el servicio de *{ult}*.\nInmueble: {reg.get('INMUEBLE')}",
                              resumen_para_plantilla=f"Posventa: {reg.get('NOMBRE')} | WA: {_ultimos10(phone)} | {ult}")
            avisos.pop("_ultimo_mant", None)
            posv_guardar(phone, AVISOS=json.dumps(avisos, ensure_ascii=False))
            wati_send_text(phone, f"¡Perfecto! Tu asesor te contacta {cuando_asesor()} con un proveedor de confianza para agendarlo. 🙌", copiar=False)
            return True
    return False


_MANT_TEMPORADA = [(1, "pago anticipado del predial (con descuento)", "compra"), (3, "servicio a minisplits y fumigación", ""),
                   (4, "impermeabilización antes de las lluvias", "compra"), (10, "limpieza de tinaco y cisterna", "")]


def _posv_sumar_meses(fecha, meses):
    a, m, d = int(fecha[:4]), int(fecha[5:7]), int(fecha[8:10])
    m += meses
    a += (m - 1) // 12
    m = (m - 1) % 12 + 1
    import calendar
    return f"{a:04d}-{m:02d}-{min(d, calendar.monthrange(a, m)[1]):02d}"


def posventa_revisar(hoy=None):
    """Recordatorios del día: pagos 5 días antes, mantenimiento de temporada y renovación de renta."""
    hoy = hoy or hora_gdl()[:10]
    enviados = 0
    try:
        sh = _posv_hoja()
        filas = sh.get_all_values()[1:] if sh else []
    except Exception as e:
        print(f"[POSVENTA] Error leyendo hoja: {e}", flush=True)
        return 0
    from datetime import date
    dhoy = date.fromisoformat(hoy)
    for i, fila in enumerate(filas, start=2):
        reg = dict(zip(COLS_POSVENTA, fila + [""] * (len(COLS_POSVENTA) - len(fila))))
        reg["_fila"] = i
        if reg.get("ESTADO") != "activo" or not reg.get("TELEFONO"):
            continue
        tel, primer = reg["TELEFONO"], (reg.get("NOMBRE") or "").split()[0] if reg.get("NOMBRE") else ""
        try:
            avisos = json.loads(reg.get("AVISOS") or "{}")
        except Exception:
            avisos = {}
        servicios, cambio = _posv_servicios(reg), False
        for s in servicios:
            try:
                dv = date.fromisoformat(s["vence"])
            except Exception:
                continue
            dias = (dv - dhoy).days
            clave = f"pago:{s['tipo']}:{s['vence']}"
            if dias == 5 and clave not in avisos:
                monto = f"${float(s.get('monto') or 0):,.0f}" + (" aprox." if s.get("estimado") else "")
                if wati_send_template_message(tel, "recordatorio_pago", [primer, s["tipo"], f"{s['vence'][8:10]}/{s['vence'][5:7]}", monto]):
                    avisos[clave] = hoy
                    enviados += 1
                    cambio = True
            if dias <= -3:
                s["vence"] = _posv_sumar_meses(s["vence"], int(s.get("cada_meses") or 1))
                s["estimado"] = True
                cambio = True
        for mes, tema, solo in _MANT_TEMPORADA:
            clave = f"mant:{tema}:{dhoy.year}"
            if dhoy.month == mes and dhoy.day == 5 and clave not in avisos and (not solo or reg.get("OPERACION") == solo):
                if wati_send_template_message(tel, "recordatorio_mantenimiento", [primer, tema]):
                    avisos[clave] = hoy
                    avisos["_ultimo_mant"] = tema
                    enviados += 1
                    cambio = True
        if reg.get("OPERACION") == "renta" and reg.get("FIN_CONTRATO"):
            try:
                if (date.fromisoformat(reg["FIN_CONTRATO"]) - dhoy).days == 60 and "renovacion" not in avisos:
                    if wati_send_template_message(tel, "recordatorio_mantenimiento", [primer, "renovación de tu contrato de renta (vence en 60 días)"]):
                        avisos["renovacion"] = hoy
                        avisos["_ultimo_mant"] = "renovación de contrato de renta"
                        enviados += 1
                        cambio = True
            except Exception:
                pass
        if cambio:
            reg["SERVICIOS"], reg["AVISOS"] = json.dumps(servicios, ensure_ascii=False), json.dumps(avisos, ensure_ascii=False)
            try:
                sh.update(f"A{i}", [[reg.get(c, "") for c in COLS_POSVENTA]])
                _POSV_CACHE.pop(_ultimos10(tel), None)
            except Exception as e:
                print(f"[POSVENTA] Error guardando avisos de {tel}: {e}", flush=True)
    print(f"[POSVENTA] Revisión {hoy}: {enviados} recordatorios enviados", flush=True)
    return enviados


def _loop_posventa():
    ultimo = ""
    while True:
        try:
            ahora = hora_gdl()
            if ahora[:10] != ultimo and ahora[11:13] >= "09":
                ultimo = ahora[:10]
                posventa_revisar(ahora[:10])
        except Exception as e:
            print(f"[POSVENTA] Error en el ciclo: {e}", flush=True)
        time.sleep(600)


threading.Thread(target=_loop_posventa, daemon=True).start()


# ------------------------------------------------------------------
# REGISTRO DE CORREDORES (Open House Bella Vittoria, 4% de comisión)
# El corredor escribe CORREDOR; queda registrado con folio, fecha y hora: corredor, inmobiliaria,
# su WhatsApp, cliente y últimos 4 dígitos del teléfono del cliente. Gana el primer registro.
# ------------------------------------------------------------------
HOJA_CORREDORES = "Registro corredores"
COLS_CORREDORES = ["FOLIO", "FECHA", "CORREDOR", "INMOBILIARIA", "CORREDOR_TEL", "CLIENTE", "CLIENTE_ULT4", "DESARROLLO", "VIGENCIA", "ESTATUS", "NOTAS"]
CORREDOR_DESARROLLO = "Bella Vittoria · promoción corredores 4% (octubre 2026)"
CORREDOR_VIGENCIA = "Apartado del 14-oct al 15-nov-2026; escritura a más tardar el 05-ene-2027; 4% IVA incluido, pagado al recibir el pago total"
_CORR_ESTADO = {}   # tel10 -> {"paso":..., "datos": {...}, "expira": ts}


def _corr_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, HOJA_CORREDORES, COLS_CORREDORES) if libro else None


def _corr_norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z ]", " ", s).split())


def _corr_registros():
    try:
        sh = _corr_hoja()
        return [dict(zip(COLS_CORREDORES, f + [""] * (len(COLS_CORREDORES) - len(f)))) for f in (sh.get_all_values()[1:] if sh else [])]
    except Exception as e:
        print(f"[CORREDOR] Error leyendo: {e}", flush=True)
        return []


def _corr_mismo_cliente(a_nombre, a_ult4, b_nombre, b_ult4):
    if a_ult4 != b_ult4:
        return False
    a, b = _corr_norm(a_nombre).split(), _corr_norm(b_nombre).split()
    return bool(a and b and a[0] == b[0] and (len(a) == 1 or len(b) == 1 or a[1] == b[1]))


def _corr_guardar(phone, d):
    regs = _corr_registros()
    previo = next((r for r in regs if _corr_mismo_cliente(r["CLIENTE"], r["CLIENTE_ULT4"], d["cliente"], d["ult4"])), None)
    if previo and _ultimos10(previo["CORREDOR_TEL"]) != _ultimos10(phone):
        notificar_interno(JAVIER_PHONE, f"⚠️ CONFLICTO DE CORREDOR\nCliente {d['cliente']} (···{d['ult4']}) ya estaba registrado con folio {previo['FOLIO']} "
                          f"por {previo['CORREDOR']} ({previo['INMOBILIARIA']}) el {previo['FECHA']}.\nAhora lo intenta registrar {d['corredor']} ({d['inmobiliaria']}, {_ultimos10(phone)}).",
                          resumen_para_plantilla=f"Conflicto corredor: {d['cliente']} ···{d['ult4']} | {previo['FOLIO']}")
        return None, previo
    if previo:
        return previo["FOLIO"], None
    folio = f"CORR-{len(regs) + 1:04d}"
    fila = [folio, hora_gdl()[:16], d["corredor"], d["inmobiliaria"], "521" + _ultimos10(phone), d["cliente"], d["ult4"],
            CORREDOR_DESARROLLO, CORREDOR_VIGENCIA, "registrado", ""]
    _corr_hoja().append_row(fila)
    notificar_interno(JAVIER_PHONE, f"🤝 NUEVO REGISTRO DE CORREDOR {folio}\nCorredor: {d['corredor']} · {d['inmobiliaria']} · {_ultimos10(phone)}\n"
                      f"Cliente: {d['cliente']} (···{d['ult4']})\n{CORREDOR_DESARROLLO} · 4% · {CORREDOR_VIGENCIA}",
                      resumen_para_plantilla=f"Corredor {folio}: {d['corredor']} | cliente {d['cliente']} ···{d['ult4']}")
    return folio, None


def _corredor_entrante(phone, text):
    """Registro guiado de corredores. Devuelve True si el mensaje quedó atendido."""
    t = (text or "").strip()
    t10 = _ultimos10(phone)
    est = _CORR_ESTADO.get(t10)
    if est and est["expira"] < time.time():
        _CORR_ESTADO.pop(t10, None); est = None
    # Javier o un asesor: lista de registros
    if re.fullmatch(r"\s*corredores\s*", t, re.I) and t10 in {_ultimos10(v["phone"]) for v in VENDEDORES}:
        regs = _corr_registros()
        wati_send_text(phone, ("🤝 *Registro de corredores*\n" + "\n".join(
            f"{r['FOLIO']} · {r['FECHA'][5:10]} · {r['CLIENTE']} ···{r['CLIENTE_ULT4']} → {r['CORREDOR']} ({r['INMOBILIARIA']}) · {r['ESTATUS']}" for r in regs[-25:]))
                       if regs else "Aún no hay corredores registrados.")
        return True
    if not est and not re.match(r"^\s*corredor\b", t, re.I):
        return False
    if not est:
        resto = re.sub(r"^\s*corredor\b[\s:·\-]*", "", t, flags=re.I)
        # Todo en un mensaje: CORREDOR Nombre | Inmobiliaria | Cliente | 1234
        partes = [p.strip() for p in re.split(r"[|\n]", resto) if p.strip()]
        ult4 = next((re.sub(r"\D", "", p)[-4:] for p in partes if len(re.sub(r"\D", "", p)) >= 4), "")
        textos = [p for p in partes if not re.fullmatch(r"[\d\s\-·.]+", p) and not re.search(r"registrar a mi cliente|open house", p, re.I)]
        conocido = next((r for r in reversed(_corr_registros()) if _ultimos10(r["CORREDOR_TEL"]) == t10), None)
        datos = {"corredor": conocido["CORREDOR"] if conocido else "", "inmobiliaria": conocido["INMOBILIARIA"] if conocido else ""}
        if len(textos) >= 3 and ult4:
            datos.update(corredor=textos[0], inmobiliaria=textos[1], cliente=textos[2], ult4=ult4)
            return _corr_cerrar(phone, datos)
        if conocido:
            _CORR_ESTADO[t10] = {"paso": "cliente", "datos": datos, "expira": time.time() + 1800}
            wati_send_text(phone, f"¡Hola, {datos['corredor'].split()[0]}! 🤝 Registremos a tu cliente para *Bella Vittoria* "
                                  "con *4% de comisión* (apartados del 14 de octubre al 15 de noviembre).\n\n¿Cuál es el *nombre completo de tu cliente*?", copiar=False)
        else:
            _CORR_ESTADO[t10] = {"paso": "corredor", "datos": datos, "expira": time.time() + 1800}
            wati_send_text(phone, "¡Hola! 🤝 Este mes compartimos *4% de comisión (IVA incluido)* en *Bella Vittoria*, en lugar del 2% habitual, "
                                  "para clientes que aparten del 14 de octubre al 15 de noviembre de 2026.\n\n" + "🏡 *Bella Vittoria* · Cobre 4232, Lomas de la Victoria, Tlaquepaque · *entrega inmediata*\n"
                          "• 16 departamentos disponibles: 14 de *71 m² a $3,450,000* y 2 de *78 m² a $3,800,000*\n"
                          "• Apartado con *$100,000* · Infonavit, Cofinavit, crédito bancario o contado\n"
                          "• Contrato conforme a la NOM-247 y Profeco\n"
                          "• Sitio: bellavittoria.vip · Fichas para tu bolsa: EasyBroker *EB-VI0283* · NeoJaus *NJ-B341*\n\n" +
                                  "Registremos a tu cliente:\n1️⃣ ¿Cuál es *tu nombre completo* y tu *inmobiliaria*? "
                                  "(por ejemplo: Juan Pérez, Inmobiliaria Las Águilas)", copiar=False)
        return True
    d, paso = est["datos"], est["paso"]
    if paso == "corredor":
        partes = [p.strip() for p in re.split(r",|\||·| de la inmobiliaria | inmobiliaria ", t, maxsplit=1) if p.strip()]
        d["corredor"] = partes[0][:60]
        d["inmobiliaria"] = (partes[1] if len(partes) > 1 else "independiente")[:60]
        est.update(paso="cliente", expira=time.time() + 1800)
        wati_send_text(phone, "2️⃣ ¿Cuál es el *nombre completo de tu cliente*?", copiar=False)
        return True
    if paso == "cliente":
        if len(_corr_norm(t).split()) < 2:
            wati_send_text(phone, "Necesito *nombre y apellido* de tu cliente para registrarlo bien. 🙏", copiar=False)
            return True
        d["cliente"] = t[:60]
        est.update(paso="ult4", expira=time.time() + 1800)
        wati_send_text(phone, "3️⃣ ¿Cuáles son los *últimos 4 dígitos del teléfono* de tu cliente? (solo los 4 números; así protegemos sus datos)", copiar=False)
        return True
    if paso == "ult4":
        digitos = re.sub(r"\D", "", t)
        if len(digitos) < 4:
            wati_send_text(phone, "Escríbeme solo los *4 últimos dígitos* del teléfono de tu cliente, por ejemplo: 4521", copiar=False)
            return True
        d["ult4"] = digitos[-4:]
        _CORR_ESTADO.pop(t10, None)
        return _corr_cerrar(phone, d)
    return False


def _corr_cerrar(phone, d):
    try:
        folio, previo = _corr_guardar(phone, d)
    except Exception as e:
        print(f"[CORREDOR] Error guardando: {e}", flush=True)
        notificar_interno(JAVIER_PHONE, f"🤝 Registro de corredor (no se pudo guardar en la hoja, regístralo a mano):\nCorredor: {d.get('corredor')} · {d.get('inmobiliaria')} · {_ultimos10(phone)}\n"
                          f"Cliente: {d.get('cliente')} (···{d.get('ult4')})", resumen_para_plantilla=f"Corredor: {d.get('corredor')} | {d.get('cliente')} ···{d.get('ult4')}")
        wati_send_text(phone, "Recibí tus datos y ya se los pasé a Javier Mendoza para confirmar tu registro por escrito. 🙌", copiar=False)
        return True
    if previo:
        wati_send_text(phone, f"Ese cliente (···{d['ult4']}) ya está registrado por otro corredor con fecha anterior. "
                              "Le avisé a Javier Mendoza para revisarlo contigo. 🙏", copiar=False)
        return True
    wati_send_text(phone, f"✅ *Registro {folio}*\nCorredor: {d['corredor']} · {d['inmobiliaria']}\nCliente: {d['cliente']} (tel. ···{d['ult4']})\n"
                          f"Desarrollo: {CORREDOR_DESARROLLO}\n\n💰 *4% de comisión, IVA incluido*, si tu cliente aparta del 14 de octubre al 15 de noviembre de 2026 y escritura a más tardar "
                          "el 5 de enero de 2027. La comisión se paga al recibir el pago total, contra tu factura. Las condiciones se confirman por escrito con Acierta Max.\n\n"
                          "📞 Para coordinar visitas y dar seguimiento, comunícate con *Javier Mendoza* al *33 2497 0007*.\n\n"
                          "📍 Open House: sábado 31 de octubre, 10:00 a 14:00, Cobre 4232, Lomas de la Victoria.\n"
                          "Para registrar a otro cliente, escribe *CORREDOR* otra vez. 🙌", copiar=False)
    return True


# ------------------------------------------------------------------
# CONFIRMACIÓN DE ASISTENCIA AL OPEN HOUSE (Bella Vittoria, 31-oct-2026)
# ------------------------------------------------------------------
HOJA_OH = "Asistentes Open House"
COLS_OH = ["FOLIO", "FECHA", "NOMBRE", "TELEFONO", "PERSONAS", "HORARIO", "PAGO", "CORREDOR", "RECORDATORIOS", "ESTATUS"]
OH_FECHA = "2026-10-31"
OH_DIRECCION = "Cobre 4232, Lomas de la Victoria, Tlaquepaque"
OH_MAPA = "https://www.google.com/maps/search/?api=1&query=BellaVittoria%20Residencial%20Cobre%204232&query_place_id=ChIJBfJ4Z2WtKIQRyzWSZl3_wRc"
_OH_ESTADO = {}
_OH_HORAS = {"1": "10:00", "2": "11:00", "3": "12:00", "4": "13:00"}
_OH_PAGO = {"1": "Infonavit o Cofinavit", "2": "crédito bancario", "3": "contado", "4": "aún no sabe"}


def _oh_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, HOJA_OH, COLS_OH) if libro else None


def _oh_registros():
    try:
        sh = _oh_hoja()
        return [dict(zip(COLS_OH, f + [""] * (len(COLS_OH) - len(f)))) for f in (sh.get_all_values()[1:] if sh else [])]
    except Exception as e:
        print(f"[OPEN HOUSE] Error leyendo: {e}", flush=True)
        return []


PROMO_BV_NAVIDAD = ("🔥 *OPORTUNIDAD DE CIERRE DE AÑO · BELLA VITTORIA*\n"
                    "Compra *a estrenar con menos de 3 millones dentro de Periférico*: departamento de *71 m²* "
                    "(2 recámaras, 2 baños, 1 cajón) a *$2,950,000* en lugar de $3,450,000 — *ahorras $500,000*.\n"
                    "⚠️ *Solo 3 departamentos seleccionados* (precio de lista $3,450,000; promoción única). Válido para apartados hasta el *15 de diciembre de 2026* o hasta agotar las 3 unidades. "
                    "Aplica con contado, crédito bancario o INFONAVIT/COFINAVIT. Apartas con $100,000. Entrega inmediata.\n"
                    "🎄 Además, por departamento apartado antes del 31 de diciembre te llevas *gratis un calentador solar de agua*.\n"
                    "Detalles: bellavittoria.vip")


def _oh_entrante(phone, text):
    # El Open House fue el 31-oct-2026. Desde el 1-nov: si alguien lo menciona, se le informa
    # y se le ofrece la promoción vigente; lo demás (incluido "Bella Vittoria") va al flujo normal.
    if hora_gdl()[:10] > "2026-10-31":
        if re.search(r"open\s*house|d[ií]a de muertos", text or "", re.I):
            wati_send_text(phone, "El Open House de Día de Muertos ya concluyó, ¡gracias por tu interés! 🙌\n\n" + PROMO_BV_NAVIDAD +
                           "\n\n¿Te gustaría agendar una visita a Bella Vittoria esta semana?", copiar=False)
            return True
        return False
    t = (text or "").strip()
    t10 = _ultimos10(phone)
    if hora_gdl()[:10] > OH_FECHA:
        return False
    est = _OH_ESTADO.get(t10)
    if est and est["expira"] < time.time():
        _OH_ESTADO.pop(t10, None); est = None
    if re.fullmatch(r"\s*asistentes\s*", t, re.I) and t10 in {_ultimos10(v["phone"]) for v in VENDEDORES}:
        regs = [r for r in _oh_registros() if r["ESTATUS"] != "cancelado"]
        por_hora = {}
        for r in regs:
            por_hora[r["HORARIO"]] = por_hora.get(r["HORARIO"], 0) + int(r["PERSONAS"] or 1)
        total = sum(por_hora.values())
        wati_send_text(phone, (f"🌼 *Open House · {len(regs)} confirmaciones, {total} personas*\n" +
                               " · ".join(f"{h}: {n}" for h, n in sorted(por_hora.items())) + "\n\n" +
                               "\n".join(f"{r['FOLIO']} · {r['NOMBRE']} ({r['PERSONAS']}) · {r['HORARIO']} · {r['PAGO']}"
                                         + (f" · corredor {r['CORREDOR']}" if r["CORREDOR"] else "") for r in regs[-30:]))
                       if regs else "Aún no hay confirmaciones para el Open House.")
        return True
    es_bv = (not est and not re.search(r"eb-wu8547|eb-wg7572|\brenta", t, re.I)
             and bool(re.search(r"bella\s*vit+oria|bellavit+oria|\bbella\b|eb-vi0283", t, re.I)))
    if not est and not es_bv and not re.search(r"open\s*house|d[ií]a de muertos", t, re.I):
        return False
    if not est:
        previo = next((r for r in _oh_registros() if _ultimos10(r["TELEFONO"]) == t10 and r["ESTATUS"] != "cancelado"), None)
        if previo:
            wati_send_text(phone, f"¡Ya estás en la lista! 🌼 Folio *{previo['FOLIO']}*: {previo['PERSONAS']} persona(s), llegada {previo['HORARIO']}.\n"
                                  f"📍 {OH_DIRECCION}\n{OH_MAPA}\nSi necesitas cambiar algo, escríbeme aquí.", copiar=False)
            return True
        try:
            nombre = (memoria_leer(phone) or {}).get("NOMBRE", "")
        except Exception:
            nombre = ""
        _OH_ESTADO[t10] = {"paso": "personas" if nombre else "nombre", "datos": {"nombre": nombre}, "expira": time.time() + 3600}
        if es_bv:
            # Hasta el 31-oct, BELLAVITTORIA = información del Open House (desde el 1-nov vuelve la ficha normal)
            cap = ("🌼 *OPEN HOUSE DE DÍA DE MUERTOS · BELLA VITTORIA*\n📅 Sábado 31 de octubre · 10:00 a 14:00\n📍 " + OH_DIRECCION + "\n🗺️ " + OH_MAPA)
            if not wati_send_image(phone, "https://acierta.pro/assets/openhouse/bv-03-sala-cocina.jpg", cap):
                wati_send_text(phone, cap, copiar=False)
            wati_send_text(phone, "🏛 Departamentos nuevos de 2 recámaras y 2 baños, 70 a 78 m², roof top, lobby, terraza con asadores y seguridad 24 h. "
                                  "Dentro de Periférico, a minutos de Plaza del Sol. Entrega inmediata.\n\n"
                                  "💰 *Desde $3,450,000* · 💳 Usa tu *Infonavit*, Cofinavit o crédito bancario: nuestra especialista te calcula tu crédito ese mismo día.\n"
                                  "🎁 Si apartas durante el Open House, te regalamos un *calentador solar*.\n\n"
                                  "📸 Fotos y detalles: acierta.pro/open-house.html", copiar=False)
            FICHAS_ENVIADAS.setdefault(phone, set()).add("bellavittoria")
            if CAMPANAS.get("bellavittoria"):
                threading.Thread(target=_campana_avisar_asesor, args=(phone, t, CAMPANAS["bellavittoria"]), daemon=True).start()
            wati_send_text(phone, ("¿Te aparto tu lugar? 🙌 " + (f"{nombre.split()[0]}, ¿cuántas personas vienen contigo (incluyéndote)?" if nombre
                                   else "¿A nombre de quién registro tu asistencia?")), copiar=False)
            return True
        wati_send_text(phone, "🌼 ¡Qué gusto! Te apartamos tu lugar en el *Open House de Día de Muertos de Bella Vittoria*: "
                              "sábado 31 de octubre, de 10:00 a 14:00. Son 3 preguntas rápidas.\n\n"
                              + (f"1️⃣ {nombre.split()[0]}, ¿cuántas personas vienen contigo (incluyéndote)?" if nombre else "1️⃣ ¿A nombre de quién registro tu asistencia?"),
                       copiar=False)
        return True
    d, paso = est["datos"], est["paso"]
    if paso == "nombre":
        d["nombre"] = t[:60]
        est.update(paso="personas", expira=time.time() + 3600)
        wati_send_text(phone, f"Gracias, {d['nombre'].split()[0]}. 2️⃣ ¿Cuántas personas vienen contigo (incluyéndote)?", copiar=False)
        return True
    if paso == "personas":
        m = re.search(r"\d+", t)
        palabras = {"una": 1, "uno": 1, "sola": 1, "solo": 1, "dos": 2, "pareja": 2, "tres": 3, "cuatro": 4, "cinco": 5}
        n = int(m.group(0)) if m else next((v for k, v in palabras.items() if k in t.lower()), 0)
        if not n:
            wati_send_text(phone, "¿Cuántas personas en total? Escríbeme el número, por ejemplo: 2", copiar=False)
            return True
        d["personas"] = str(min(n, 15))
        est.update(paso="hora", expira=time.time() + 3600)
        wati_send_text(phone, "3️⃣ ¿A qué hora llegarías, más o menos?\n1️⃣ 10:00  2️⃣ 11:00  3️⃣ 12:00  4️⃣ 13:00", copiar=False)
        return True
    if paso == "hora":
        m = re.search(r"\b(1[0-3])\b", t)
        k = next((c for c in "1234" if re.fullmatch(rf"\s*{c}\s*", t)), None)
        d["horario"] = _OH_HORAS[k] if k else (f"{m.group(1)}:00" if m else "")
        if not d["horario"]:
            wati_send_text(phone, "Elige una opción: 1️⃣ 10:00  2️⃣ 11:00  3️⃣ 12:00  4️⃣ 13:00", copiar=False)
            return True
        est.update(paso="pago", expira=time.time() + 3600)
        wati_send_text(phone, "Última: ¿cómo pagarías tu departamento? Así nuestra especialista en crédito llega preparada para ti.\n"
                              "1️⃣ Infonavit o Cofinavit  2️⃣ Crédito bancario  3️⃣ Contado  4️⃣ Aún no sé", copiar=False)
        return True
    if paso == "pago":
        k = next((c for c in "1234" if re.fullmatch(rf"\s*{c}\s*", t)), None)
        tl = t.lower()
        d["pago"] = _OH_PAGO[k] if k else ("Infonavit o Cofinavit" if "infonavit" in tl or "cofinavit" in tl else "crédito bancario" if "banc" in tl
                                          else "contado" if "contado" in tl else "aún no sabe")
        _OH_ESTADO.pop(t10, None)
        corredor = ""
        try:
            ult4 = t10[-4:]
            reg_c = next((r for r in _corr_registros() if r["CLIENTE_ULT4"] == ult4 and _corr_norm(r["CLIENTE"]).split()[:1] == _corr_norm(d["nombre"]).split()[:1]), None)
            corredor = f"{reg_c['CORREDOR']} ({reg_c['FOLIO']})" if reg_c else ""
        except Exception:
            pass
        try:
            regs = _oh_registros()
            folio = f"OH-{len(regs) + 1:03d}"
            _oh_hoja().append_row([folio, hora_gdl()[:16], d["nombre"], "521" + t10, d["personas"], d["horario"], d["pago"], corredor, "", "confirmado"])
        except Exception as e:
            print(f"[OPEN HOUSE] Error guardando: {e}", flush=True)
            folio = "(por confirmar)"
        wati_send_text(phone, f"✅ *¡Listo, {d['nombre'].split()[0]}! Tu lugar está confirmado.* Folio {folio}\n"
                              f"🌼 Open House de Día de Muertos · Bella Vittoria\n📅 Sábado 31 de octubre · llegada {d['horario']} · {d['personas']} persona(s)\n"
                              f"📍 {OH_DIRECCION}\n🗺️ {OH_MAPA}\n\n🎁 Si apartas ese día, te regalamos un *calentador solar*. "
                              "Trae una identificación; si piensas usar tu Infonavit, ten a la mano tu acceso a Mi Cuenta Infonavit.\n"
                              "Te mando un recordatorio un día antes. ¡Te esperamos!", copiar=False)
        notificar_interno(JAVIER_PHONE, f"🌼 OPEN HOUSE · nueva confirmación {folio}\n{d['nombre']} · {t10} · {d['personas']} persona(s) · {d['horario']}\n"
                          f"Pago: {d['pago']}" + (f"\nViene de corredor: {corredor}" if corredor else ""),
                          resumen_para_plantilla=f"Open House {folio}: {d['nombre']} | {d['personas']} pers | {d['horario']}")
        try:
            memoria_guardar(phone, NOMBRE=d["nombre"], ULTIMO_CONTENIDO="IG-OPENHOUSE")
        except Exception:
            pass
        return True
    return False


def oh_recordatorios(hoy_hora=None):
    """Viernes 30-oct 17:00 y sábado 31-oct 8:30: recordatorio a quienes confirmaron."""
    ahora = hoy_hora or hora_gdl()
    tipo = "dia_antes" if ahora[:10] == "2026-10-30" and ahora[11:13] >= "17" else "mismo_dia" if ahora[:10] == OH_FECHA and "08:30" <= ahora[11:16] < "12:00" else ""
    if not tipo:
        return 0
    enviados = 0
    try:
        sh = _oh_hoja(); filas = sh.get_all_values()[1:] if sh else []
    except Exception:
        return 0
    for i, f in enumerate(filas, start=2):
        r = dict(zip(COLS_OH, f + [""] * (len(COLS_OH) - len(f))))
        if r["ESTATUS"] == "cancelado" or tipo in r["RECORDATORIOS"]:
            continue
        nombre = (r["NOMBRE"] or "").split()[0]
        if tipo == "dia_antes":
            txt = (f"🌼 ¡{nombre}, mañana es el *Open House de Día de Muertos* en Bella Vittoria! Te esperamos a las {r['HORARIO']} "
                   f"en {OH_DIRECCION}. 🗺️ {OH_MAPA}\n¿Sigue en pie? Responde *SÍ*, o escríbeme si necesitas cambiar la hora.")
        else:
            txt = (f"🌼 ¡Hoy es el día, {nombre}! Te esperamos a las {r['HORARIO']} en Bella Vittoria, {OH_DIRECCION}. 🗺️ {OH_MAPA}\n"
                   "Recuerda: si apartas hoy, te llevas un calentador solar. 🎁")
        ok = wati_send_template_message(r["TELEFONO"], "recordatorio_evento", [nombre, "el Open House de Bella Vittoria", r["HORARIO"]]) or wati_send_text(r["TELEFONO"], txt, copiar=False)
        if ok:
            enviados += 1
            try:
                sh.update_cell(i, COLS_OH.index("RECORDATORIOS") + 1, (r["RECORDATORIOS"] + " " + tipo).strip())
            except Exception:
                pass
    print(f"[OPEN HOUSE] Recordatorios {tipo}: {enviados}", flush=True)
    return enviados


def _loop_oh():
    while True:
        try:
            if hora_gdl()[:10] <= OH_FECHA:
                oh_recordatorios()
        except Exception as e:
            print(f"[OPEN HOUSE] Error en recordatorios: {e}", flush=True)
        time.sleep(900)


threading.Thread(target=_loop_oh, daemon=True).start()


# ------------------------------------------------------------------
# LEAD INICIAL: en el PRIMER mensaje de un contacto nuevo se crea su expediente
# con el asesor que corresponde y se le avisa de inmediato qué busca el cliente.
# MAX sigue calificando; el asesor ya lo tiene desde el minuto uno.
# ------------------------------------------------------------------
AVISO_INICIAL = {}  # phone -> ts del aviso
_RE_PROPIETARIO = re.compile(r"^\s*valor\b|cu[aá]nto vale (mi|tu)|(quiero|queremos|deseo|necesito|me interesa|busco|ayuda(rme)? a|pienso|quisiera) (poner en )?(vender|rentar|arrendar|publicar)( la| el)? (mi|nuestra|una|la|el)? ?(casa|depa|departamento|terreno|propiedad|local|inmueble)|(vendo|rento) (mi|una) (casa|depa|departamento|terreno|propiedad|local)", re.I)


def _interes_inicial(texto):
    """(qué busca, propiedades, operación, nombre de campaña) a partir del primer mensaje."""
    t = texto or ""
    if _RE_PROPIETARIO.search(t):
        op = "renta" if re.search(r"rent|arrend", t, re.I) else "venta"
        return (f"PROPIETARIO · quiere {'rentar' if op == 'renta' else 'vender'} su propiedad (captación de exclusiva)", [], f"captación ({op})", "")
    try:
        nombre_c, camp = detectar_campana(t)
    except Exception:
        nombre_c, camp = "", None
    if camp:
        clave = next((k.upper() for k in camp.get("claves", []) if k.lower().startswith("eb-")), "")
        m = re.search(r"https://www\.aciertamax\.com/property/\S+", camp.get("cuerpo", ""))
        cap = camp.get("caption", "")
        titulo = cap.split("\n")[0].strip()
        op = "renta" if "RENTA" in cap and "VENTA" not in cap else "venta"
        return (f"{titulo} ({clave})" if clave else titulo, [{"titulo": titulo, "codigo_eb": clave, "liga": m.group(0).rstrip('.,)') if m else ""}], op, nombre_c)
    m = re.search(r"\b(?:EB|NJ)-[A-Z0-9]{4,10}\b", t.upper())
    if m:
        code = m.group(0)
        prop = next((p for p in INVENTARIO_ZMG if code.lower() in (p.get("codigo_eb") or "").lower() or code.lower() in (p.get("Liga") or "").lower()), None)
        if prop:
            try:
                precio = f"${int(float(prop.get('Precio') or 0)):,}"
            except Exception:
                precio = str(prop.get("Precio", ""))
            op = (prop.get("Operación") or "").lower()
            tit = prop.get("Título/Colonia") or "Propiedad"
            return (f"Ficha {code}: {tit} · {precio} · {prop.get('Municipio', '')}", [{"titulo": tit, "codigo_eb": code, "liga": prop.get("Liga", "")}], op, "")
        return (f"Ficha {code} (vista en {'inmobiliaria.pro' if code.startswith('NJ-') else 'acierta.pro'})", [{"titulo": "Propiedad " + code, "codigo_eb": code, "liga": ""}], "", "")
    if re.search(r"\brent", t, re.I):
        return ("Información general · busca rentar", [], "renta", "")
    if re.search(r"\bcompr|\bventa\b|cr[eé]dito|infonavit", t, re.I):
        return ("Información general · busca comprar", [], "venta", "")
    return ("Información general (aún sin propiedad específica)", [], "", "")


def _aviso_inicial(phone, texto):
    try:
        t10 = _ultimos10(phone)
        if t10 in {_ultimos10(v["phone"]) for v in VENDEDORES} or t10 == _ultimos10(JAVIER_PHONE or ""):
            return
        busca, props, op, camp = _interes_inicial(texto)
        try:
            m = memoria_leer(phone) or {}
        except Exception:
            m = {}
        if m.get("ORIGEN"):
            busca += f" · llegó desde {m['ORIGEN']}"
        busca += f"\n💬 Primer mensaje: «{(texto or '').strip()[:220]}»"
        preferido = os.environ.get(f"ASESOR_{camp.upper()}", "").strip() or None if camp else None
        r = crm_crear_registro(phone, m.get("NOMBRE") or "Cliente nuevo de WhatsApp", props, operacion=op,
                               vendedor_preferido=preferido, busca=busca)
        print(f"[LEAD-INICIAL] {phone} → {r}", flush=True)
    except Exception as e:
        print(f"[LEAD-INICIAL] Error con {phone}: {e}", flush=True)
        try:
            notificar_interno(JAVIER_PHONE, f"🟢 LEAD INICIAL (sin expediente automático): {phone}\n«{(texto or '')[:200]}»",
                              resumen_para_plantilla=f"Lead inicial: {phone} | {(texto or '')[:60]}")
        except Exception:
            pass


# ------------------------------------------------------------------
# PRUEBA DE AVISOS A ASESORES (una sola vez): Claude, en representación de MAX,
# escribe a cada asesor y a Betty; registra el envío y su confirmación.
# ------------------------------------------------------------------
PRUEBA_ID = "prueba-asesores-2026-10-12b"
HOJA_SISTEMA = "Sistema MAX"
COLS_SISTEMA = ["CLAVE", "FECHA", "PERSONA", "TELEFONO", "ENVIO", "CONFIRMO", "RESPUESTA"]
_PRUEBA_PEND = {}   # tel10 -> {"nombre":..., "fila":...}


def _sistema_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, HOJA_SISTEMA, COLS_SISTEMA) if libro else None


def _prueba_destinatarios():
    gente = [(v["nombre"], v["phone"]) for v in VENDEDORES]
    credito = os.environ.get("CREDITO_PHONE", "").strip() or BETTY_PHONE
    if credito and _ultimos10(credito) not in {_ultimos10(p) for _, p in gente}:
        gente.append(("Betty", credito))
    return gente


def prueba_asesores():
    try:
        sh = _sistema_hoja()
        if not sh:
            return
        filas = sh.get_all_values()[1:]
        if any(f and f[0] == PRUEBA_ID for f in filas):
            for i, f in enumerate(filas, start=2):   # recupera pendientes tras un reinicio
                if f and f[0] == PRUEBA_ID and len(f) > 5 and f[5] != "Sí":
                    _PRUEBA_PEND[_ultimos10(f[3])] = {"nombre": f[2], "fila": i, "enviado": f[4] != "NO SE PUDO"}
            print(f"[PRUEBA] Ya enviada; pendientes de confirmar: {len(_PRUEBA_PEND)}", flush=True)
            return
        resumen = []
        for nombre, tel in _prueba_destinatarios():
            ok, via = _prueba_enviar_uno(nombre, tel)
            sh.append_row([PRUEBA_ID, hora_gdl()[:16], nombre, _ultimos10(tel), (via if ok else "NO SE PUDO"), "", ""])
            _PRUEBA_PEND[_ultimos10(tel)] = {"nombre": nombre, "fila": len(sh.get_all_values()), "enviado": ok}
            resumen.append(f"{'✅' if ok else '❌'} {nombre} ({_ultimos10(tel)}){' por plantilla' if ok and via == 'plantilla' else ''}")
        notificar_interno(JAVIER_PHONE, "🧪 Prueba de avisos a asesores enviada:\n" + "\n".join(resumen) +
                          "\n\n❌ = WhatsApp no dejó entregarlo (no ha escrito al número en 24 h y la plantilla no está aprobada). "
                          "Pídele que escriba 'hola' al 33 3377 7337 y le llega en ese momento. Escribe PRUEBA ASESORES para reenviar.",
                          resumen_para_plantilla="Prueba de avisos a asesores enviada")
        print("[PRUEBA] " + " | ".join(resumen), flush=True)
    except Exception as e:
        print(f"[PRUEBA] Error: {e}", flush=True)


def _prueba_enviar_uno(nombre, tel):
            primero = nombre.split()[0]
            txt = (f"Hola {primero} 👋 Soy *Claude*, la inteligencia artificial que trabaja en representación de *MAX* "
                   "en la operación del CRM de *acierta.pro*.\n\n"
                   "Desde hoy arranca la publicidad pagada y por aquí te llegarán al instante los avisos de clientes nuevos "
                   "(🟢 *LEAD INICIAL*) para que los contactes rápido.\n\n"
                   "Estoy probando que los avisos te lleguen bien. 👉 *¿Me confirmas respondiendo a este mensaje?* "
                   "Basta con un \"sí, llegó\". ¡Gracias!\n— Claude, en representación de MAX · Acierta Max")
            ok = wati_send_text(tel, txt, copiar=False)
            via = "texto"
            if not ok:
                ok = wati_send_template_message(_normalizar_phone_wati(tel), "notificacion_lead",
                                                [f"Prueba del CRM de acierta.pro para {primero}: Claude, en representación de MAX, confirma que te llegan los avisos. Responde 'sí, llegó' a este mensaje."])
                via = "plantilla"
            print(f"[PRUEBA] {nombre} {_ultimos10(tel)} → {'enviado por ' + via if ok else 'NO SE PUDO (sin ventana de 24 h ni plantilla aprobada)'}", flush=True)
            return ok, via


def _prueba_respuesta(phone, text):
    """Si un asesor contesta la prueba: le agradece, lo marca y avisa a Javier. True si atendió el mensaje."""
    t10 = _ultimos10(phone)
    if re.fullmatch(r"\s*prueba\s+asesores\s*", text or "", re.I) and t10 == _ultimos10(JAVIER_PHONE or ""):
        if not _PRUEBA_PEND:
            wati_send_text(phone, "Todos los asesores ya confirmaron la prueba de avisos. ✅", copiar=False)
            return True
        res = []
        for tel10, p in list(_PRUEBA_PEND.items()):
            ok, via = _prueba_enviar_uno(p["nombre"], tel10)
            p["enviado"] = p.get("enviado") or ok
            res.append(f"{'✅' if ok else '❌'} {p['nombre']}{' (plantilla)' if ok and via == 'plantilla' else ''}")
        wati_send_text(phone, "🧪 Reenvié la prueba a quienes no han confirmado:\n" + "\n".join(res), copiar=False)
        return True
    pend = _PRUEBA_PEND.get(t10)
    if not pend or len((text or "").strip()) > 80:
        return False
    if not pend.get("enviado"):
        # No le había llegado: ahora que escribió, su ventana de 24 h está abierta; se la mandamos
        ok, _ = _prueba_enviar_uno(pend["nombre"], t10)
        pend["enviado"] = ok
        if ok:
            try:
                _sistema_hoja().update_cell(pend["fila"], COLS_SISTEMA.index("ENVIO") + 1, "texto (al escribir)")
            except Exception:
                pass
        return ok
    _PRUEBA_PEND.pop(t10, None)
    try:
        sh = _sistema_hoja()
        sh.update_cell(pend["fila"], COLS_SISTEMA.index("CONFIRMO") + 1, "Sí")
        sh.update_cell(pend["fila"], COLS_SISTEMA.index("RESPUESTA") + 1, f"{hora_gdl()[:16]} · {text.strip()[:60]}")
    except Exception as e:
        print(f"[PRUEBA] No pude marcar la confirmación: {e}", flush=True)
    wati_send_text(phone, f"¡Gracias, {pend['nombre'].split()[0]}! ✅ Confirmado: los avisos te llegan bien. "
                          "Cuando veas un 🟢 LEAD INICIAL, salúdalo lo antes posible: el primer contacto rápido es el que cierra. 💪", copiar=False)
    faltan = ", ".join(p["nombre"].split()[0] for p in _PRUEBA_PEND.values()) or "nadie, ¡todos confirmaron!"
    notificar_interno(JAVIER_PHONE, f"✅ {pend['nombre']} confirmó la prueba de avisos («{text.strip()[:40]}»).\nFaltan: {faltan}",
                      resumen_para_plantilla=f"{pend['nombre']} confirmó la prueba de avisos")
    return True


threading.Thread(target=lambda: (time.sleep(45), prueba_asesores()), daemon=True).start()


# ------------------------------------------------------------------
# Copia única y cifrada de la llave de Google (cuenta de servicio) a los secretos de
# GitHub de los sitios, para que sus actualizaciones automáticas lean Drive.
# Se activa solo si existen GH_SECRETS_TOKEN y GH_SECRETS_REPOS; la llave nunca se imprime.
# ------------------------------------------------------------------
def _copiar_llave_a_github():
    tok = os.environ.get("GH_SECRETS_TOKEN", "").strip()
    repos = [r.strip() for r in os.environ.get("GH_SECRETS_REPOS", "").split(",") if r.strip()]
    if not tok or not repos or not GOOGLE_CREDS_JSON:
        return
    import base64
    try:
        from nacl import encoding, public
    except Exception as e:
        print(f"[LLAVE-GITHUB] Falta pynacl: {e}", flush=True)
        return
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    for repo in repos:
        try:
            k = requests.get(f"https://api.github.com/repos/{repo}/actions/secrets/public-key", headers=h, timeout=20).json()
            caja = public.SealedBox(public.PublicKey(k["key"].encode(), encoding.Base64Encoder()))
            cifrado = base64.b64encode(caja.encrypt(GOOGLE_CREDS_JSON.encode())).decode()
            r = requests.put(f"https://api.github.com/repos/{repo}/actions/secrets/GOOGLE_CREDENTIALS", headers=h,
                             json={"encrypted_value": cifrado, "key_id": k["key_id"]}, timeout=20)
            print(f"[LLAVE-GITHUB] {repo}: HTTP {r.status_code} ({'guardada' if r.status_code in (201, 204) else 'ERROR'})", flush=True)
        except Exception as e:
            print(f"[LLAVE-GITHUB] {repo}: error {type(e).__name__}", flush=True)


threading.Thread(target=lambda: (time.sleep(20), _copiar_llave_a_github()), daemon=True).start()


@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json(silent=True) or {}
    _msg_id = data.get("id") or data.get("whatsappMessageId")
    if _msg_id and _es_mensaje_duplicado(_msg_id):
        print(f"[MAX] Mensaje duplicado ignorado (reintento de webhook): {_msg_id}", flush=True)
        return jsonify(ok=True, duplicado=True)
    # Nombre de perfil de WhatsApp que manda Wati (puede ser nombre real o
    # nombre generico de negocio/rol) -- se usa mas abajo como PISTA para
    # agent_reply, nunca como verdad absoluta.
    sender_name = (data.get("senderName") or "").strip()
    # Si un HUMANO (tú o tu equipo) escribió directo desde Wati, MAX debe
    # enterarse y quedarse en silencio un rato para ese cliente — para no
    # pisar una conversación que ya está siendo atendida en persona.
    if data.get("owner") is True:
        phone_humano = data.get("waId") or ""
        # DIAGNÓSTICO: aquí es donde de verdad hacía falta — ver qué manda
        # Wati cuando Javier interviene (asigna chat + responde), no solo
        # cuando el cliente escribe. Esto explica por qué el silencio de
        # ayer no se activó con este método de intervención.
        print(f"[MAX-DIAGNOSTICO-HUMANO] Evento owner=true completo: {json.dumps(data, ensure_ascii=False)[:1500]}", flush=True)
        if phone_humano:
            HUMANO_ACTIVO[phone_humano] = time.time()
            with CONV_LOCK:
                pendientes_descartados = PENDING.pop(phone_humano, [])
            if pendientes_descartados:
                print(f"[MAX] Se descartaron {len(pendientes_descartados)} mensaje(s) en cola "
                      f"de {phone_humano} por intervención humana.", flush=True)
            print(f"[MAX] Intervención humana detectada con {phone_humano} — "
                  f"pausando respuestas automáticas {COOLDOWN_HUMANO//60} min.", flush=True)
        return jsonify(ok=True)
    phone = data.get("waId") or ""
    text = (data.get("text") or "").strip()
    if not text:   # respuesta con botón de plantilla ("Quiero visitar", "BAJA")
        for _k in ("buttonReply", "interactiveButtonReply", "listReply"):
            _b = data.get(_k) or {}
            _bt = (_b.get("text") or _b.get("title") or _b.get("payload") or "") if isinstance(_b, dict) else ""
            if _bt:
                text = str(_bt).strip()
                if text.lower().startswith("quiero visitar"):
                    text = "BELLAVITTORIA · Quiero visitar el Open House del sábado 31"
                break
    if not phone:
        return jsonify(ok=True)
    if text and _camino_verificacion_entrante(phone, text):
        return jsonify(ok=True, verificacion=True)
    if text and _pulso_entrante(phone, text, data.get("senderName") or ""):
        return jsonify(ok=True, pulso=True)
    if text:
        try:
            if _prueba_respuesta(phone, text):
                return jsonify(ok=True, ruta="prueba_asesores")
            if _corredor_entrante(phone, text):
                return jsonify(ok=True, ruta="corredor")
            if _oh_entrante(phone, text):
                return jsonify(ok=True, ruta="open_house")
        except Exception as e:
            print(f"[CORREDOR] Error: {e}", flush=True)
        _origen_detectar(phone, text)
        _contenido_detectar(phone, text)
        try:
            if _posventa_comando_asesor(phone, text):
                return jsonify(ok=True, ruta="posventa_alta")
        except Exception as e:
            print(f"[POSVENTA] Error en alta: {e}", flush=True)
    try:
        if _posventa_entrante(phone, text, data):
            return jsonify(ok=True, ruta="posventa")
    except Exception as e:
        print(f"[POSVENTA] Error: {e}", flush=True)
    if not text:
        tipo_msg = (data.get("type") or "").lower()
        print(f"[MAX-DIAGNOSTICO-MEDIA] Mensaje sin texto de {phone}, "
              f"type={tipo_msg!r}, claves={list(data.keys())}", flush=True)
        # Antes de rendirnos: puede ser un REPLY a un anuncio anterior, donde
        # Wati manda el código EB citado en algún campo distinto a 'text'
        # (nombre variable, no documentado con certeza). Buscamos en TODO
        # el payload en vez de adivinar el nombre exacto del campo.
        _eb_en_payload = _buscar_eb_en_payload(data)
        if _eb_en_payload:
            print(f"[MAX] Código EB encontrado fuera de 'text' (probable mensaje "
                  f"citado/reply a un anuncio): {_eb_en_payload} — de {phone}", flush=True)
            text = _eb_en_payload
        else:
            # Si parece ser una imagen/audio/video/documento real (no un evento
            # de estado/entrega), NO respondas con un mensaje fijo que ignora
            # el contexto -- puede ser justo la identificación que pediste
            # para agendar una visita. Deja que el modelo decida, con una
            # nota describiendo qué llegó (no puedes ver el contenido real
            # de la imagen, pero el modelo sí sabe si la estaba esperando).
            if tipo_msg == "location":
                # Puede venir en varias formas segun el proveedor -- se
                # busca de forma defensiva en vez de asumir un solo campo.
                loc = data.get("location") or {}
                lat = data.get("latitude") or loc.get("latitude")
                lon = data.get("longitude") or loc.get("longitude")
                _tel_vendedores_loc = {_normalizar_phone_wati(v["phone"]) for v in VENDEDORES}
                if _normalizar_phone_wati(phone) in _tel_vendedores_loc and lat and lon:
                    registrada = False
                    try:
                        registrada = crm_registrar_ubicacion(phone, lat, lon)
                    except Exception as e:
                        print(f"[MAX-SEGURIDAD] Error registrando ubicación de {phone}: {e}", flush=True)
                    if registrada:
                        wati_send_text(phone, "📍 Ubicación recibida, todo en orden ✅")
                    else:
                        print(f"[MAX-SEGURIDAD] Ubicación de {phone} sin visita activa registrada -- ignorada", flush=True)
                return jsonify(ok=True)
            if tipo_msg in ("image", "photo"):
                # Se guarda en Drive de una vez (probablemente sea la
                # identificación pedida). Como el folio del CRM AIDA puede
                # no existir todavía en este punto, se guarda temporal y
                # crm_crear_registro la reubica a la carpeta definitiva.
                _filename_media = data.get("fileName") or data.get("filename") or data.get("data")
                if _filename_media:
                    try:
                        _res_doc = guardar_documento_cliente(
                            phone, _filename_media,
                            f"identificacion_{hora_gdl().replace(':','-').replace(' ','_')}.jpg")
                        memoria_guardar(phone, ULTIMO_DOCUMENTO_URL=_res_doc["file_url"])
                        print(f"[MAX-EXPEDIENTE] Documento de {phone} guardado: {_res_doc['file_url']}", flush=True)
                    except Exception as e:
                        print(f"[MAX-EXPEDIENTE] Error guardando documento de {phone}: {e}", flush=True)
                text = ("[El cliente envió una foto/imagen aquí en el chat. No puedes ver "
                        "su contenido, pero el sistema ya la guardó en su expediente digital. "
                        "Si en tu mensaje anterior le pediste su identificación "
                        "oficial para agendar una visita, trata esta imagen como recibida y "
                        "continúa el proceso (llama iniciar_recorrido_crm si ya tienes nombre "
                        "+ los números de propiedad). Si no le habías pedido nada, pregúntale "
                        "con amabilidad qué es o para qué te la comparte.]")
            elif tipo_msg == "document":
                # Probablemente sea el PDF de su Buró de Crédito (el
                # cliente lo baja él mismo de burodecredito.com.mx) u
                # otro documento -- se guarda en su expediente igual que
                # la identificación, pero sin que MAX interprete su
                # contenido ni dé un veredicto sobre el historial.
                _filename_doc = data.get("fileName") or data.get("filename") or data.get("data")
                if _filename_doc:
                    try:
                        _res_doc2 = guardar_documento_cliente(
                            phone, _filename_doc,
                            f"documento_{hora_gdl().replace(':','-').replace(' ','_')}.pdf",
                            mimetype="application/pdf")
                        memoria_guardar(phone, ULTIMO_DOCUMENTO_URL=_res_doc2["file_url"])
                        print(f"[MAX-EXPEDIENTE] Documento (PDF) de {phone} guardado: {_res_doc2['file_url']}", flush=True)
                    except Exception as e:
                        print(f"[MAX-EXPEDIENTE] Error guardando documento (PDF) de {phone}: {e}", flush=True)
                text = ("[El cliente envió un documento (probablemente PDF) aquí en el chat. "
                        "No puedes ver su contenido, pero el sistema ya lo guardó en su expediente "
                        "digital. Si le pediste su Buró de Crédito o algún otro documento, agradécele "
                        "y dile que quedó guardado para que el asesor/Betty lo revisen -- NUNCA des "
                        "un veredicto sobre su historial crediticio, tú no puedes leerlo. Si no le "
                        "habías pedido nada, pregúntale con amabilidad qué es.]")
            elif tipo_msg in ("video", "audio", "sticker"):
                wati_send_text(phone,
                    "¡Hola! 👋 Veo que me compartiste algo, pero hoy no "
                    "puedo leerlo directamente 🙏. ¿Me escribes el nombre de la propiedad, "
                    "el código que empieza con EB-, o la liga del anuncio que viste? "
                    "Así te ayudo al instante con la ficha oficial.")
                return jsonify(ok=True)
            else:
                return jsonify(ok=True)
    # DIAGNÓSTICO TEMPORAL: ver qué campos manda Wati en el payload real,
    # para saber si trae source_url/source_id (el origen del anuncio de
    # Instagram) que hoy no estamos usando. Quitar una vez confirmado.
    print(f"[MAX-DIAGNOSTICO] Claves del payload de {phone}: {list(data.keys())}", flush=True)
    if any(k for k in data.keys() if "source" in k.lower()):
        print(f"[MAX-DIAGNOSTICO] Campos de origen encontrados: "
              f"{ {k: v for k, v in data.items() if 'source' in k.lower()} }", flush=True)

    # FAST-PATH ACIERTA VERIFICA: si el mensaje es exactamente (o casi
    # exactamente) la palabra "VERIFICA" -- el CTA de la campaña de
    # octubre le pide al cliente escribir justo eso -- se responde
    # directo, sin pasar por el modelo. Se exige que sea la palabra sola
    # (o con algo de saludo alrededor, máximo 3 palabras) para no
    # disparar con frases normales como "¿me puedes verificar si...".
    _texto_normalizado = re.sub(r"[^\wáéíóúñ]", " ", (text or "")).strip().lower()
    _palabras_verifica = _texto_normalizado.split()
    if (len(_palabras_verifica) <= 3 and "verifica" in _palabras_verifica):
        print(f"[MAX-VERIFICA] Palabra clave detectada de {phone}", flush=True)
        wati_send_text(phone,
            "¡Hola! 👋 Gracias por tu interés en *ACIERTA VERIFICA* — revisión física básica "
            "y análisis documental preventivo antes de comprar, rentar o entregar una propiedad. "
            "\"Antes de firmar, verifica.\" 🔍")
        wati_send_text(phone, "1️⃣ ¿Cuál es tu nombre?")
        try:
            memoria_guardar(phone, VERIFICA_PREGUNTA_ACTUAL="1")
        except Exception:
            pass
        return jsonify(ok=True, ruta="acierta_verifica")

    _verifica_pregunta = memoria_leer(phone).get("VERIFICA_PREGUNTA_ACTUAL", "")
    if _verifica_pregunta == "1":
        memoria_guardar(phone, VERIFICA_NOMBRE=text.strip())
        wati_send_text(phone, "2️⃣ ¿Cuál es la dirección o zona de la propiedad a revisar?")
        memoria_guardar(phone, VERIFICA_PREGUNTA_ACTUAL="2")
        return jsonify(ok=True, ruta="acierta_verifica_p1")

    if _verifica_pregunta == "2":
        _m_verifica = memoria_leer(phone)
        _nombre_v = _m_verifica.get("VERIFICA_NOMBRE", "")
        _zona_v = text.strip()
        memoria_guardar(phone, VERIFICA_ZONA=_zona_v, VERIFICA_PREGUNTA_ACTUAL="")
        wati_send_text(phone,
            "¡Gracias! 🙌 Un coordinador te contacta en breve para cotizar según los m² a "
            "revisar (desde $45/m², mínimo $3,500 MXN en la ZMG) y agendar tu visita.")
        # VERIFICA es solo a Javier -- NO entra a la rotación de vendedores
        # de bienes raíces (a diferencia de los leads normales de Acierta Max).
        if JAVIER_PERSONAL:
            notificar_interno(
                JAVIER_PERSONAL,
                f"🔍 NUEVO CONTACTO ACIERTA VERIFICA\n\n"
                f"Nombre: {_nombre_v}\nTeléfono: {phone}\nZona/dirección: {_zona_v}",
                resumen_para_plantilla=(f"VERIFICA: {_nombre_v} | Tel: {phone} | "
                    f"Zona: {_zona_v}"),
                template_name="notificacion_lead")
        return jsonify(ok=True, ruta="acierta_verifica_datos")

    # FAST-PATH LIBROS IKONO (FIL 2026): quien pregunta por los libros recibe de inmediato las
    # ligas de compra en Amazon de los 4 libros, y Javier recibe aviso. Una vez al día por cliente;
    # después, MAX sigue la plática normal.
    _t_libros = (text or "").lower()
    _pide_libros = (re.search(r"[uú]ltimo\s+jefe|ejecutivo\s+aumentado|integrador\s+de\s+(ia|inteligencia)|colecci[oó]n\s+ikono", _t_libros)
                    or (re.search(r"\blibros?\b", _t_libros) and (re.search(r"ikono|javier|fil\b|pedido|comprar|precio", _t_libros)
                                                                  or len(_palabras_verifica) <= 4)))
    _m_lib = memoria_leer(phone) if _pide_libros else {}
    if (_pide_libros and _m_lib.get("IKONO_LIBROS_ENVIADO", "") != hora_gdl()[:10]
            and not _m_lib.get("IKONO_PREGUNTA_ACTUAL")):
        print(f"[MAX-IKONO] Pide libros: {phone} — {text[:80]!r}", flush=True)
        _msg_libros = (
            "📚 ¡Gracias por tu interés en la *Colección IKONO* de Javier Mendoza Salinas! Aquí puedes comprarlos en Amazon:\n\n"
            "*1. El último jefe* — Guía de Alta Dirección para la era de la Inteligencia Artificial\n"
            "📕 Pasta blanda: https://www.amazon.com.mx/dp/B0HKXCFMRH\n"
            "📱 Kindle: https://www.amazon.com.mx/dp/B0HKVMJHPG\n"
            "📘 Pasta dura: https://www.amazon.com.mx/dp/B0HKY3ZYHW\n\n"
            "*2. Diagnóstico Ejecutivo Aumentado*\n"
            "📕 Pasta blanda: https://www.amazon.com.mx/dp/B0HLS5V7HX\n"
            "📱 Kindle: https://www.amazon.com.mx/dp/B0HLPW4JBK\n"
            "📘 Pasta dura: https://www.amazon.com.mx/dp/B0HLSJSSKC\n\n"
            "*3. Coaching Ejecutivo Aumentado*\n"
            "📕 Pasta blanda: https://www.amazon.com.mx/dp/B0HKYQNVYN\n"
            "📱 Kindle: https://www.amazon.com.mx/dp/B0HKYJDDSP\n"
            "📘 Pasta dura: https://www.amazon.com.mx/dp/B0HKYXHQW1\n\n"
            "*4. Integrador de IA. El nuevo oficio*\n"
            "📕 Pasta blanda: https://www.amazon.com.mx/dp/B0HLSG35BW\n"
            "📱 Kindle: https://www.amazon.com.mx/dp/B0HLR91J7B\n"
            "📘 Pasta dura: https://www.amazon.com.mx/dp/B0HLSR2NH2\n\n"
            "🌐 Todo sobre el método IKONO: https://www.ikono.pro")
        wati_send_text(phone, _msg_libros)
        _seg_libros = ("¿Te interesa alguno en especial? Y si quieres platicar con Javier sobre IKONO para tu empresa "
                       "(coaching, consultoría o conferencias), escríbeme *IKONO* y te agendo una llamada 🙌")
        wati_send_text(phone, _seg_libros)
        try:
            memoria_guardar(phone, IKONO_LIBROS_ENVIADO=hora_gdl()[:10])
            append_history(phone, "user", text)
            append_history(phone, "assistant", "[Envié las ligas de Amazon de los 4 libros de la Colección IKONO] " + _seg_libros)
        except Exception:
            pass
        try:
            if JAVIER_PERSONAL:
                _nom_l = memoria_leer(phone).get("NOMBRE", "") or (data.get("senderName") or "")
                notificar_interno(JAVIER_PERSONAL,
                    f"📚 LIBROS IKONO — alguien pidió los libros\n\nNombre: {_nom_l or 'sin nombre'}\nTeléfono: {phone}\n"
                    f"Mensaje: {text[:300]}\n\nMAX ya le envió las ligas de Amazon de los 4 libros.",
                    resumen_para_plantilla=f"LIBROS IKONO: {_nom_l} | Tel: {phone} | {text[:120]}",
                    template_name="notificacion_lead")
        except Exception as _e_lib:
            print(f"[MAX-IKONO] No se pudo avisar a Javier de libros: {_e_lib}", flush=True)
        return jsonify(ok=True, ruta="ikono_libros")

    # FAST-PATH IKONO ALTA DIRECCIÓN: mismo mecanismo que VERIFICA --
    # palabra clave sola (o casi sola) en el mensaje. Arranca un
    # cuestionario de 4 preguntas, una por turno, guardado en memoria.
    if ((len(_palabras_verifica) <= 3 and "ikono" in _texto_normalizado.split()) or re.search(r"ikono\s*\.?\s*pro", text or "", re.I)):
        print(f"[MAX-IKONO] Palabra clave detectada de {phone}", flush=True)
        wati_send_text(phone,
            "¡Hola! 👋 Gracias por tu interés en *IKONO Alta Dirección* — coaching, "
            "consultoría, mentoría y conferencias para alta dirección. "
            "Antes de agendar tu llamada con Javier Mendoza, te hago 4 preguntas rápidas 📋")
        wati_send_text(phone, "1️⃣ ¿Cuál es tu nombre completo?")
        try:
            memoria_guardar(phone, IKONO_PREGUNTA_ACTUAL="1")
        except Exception:
            pass
        return jsonify(ok=True, ruta="ikono_inicio")

    _ikono_pregunta = memoria_leer(phone).get("IKONO_PREGUNTA_ACTUAL", "")
    if _ikono_pregunta == "1":
        memoria_guardar(phone, IKONO_NOMBRE=text.strip())
        wati_send_text(phone,
            f"2️⃣ Para confirmar, ¿tu teléfono de contacto es este mismo ({phone}), "
            f"o prefieres que usemos otro?")
        memoria_guardar(phone, IKONO_PREGUNTA_ACTUAL="2")
        return jsonify(ok=True, ruta="ikono_p1")

    if _ikono_pregunta == "2":
        _tel_confirmado = phone if re.search(r"mismo|si|s[ií]|este", text.lower()) and not re.search(r"\d{7,}", text) else re.sub(r"[^\d]", "", text) or phone
        memoria_guardar(phone, IKONO_TELEFONO=_tel_confirmado)
        wati_send_text(phone, "3️⃣ ¿De qué industria o tipo de negocio eres?")
        memoria_guardar(phone, IKONO_PREGUNTA_ACTUAL="3")
        return jsonify(ok=True, ruta="ikono_p2")

    if _ikono_pregunta == "3":
        memoria_guardar(phone, IKONO_INDUSTRIA=text.strip())
        wati_send_text(phone,
            "4️⃣ Por último, cuéntame brevemente: ¿cuál es la situación actual por la que "
            "quieres contactar a IKONO Alta Dirección?")
        memoria_guardar(phone, IKONO_PREGUNTA_ACTUAL="4")
        return jsonify(ok=True, ruta="ikono_p3")

    if _ikono_pregunta == "4":
        m_ikono = memoria_leer(phone)
        _nombre = m_ikono.get("IKONO_NOMBRE", "")
        _tel = m_ikono.get("IKONO_TELEFONO", phone)
        _industria = m_ikono.get("IKONO_INDUSTRIA", "")
        _situacion = text.strip()
        memoria_guardar(phone, IKONO_SITUACION=_situacion, IKONO_PREGUNTA_ACTUAL="",
                        IKONO_CLIENTE="Si")
        wati_send_text(phone,
            f"¡Gracias, {_nombre.split()[0] if _nombre else ''}! 🙌 Estoy agendando tu llamada "
            f"de 20 minutos con Javier -- te confirmo el horario en un momento.")

        def _finalizar_ikono(_phone=phone, _nombre=_nombre, _tel=_tel,
                             _industria=_industria, _situacion=_situacion):
            fecha_texto, agendado, link_o_error = _proximo_slot_ikono_y_agenda(_nombre, _tel, _situacion)
            if agendado:
                wati_send_text(_phone,
                    f"📅 ¡Listo! Tu llamada con Javier Mendoza quedó agendada para el "
                    f"*{fecha_texto}* (hora Guadalajara). Te esperamos 🙌")
            else:
                wati_send_text(_phone,
                    "Ya tenemos tus datos -- Javier te confirma personalmente el horario "
                    "de tu llamada en breve. 🙌")
            resumen_investigacion = investigar_prospecto_ikono(_nombre, _industria, _tel)
            notificar_interno(
                JAVIER_PERSONAL,
                f"🎯 NUEVO PROSPECTO IKONO ALTA DIRECCIÓN\n\n"
                f"Nombre: {_nombre}\nTeléfono: {_tel}\nIndustria: {_industria}\n"
                f"Situación: {_situacion}\n\n"
                f"📅 Llamada: {fecha_texto if agendado else 'PENDIENTE DE AGENDAR - ' + str(link_o_error)}\n\n"
                f"🔎 Investigación:\n{resumen_investigacion}",
                resumen_para_plantilla=(f"IKONO: {_nombre} | Tel: {_tel} | "
                    f"Industria: {_industria} | Llamada: {fecha_texto if agendado else 'pendiente'}"),
                template_name="notificacion_lead")

        threading.Thread(target=_finalizar_ikono, daemon=True).start()
        return jsonify(ok=True, ruta="ikono_completo")

    # CUALQUIER MENSAJE POSTERIOR de un cliente ya marcado como de IKONO
    # (cuestionario ya completado) se queda en modo IKONO para siempre --
    # NUNCA debe caer en el flujo general de bienes raíces. Esto corrigió
    # un bug real: un cliente de IKONO preguntó "¿puedo cambiar la hora?"
    # y MAX lo confundió con un cliente viejo de Acierta Max (hasta le
    # llamó por otro nombre y le mandó un link de Calendly ajeno al tema).
    if memoria_leer(phone).get("IKONO_CLIENTE") == "Si":
        print(f"[MAX-IKONO] Mensaje de seguimiento de cliente IKONO {phone}: {text}", flush=True)
        _nombre_ikono = memoria_leer(phone).get("IKONO_NOMBRE", "")
        wati_send_text(phone,
            f"Gracias{', ' + _nombre_ikono.split()[0] if _nombre_ikono else ''} 🙌 Ya le "
            f"avisé directamente a Javier sobre tu mensaje -- te confirma él mismo en breve.")
        notificar_interno(
            JAVIER_PERSONAL,
            f"🎯 SEGUIMIENTO IKONO — {_nombre_ikono or phone} ({phone}) escribió:\n\"{text}\"\n\n"
            f"Revisa/ajusta directamente en tu Google Calendar si es sobre la cita.",
            resumen_para_plantilla=(f"Seguimiento IKONO: {_nombre_ikono or phone} | "
                f"Mensaje: {text[:150]}"),
            template_name="seguimiento_lead")
        return jsonify(ok=True, ruta="ikono_seguimiento")

    # ENRUTAMIENTO AL CRM AIDA: si quien escribe es uno de los vendedores
    # Y tiene un expediente activo esperando su respuesta, esto NO pasa
    # por la conversación normal de MAX con clientes -- se procesa con un
    # parser determinístico aparte (crm_procesar_respuesta_vendedor),
    # porque mover el pipeline de ventas real no debe depender de que un
    # LLM interprete bien un "sí"/"no" suelto.
    try:
        if text and _ultimos10(phone) not in {_ultimos10(v["phone"]) for v in VENDEDORES} and _originador_responde(phone, text):
            return jsonify(ok=True, ruta="originador")
    except Exception as e:
        print(f"[MAX-ORIGCONS] Error atendiendo al originador: {e}", flush=True)
    _tel_vendedores = {_ultimos10(v["phone"]) for v in VENDEDORES}
    try:
        _tel_vendedores |= set(_coaches_activos().keys())   # coaches dados de alta en acierta.pro
    except Exception:
        pass
    if _ultimos10(phone) in _tel_vendedores:
        try:
            _nom_coach = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == _ultimos10(phone)), "")
            if _ultimos10(phone) in _TEL_TERRITORIALES and _bienvenida_completa(phone):
                return jsonify(ok=True, ruta="bienvenida_coach")
            # Reparto tipo Uber: «SÍ» / «NO» a una oferta de cliente abierta (cascada_coaches.py)
            if text and "_cascada" in globals() and _cascada.respuesta_coach(phone, text):
                return jsonify(ok=True, ruta="cascada_coach")
            if text:
                threading.Thread(target=_retro_registrar, args=(phone, text), daemon=True).start()
                # Si el check-in le llegó en versión corta, al responder recibe las preguntas completas (una vez)
                _t10 = _ultimos10(phone)
                if (_RETRO["desde"] and time.time() - _RETRO["desde"] < 72 * 3600 and _t10 not in _CHECKIN_COMPLETO
                        and _t10 != _ultimos10(JAVIER_PHONE)):
                    _CHECKIN_COMPLETO.add(_t10)
                    wati_send_text(phone, COACH_CHECKIN_TEXTO.format(nombre=(_nom_coach or "coach").split()[0]), copiar=False)
                    return jsonify(ok=True, ruta="checkin_completo")
            if text and _coach_cambia_disponibilidad(phone, text):
                return jsonify(ok=True, ruta="disponibilidad")
            if text and _curso_manejar(phone, text, _nom_coach):
                return jsonify(ok=True, ruta="curso_coach")
            # MODO PRÁCTICA: mientras dure, todo va al coach (nada toca expedientes reales)
            _tp = _norm_txt(text).strip(" .!¡¿?")
            if _tp in ("practica", "practicar", "quiero practicar", "modo practica"):
                _PRACTICA[_ultimos10(phone)] = time.time()
            if _ultimos10(phone) in _PRACTICA:
                if time.time() - _PRACTICA[_ultimos10(phone)] > 45 * 60:
                    _PRACTICA.pop(_ultimos10(phone), None)
                else:
                    _PRACTICA[_ultimos10(phone)] = time.time()
                    _coach_asistente(phone, text)
                    if _tp in ("fin", "terminar", "salir", "fin de la practica", "termine"):
                        _PRACTICA.pop(_ultimos10(phone), None)
                    return jsonify(ok=True, ruta="practica")
            if text and _coach_reporta_no_disponible(phone, text):
                return jsonify(ok=True, ruta="no_disponible")
            if crm_procesar_respuesta_vendedor(phone, text):
                return jsonify(ok=True, ruta="crm_vendedor")
            if _reporte_lunes_manejar(phone, text):
                return jsonify(ok=True, ruta="reporte_lunes")
            if _reporte_dia_manejar(phone, text):
                return jsonify(ok=True, ruta="reporte_dia")
            if text and not text.strip().lower().startswith("modo cliente"):
                _coach_asistente(phone, text)
                return jsonify(ok=True, ruta="coach_asistente")
        except Exception as e:
            print(f"[MAX-CRM] Error procesando respuesta de vendedor {phone}: {e}", flush=True)
        # Si no había expediente pendiente para este número, sigue de largo
        # como conversación normal (un vendedor también puede escribirle a
        # MAX como cualquier otro usuario, ej. para probarlo).

    # Mismo tratamiento para Betty (responsable de crédito): sus respuestas
    # a los check-ins tampoco pasan por el modelo, van al parser aparte.
    if _normalizar_phone_wati(phone) == _normalizar_phone_wati(BETTY_PHONE):
        try:
            if betty_procesar_respuesta(text):
                return jsonify(ok=True, ruta="betty")
        except Exception as e:
            print(f"[MAX-CRM] Error procesando respuesta de Betty: {e}", flush=True)

    # Guardar el origen (liga de Instagram) del PRIMER contacto — solo
    # viene en ese mensaje, luego Wati ya no lo repite. Si conocemos ese
    # post, podemos identificar la propiedad exacta que el cliente vio.
    src_url = data.get("sourceUrl")
    if src_url and phone not in ORIGEN_POR_TELEFONO:
        ORIGEN_POR_TELEFONO[phone] = src_url
        print(f"[MAX] Origen de Instagram guardado para {phone}: {src_url}", flush=True)
    # Si hubo intervención humana reciente, MAX se queda callado — un
    # asesor ya está en la conversación, no hay que competir con él.
    ultima_humana = HUMANO_ACTIVO.get(phone)
    if ultima_humana and (time.time() - ultima_humana) < COOLDOWN_HUMANO:
        print(f"[MAX] Silencio por intervención humana reciente con {phone} "
              f"(hace {(time.time()-ultima_humana)/60:.1f} min) — no respondo.", flush=True)
        return jsonify(ok=True, silencio="humano_activo")
    # ANTI-DUPLICADOS: Wati a veces manda el mismo evento 2 veces.
    # Ignoramos si ya vimos el mismo id de mensaje, o el mismo
    # (teléfono + texto) en los últimos 30 segundos.
    msg_id = data.get("id") or data.get("whatsappMessageId") or f"{phone}:{text}"
    ahora = time.time()
    with CONV_LOCK:
        vistos = getattr(webhook, "_vistos", {})
        # limpiar entradas viejas
        webhook._vistos = {k: v for k, v in vistos.items() if ahora - v < 300}
        if msg_id in webhook._vistos or webhook._vistos.get(f"{phone}:{text}", 0) > ahora - 30:
            return jsonify(ok=True, duplicado=True)
        webhook._vistos[msg_id] = ahora
        webhook._vistos[f"{phone}:{text}"] = ahora

    # REGLA DE CITA INSTANTÁNEA: si el cliente manda solo "*", tiene
    # prioridad sobre cualquier otro flujo (salvo alertas de fraude,
    # que el agente maneja aparte). Es determinístico, no depende del
    # modelo, y da la liga real de Calendly de una vez.
    if text.strip() == "*":
        def responder_cita():
            print(f"[MAX] Cita instantánea (*) solicitada por {phone}", flush=True)
            if CALENDLY_URL:
                wati_send_text(phone,
                    "Con gusto 🙌 Vamos a programar una llamada con Acierta Max.\n\n"
                    "Puedes apartar aquí mismo el día y la hora que mejor te acomoden:\n"
                    f"{CALENDLY_URL}")
            else:
                wati_send_text(phone,
                    "Con gusto 🙌 Un asesor certificado te contacta en breve para "
                    "programar tu llamada. ¿Cuál es tu nombre?")
            avisar_humano(phone, "Cliente solicitó cita directa con '*'")
            # Registro permanente en el Sheet — nunca depende de que el
            # aviso de WhatsApp se vea a tiempo; queda como historial.
            res = registrar_lead(phone, nombre="(sin nombre, pidió '*')",
                                 operacion="SOLICITÓ LLAMADA",
                                 interes="Pidió cita directa con '*'",
                                 notas="Atajo instantáneo — sin conversación previa")
            print(f"[MAX] Registro de cita '*': {res}", flush=True)
        threading.Thread(target=responder_cita, daemon=True).start()
        return jsonify(ok=True, atajo="cita_instantanea")

    # FILA POR CLIENTE: si el cliente manda varios mensajes en ráfaga,
    # se juntan y MAX responde UNA sola vez a todo el paquete, en orden.
    with CONV_LOCK:
        PENDING.setdefault(phone, []).append(text)
        lock = PHONE_LOCKS.setdefault(phone, threading.Lock())

    def process():
        if not lock.acquire(blocking=False):
            return  # ya hay un hilo trabajando este número; él tomará el pendiente
        try:
            # ESPERA DE RÁFAGA: si el cliente sigue escribiendo (varios mensajes
            # seguidos, como "Compra" y luego su nombre por separado), le damos
            # unos segundos de margen ANTES de tomar el primer lote — así se
            # juntan en una sola respuesta en vez de generar una respuesta por
            # cada mensaje casi simultáneo. Solo se espera en la primera vuelta;
            # las siguientes iteraciones (mensajes que llegaron mientras se
            # generaba la respuesta anterior) se procesan de inmediato.
            time.sleep(3.5)
            while True:
                with CONV_LOCK:
                    pendientes = PENDING.get(phone, [])
                    if not pendientes:
                        break
                    texto = "\n".join(pendientes)
                    PENDING[phone] = []
                try:
                    print(f"[MAX] Mensaje de {phone}: {texto[:200]}", flush=True)
                    # FAST-PATH ALTA DE COACH: "ALTA ######" desde su WhatsApp = firma del
                    # convenio. Va antes de la bitácora para no tratar al coach como prospecto.
                    _m_alta = _RE_ALTA.match(texto)
                    if _m_alta:
                        _resp_alta = _coach_firmar(phone, _m_alta.group(1))
                        wati_send_text(phone, _resp_alta, copiar=False)
                        continue
                    try:
                        _oh_registrar_respuesta(phone)
                    except Exception:
                        pass
                    _reenviar_a_javier(phone, cliente=texto)
                    historial = get_history(phone)
                    # BITÁCORA UNIVERSAL: registra TODO contacto desde su
                    # primer mensaje, califique o no después. No depende
                    # del criterio del modelo — es determinístico.
                    if not historial and phone not in BITACORA_REGISTRADOS:
                        try:
                            nombre_c, _c = detectar_campana(texto)
                            nombre_gu, _g = detectar_guia(texto)
                            detectado = nombre_c or (f"guia:{nombre_gu}" if nombre_gu else "")
                            if not detectado:
                                # El texto no reveló nada — al menos deja la
                                # liga de origen cruda, para que Javier pueda
                                # identificar manualmente la publicación
                                # mientras se completa el mapeo.
                                origen = ORIGEN_POR_TELEFONO.get(phone)
                                if origen:
                                    detectado = f"Sin código en texto — vino de: {origen}"
                            registrar_contacto_bitacora(phone, texto, detectado)
                            BITACORA_REGISTRADOS.add(phone)
                            AVISO_INICIAL[phone] = time.time()
                            threading.Thread(target=_aviso_inicial, args=(phone, texto), daemon=True).start()
                            threading.Thread(target=_enviar_aviso_privacidad, args=(phone,), daemon=True).start()
                        except Exception:
                            import traceback
                            print(f"[MAX-ERROR] Bitácora falló para {phone} (no interrumpe la respuesta):\n{traceback.format_exc()}", flush=True)
                    # FAST-PATH PRIVACIDAD: "ACEPTO" = consentimiento expreso a todo
                    # el aviso; "BAJA" (sola) = no recibir promociones.
                    _m_acepto = _RE_ACEPTO.match(texto)
                    # Solo cuenta como aceptación del aviso si MAX ya se lo envió
                    # y está pendiente; así un "acepto" sobre otra cosa (una cita,
                    # una propuesta) no se confunde.
                    if _m_acepto and _consent_estado(phone) == "ENVIADO":
                        _consent_registrar(phone, "ACEPTO", texto)
                        print(f"[MAX] Consentimiento ACEPTO de {phone}", flush=True)
                        if len(texto[_m_acepto.end():].strip()) < 4:
                            _conf = ("✅ ¡Gracias! Quedó registrada tu aceptación del aviso de privacidad de Acierta Max "
                                     f"(versión {AVISO_PRIV_VERSION}). Puedes consultarlo en acierta.pro/privacidad. "
                                     "¿En qué más te ayudo?")
                            wati_send_text(phone, _conf)
                            append_history(phone, "user", texto)
                            append_history(phone, "assistant", _conf)
                            continue
                    elif _RE_BAJA_SOLA.match(texto):
                        _consent_registrar(phone, "BAJA", texto)
                        print(f"[MAX] BAJA de promociones de {phone}", flush=True)
                        _conf = ("Listo, ya no te enviaremos promociones ni recordatorios. Si tienes una búsqueda "
                                 "o una operación en curso, te seguimos atendiendo con gusto.")
                        wati_send_text(phone, _conf)
                        append_history(phone, "user", texto)
                        append_history(phone, "assistant", _conf)
                        continue
                    # FAST-PATH de campañas: se revisa en CUALQUIER mensaje de la
                    # conversación, no solo el primero. Antes solo se checaba el
                    # primer mensaje ("if campana and not historial"), lo que hacía
                    # que MAX "perdiera" el contexto del anuncio si el cliente
                    # mencionaba la propiedad/código en su 2do o 3er mensaje (ej.
                    # "¿me ayudas con la ubicación?" sobre un anuncio ya visible en
                    # el chat, o la palabra clave del anuncio como respuesta tardía
                    # a "¿cómo te llamas?"). La protección contra reenvío duplicado
                    # ya existe (FICHAS_ENVIADAS), así que es seguro revisar siempre.
                    nombre, campana = detectar_campana(texto)
                    # Respaldo: si el texto es genérico (botón default de
                    # Instagram) pero SÍ sabemos de qué publicación vino
                    # (ORIGEN_POR_TELEFONO), y esa publicación está mapeada
                    # a una campaña conocida, usarla igual. Ya NO se limita al
                    # primer mensaje: si el cliente pregunta algo vago despues
                    # ("me ayudas con la ubicacion?") sin repetir palabra clave,
                    # igual debemos reconocer que sigue hablando del mismo anuncio.
                    if not campana:
                        origen = ORIGEN_POR_TELEFONO.get(phone)
                        nombre_mapeado = obtener_mapeo_post_a_campana().get(origen) if origen else None
                        if nombre_mapeado and nombre_mapeado in CAMPANAS:
                            nombre, campana = nombre_mapeado, CAMPANAS[nombre_mapeado]
                            print(f"[MAX] Campaña detectada por origen de Instagram: {nombre}", flush=True)
                    campana_ya_enviada = nombre in FICHAS_ENVIADAS.get(phone, set()) if nombre else False
                    if campana and not campana_ya_enviada:
                        print(f"[MAX] Campaña detectada: {nombre} (historial previo: {bool(historial)})", flush=True)
                        CAMPANA_ACTIVA_POR_TELEFONO[phone] = nombre
                        responder_campana(phone, texto, campana)
                        continue
                    elif campana and campana_ya_enviada:
                        # Ya se mandó la ficha antes, pero SIGUE siendo la campaña
                        # activa de esta conversación -- que quede registrada para
                        # que Claude tenga el contexto en su respuesta normal.
                        CAMPANA_ACTIVA_POR_TELEFONO[phone] = nombre
                    # FAST-PATH de guías (AM-GUIA-XX): igual, en cualquier mensaje,
                    # con proteccion anti-duplicado via GUIAS_ENVIADAS.
                    nombre_g, guia = detectar_guia(texto)
                    guia_ya_enviada = nombre_g in GUIAS_ENVIADAS.get(phone, set()) if nombre_g else False
                    if guia and not guia_ya_enviada:
                        print(f"[MAX] Guía detectada: {nombre_g}", flush=True)
                        wati_send_text(phone, guia["texto"])
                        GUIAS_ENVIADAS.setdefault(phone, set()).add(nombre_g)
                        append_history(phone, "user", texto)
                        append_history(phone, "assistant",
                            f"[Envié la guía {guia['codigo']}] {guia['pregunta']}")
                        continue
                    # FAST-PATH ASTERISCO: si el cliente escribe * (o *humano, *asesor,
                    # *ayuda, etc.), conectamos de inmediato con Javier sin pasar por Claude.
                    _texto_strip = texto.strip()
                    _es_asterisco = (
                        _texto_strip == "*" or
                        _texto_strip.lower() in ("* ", "*humano", "*asesor", "*ayuda",
                                                  "*persona", "*javier", "* asesor",
                                                  "quiero hablar con alguien",
                                                  "hablar con humano", "hablar con persona",
                                                  "me comunicas con alguien")
                    )
                    if _es_asterisco:
                        print(f"[MAX] Fast-path ASTERISCO de {phone}", flush=True)
                        # Obtener resumen del historial para enviarlo a Javier
                        _hist = get_history(phone)
                        _resumen_hist = []
                        for _m in _hist[-10:]:  # ultimos 10 mensajes
                            _rol = "Cliente" if _m.get("role") == "user" else "MAX"
                            _txt = _m.get("content","")
                            if isinstance(_txt, list):
                                _txt = " ".join(t.get("text","") for t in _txt if isinstance(t,dict))
                            if _txt and not _txt.startswith("["):
                                _resumen_hist.append(f"{_rol}: {str(_txt)[:120]}")
                        _resumen = "\n".join(_resumen_hist) if _resumen_hist else "Sin historial previo"
                        # Avisar al vendedor en turno + copia a Javier
                        _v_ast = _vendedor_por_preferencias({}) if os.environ.get("REPARTO_PREFERENCIAS", "1") != "0" else _siguiente_vendedor()
                        wati_send_to_vendedor(_v_ast["phone"],
                                f"*[SOLICITUD DE ASESOR — te toco]*\n"
                                f"Cliente: {phone}\n"
                                f"Escribio: {_texto_strip}\n\n"
                                f"*Contexto:*\n{_resumen[:600]}")
                        if _v_ast["phone"] != JAVIER_PHONE:
                            wati_send_to_vendedor(JAVIER_PHONE,
                                f"*[COPIA — solicitud de asesor]*\n"
                                f"Asignado a *{_v_ast['nombre']}*\n"
                                f"Cliente: {phone} | Escribio: {_texto_strip}")
                        # Responder al cliente
                        wati_send_text(phone,
                            "Perfecto! Ya le avise a un asesor certificado de Acierta Max. "
                            "Te contacta en breve para ayudarte personalmente. "
                            "Un momento por favor!")
                        append_history(phone, "user", texto)
                        append_history(phone, "assistant",
                            "[Fast-path *] Cliente pidio asesor humano. Se notifico a Javier con contexto.")
                        continue
                    # FIN FAST-PATH ASTERISCO

                    # FAST-PATH EB: si el mensaje trae un codigo EB (EB-XXXXXX),
                    # detectamos y mandamos la ficha de inmediato sin pasar por Claude.
                    # Caso de uso: prospecto llega de Instagram/TikTok, ve la clave EB
                    # en la ficha y la escribe al WhatsApp.
                    import re as _re
                    _eb_match = _re.search(r'\b(?:EB|NJ)-[A-Z0-9]{4,8}\b', texto.upper())
                    _eb_code = _eb_match.group(0) if _eb_match else None
                    if not _eb_code:
                        # Respaldo: el cliente escribió algo propio ("sí, quiero info")
                        # pero citó/respondió un anuncio anterior — el código EB puede
                        # venir solo en la parte citada del payload de Wati, no en 'text'.
                        _eb_payload = _buscar_eb_en_payload(data)
                        if _eb_payload:
                            print(f"[MAX] Código EB encontrado en payload citado (no en texto "
                                  f"escrito por el cliente): {_eb_payload} — de {phone}", flush=True)
                            _eb_code = _eb_payload
                    if _eb_code:
                        print(f"[MAX] Fast-path EB: {_eb_code} de {phone}", flush=True)
                        _prop = next((p for p in INVENTARIO_ZMG
                                      if (_eb_code.lower() in (p.get('codigo_eb') or '').lower()
                                          or _eb_code.lower() in (p.get('Liga') or '').lower())), None)
                        if _prop:
                            _liga  = _prop.get('Liga','')
                            _tit   = _prop.get('Título/Colonia') or 'Propiedad'
                            _precio = _prop.get('Precio','')
                            _rec   = _prop.get('Recámaras') or ''
                            _ban   = _prop.get('Baños') or ''
                            _m2    = _prop.get('m²') or ''
                            _muni  = _prop.get('Municipio','')
                            _op    = _prop.get('Operación') or ''
                            try:
                                _precio_fmt = f"${int(float(_precio)):,}"
                            except Exception:
                                _precio_fmt = str(_precio)
                            _saludo = (
                                f"Hola! Soy MAX de Acierta Max. Vi que te interesa el codigo {_eb_code}.\n\n"
                                f"Te mando la ficha completa ahora mismo!"
                            )
                            wati_send_text(phone, _saludo)
                            _res = enviar_ficha_liga(phone, _liga)
                            if not _res.get('enviada'):
                                wati_send_text(phone,
                                    f"Aqui tienes la ficha: {_liga}\n\n"
                                    f"Tenemos miles de propiedades en la ZMG. "
                                    f"Cual es tu nombre y que buscas? Te ayudo!")
                            else:
                                wati_send_text(phone,
                                    f"Tenemos miles de propiedades en la ZMG. "
                                    f"Si quieres ver mas opciones o tienes preguntas sobre creditos, "
                                    f"escrituracion o visitas, aqui estoy! Cual es tu nombre?")
                            append_history(phone, "user", texto)
                            append_history(phone, "assistant",
                                f"[Fast-path EB {_eb_code}] Mande saludo + ficha. {_op} {_precio_fmt} {_muni}.")
                            continue
                        else:
                            print(f"[MAX] Fast-path EB: {_eb_code} no en inventario, pasando a Claude", flush=True)
                    # FIN FAST-PATH EB
                    # FAST-PATH NOMBRE: detectar si el cliente acaba de dar su nombre
                    # y no esta registrado aun — registrar inmediatamente sin esperar a Claude
                    _hist_actual = get_history(phone)
                    _ya_registrado = phone in REGISTRADOS
                    # FIX DE RAIZ: antes, cualquier mensaje corto que empezara con
                    # mayuscula se trataba como nombre (con una lista negra de
                    # palabras comunes creciendo sin parar). Eso dejo pasar groserias
                    # de un cliente molesto ("Puto", "Chinga a tu madre") como si
                    # fueran su nombre, generando folios de lead falsos en el CRM.
                    # Ahora se exige ADEMAS que el ultimo mensaje de MAX haya
                    # preguntado el nombre de verdad -- ligado al contexto real de
                    # la conversacion, no a la forma superficial del texto.
                    _ultimo_msg_max = ""
                    for _m in reversed(_hist_actual):
                        if _m.get("role") == "assistant":
                            _c = _m.get("content")
                            _ultimo_msg_max = _c if isinstance(_c, str) else str(_c)
                            break
                    _pregunto_nombre = any(f in _ultimo_msg_max.lower() for f in
                        ["cómo te llamas", "como te llamas", "tu nombre", "cuál es tu nombre",
                         "cual es tu nombre", "me dices tu nombre", "me compartes tu nombre"])
                    _NO_SON_NOMBRES = {
                        "comprar","rentar","vender","comprar.","rentar.","vender.",
                        "renta","venta","si","sí","no","hola","gracias","ok","okay",
                        "claro","perfecto","bueno","bien","tal","vez","aja","ajam",
                        "casa","departamento","depa","terreno","cualquiera","cualquier",
                        "urgente","pronto","ya","hoy","mañana","comprando","rentando",
                    }
                    if (not _ya_registrado and _pregunto_nombre and len(_hist_actual) >= 2
                            and len(texto.strip().split()) <= 4  # mensaje corto = posible nombre
                            and not any(c in texto for c in ['?','http','EB-','$'])
                            and texto.strip()[0].isupper()  # empieza con mayuscula = nombre
                            and texto.strip().split()[0].lower() not in _NO_SON_NOMBRES):
                        _nombre_detectado = texto.strip().split()[0]
                        print(f"[MAX] Fast-path nombre detectado: {_nombre_detectado} de {phone}", flush=True)
                        threading.Thread(
                            target=lambda: registrar_lead(phone, nombre=_nombre_detectado,
                                interes="Primer contacto", operacion="", presupuesto="",
                                zona="", notas="Registro automatico por fast-path de nombre"),
                            daemon=True
                        ).start()
                    reply = agent_reply(phone, texto, sender_name=sender_name)
                    print(f"[MAX] Respuesta a {phone}: {reply[:200]}", flush=True)
                    for i in range(0, len(reply), 900):
                        ok = wati_send_text(phone, reply[i:i+900])
                        if not ok:
                            print(f"[MAX-ERROR] Wati no aceptó el envío a {phone}", flush=True)
                except Exception:
                    import traceback
                    print(f"[MAX-ERROR] Excepción con {phone}:\n{traceback.format_exc()}", flush=True)
                    wati_send_text(phone, "Tuve un detalle técnico 🙏 Un asesor te contacta en breve.")
                    if HUMAN_HANDOFF:
                        wati_send_text(HUMAN_HANDOFF, f"⚠️ Error MAX con {phone}, revisar Logs en Render.")
        finally:
            lock.release()
    threading.Thread(target=process, daemon=True).start()
    return jsonify(ok=True)

FICHA_ACCESS_TOKEN = os.environ.get("FICHA_ACCESS_TOKEN", "")

def obtener_ficha_completa(phone):
    """Junta en un solo dict TODO lo que el sistema sabe de un cliente,
    leyendo las distintas pestañas donde hoy vive repartida la
    información (Memoria, Leads, CRM AIDA, Referencias Betty). Esta es
    la fuente para la ficha maestra -- ver /ficha/<phone>."""
    phone_n = _normalizar_phone_wati(phone)
    ficha = {"telefono": phone_n, "perfil": {}, "lead": {}, "crm": [],
             "betty": [], "encontrado": False}

    m = memoria_leer(phone_n)
    if m:
        ficha["perfil"] = m
        ficha["encontrado"] = True

    try:
        libro, _ = _sheets_client()
        if libro:
            # Leads MAX
            try:
                sh = libro.worksheet("Leads MAX")
                valores = sh.get_all_values()
                if valores:
                    headers = valores[0]
                    for fila in valores[1:]:
                        d = dict(zip(headers, fila + [""] * (len(headers) - len(fila))))
                        if _normalizar_phone_wati(d.get("WHATSAPP", "")) == phone_n:
                            ficha["lead"] = d
                            ficha["encontrado"] = True
            except Exception:
                pass
            # CRM AIDA -- puede haber más de un expediente (varias rondas)
            try:
                sh = libro.worksheet(CRM_HOJA)
                valores = sh.get_all_values()
                if valores:
                    headers = valores[0]
                    for fila in valores[1:]:
                        d = dict(zip(headers, fila + [""] * (len(headers) - len(fila))))
                        if _normalizar_phone_wati(d.get("TELEFONO_CLIENTE", "")) == phone_n:
                            ficha["crm"].append(d)
                            ficha["encontrado"] = True
            except Exception:
                pass
            # Referencias Betty
            try:
                sh = libro.worksheet(BETTY_HOJA)
                valores = sh.get_all_values()
                if valores:
                    headers = valores[0]
                    for fila in valores[1:]:
                        d = dict(zip(headers, fila + [""] * (len(headers) - len(fila))))
                        if _normalizar_phone_wati(d.get("TELEFONO_CLIENTE", "")) == phone_n:
                            ficha["betty"].append(d)
                            ficha["encontrado"] = True
            except Exception:
                pass
    except Exception as e:
        print(f"[MAX-FICHA] Error consolidando ficha de {phone_n}: {e}", flush=True)

    return ficha


def _ficha_html(ficha):
    """Renderiza la ficha consolidada como una página simple y legible."""
    p = ficha["perfil"]
    l = ficha["lead"]

    def fila(etiqueta, valor):
        if not valor:
            return ""
        return f"<tr><td class='et'>{etiqueta}</td><td>{valor}</td></tr>"

    html_crm = ""
    for c in ficha["crm"]:
        html_crm += f"""
        <div class="tarjeta">
          <h3>📋 {c.get('FOLIO','')} — Fase: {c.get('FASE','')}</h3>
          <table>
            {fila("Vendedor asignado", c.get("VENDEDOR"))}
            {fila("Propiedades", c.get("PROPIEDADES","").replace("|", " — ").replace(";", "<br>"))}
            {fila("Contactó cliente", c.get("CONTACTO_CLIENTE"))}
            {fila("Contactó originador", c.get("CONTACTO_ORIGINADOR"))}
            {fila("Fecha/hora de cita", c.get("FECHA_HORA_CITA"))}
            {fila("Resultado de visita", c.get("VISITA_RESULTADO"))}
            {fila("Documentación", c.get("DOCUMENTACION"))}
            {fila("Visita activa (monitoreo)", c.get("VISITA_ACTIVA"))}
            {fila("Concluido", c.get("CONCLUIDO"))}
            {fila("Creado", c.get("CREADO"))}
            {fila("Última acción", c.get("ULTIMA_ACCION"))}
          </table>
          {f'<p><a href="{c.get("CARPETA_CLIENTE_URL")}" target="_blank">📁 Ver expediente digital (identificación, documentos)</a></p>' if c.get("CARPETA_CLIENTE_URL") else ""}
        </div>"""

    html_betty = ""
    for b in ficha["betty"]:
        html_betty += f"""
        <div class="tarjeta">
          <h3>🏦 {b.get('FOLIO','')} — Referencia a Betty</h3>
          <table>
            {fila("Necesidad", b.get("NECESIDAD"))}
            {fila("Betty ya contactó", b.get("CONTACTO_BETTY"))}
            {fila("Creado", b.get("CREADO"))}
          </table>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ficha — {p.get('NOMBRE') or l.get('NOMBRE') or ficha['telefono']}</title>
<style>
  body {{ font-family: -apple-system, Arial, sans-serif; background:#f4f5f7; margin:0; padding:24px; color:#1a1a1a; }}
  .contenedor {{ max-width: 760px; margin: 0 auto; }}
  h1 {{ font-size: 22px; }}
  h3 {{ margin: 0 0 8px; font-size: 16px; }}
  .tarjeta {{ background:white; border-radius:10px; padding:16px 20px; margin-bottom:16px; box-shadow:0 1px 3px rgba(0,0,0,.08); }}
  table {{ width:100%; border-collapse: collapse; font-size: 14px; }}
  td {{ padding: 4px 8px; vertical-align: top; border-bottom: 1px solid #eee; }}
  td.et {{ color:#666; width: 40%; font-weight: 600; }}
  .score {{ display:inline-block; background:#1a7f37; color:white; border-radius:6px; padding:2px 10px; font-weight:700; }}
  a {{ color: #1a56db; }}
</style></head>
<body><div class="contenedor">
  <h1>👤 {p.get('NOMBRE') or l.get('NOMBRE') or 'Sin nombre'} <small style="color:#888;">({ficha['telefono']})</small></h1>
  <div class="tarjeta">
    <h3>Perfil general</h3>
    <table>
      {fila("Score de lead", f'<span class="score">{l.get("SCORE_LEAD (0-100)","")}</span>' if l.get("SCORE_LEAD (0-100)") else "")}
      {fila("Calificación de perfil", f'{l.get("CALIFICACION_PERFIL (1-5)")}/5' if l.get("CALIFICACION_PERFIL (1-5)") else "")}
      {fila("Vendedor asignado", l.get("VENDEDOR_ASIGNADO"))}
      {fila("Folio", l.get("FOLIO"))}
      {fila("Operación", p.get("OPERACION") or l.get("OPERACIÓN"))}
      {fila("Presupuesto", p.get("PRESUPUESTO") or l.get("PRESUPUESTO"))}
      {fila("Zona", p.get("ZONA") or l.get("ZONA"))}
      {fila("Última búsqueda", p.get("ULTIMA_BUSQUEDA") or l.get("INTERÉS"))}
      {fila("Notas", p.get("NOTAS_COACHING") or l.get("NOTAS"))}
      {fila("Estado", p.get("ESTADO") or l.get("ESTATUS"))}
      {fila("Última interacción", p.get("ULTIMA_INTERACCION"))}
    </table>
  </div>
  {html_crm}
  {html_betty}
  {(lambda chat: f'''<div class="tarjeta"><details><summary style="cursor:pointer; font-weight:600;">💬 Ver chat completo guardado</summary>
    <pre style="white-space:pre-wrap; font-size:13px; margin-top:10px;">{chat}</pre></details></div>''' if chat else "")(
      (ficha["crm"][-1].get("CHAT_COMPLETO") if ficha["crm"] else "") or l.get("CHAT_COMPLETO", ""))}
  {"<p style='color:#888;'>No se encontró información de este número.</p>" if not ficha["encontrado"] else ""}
</div></body></html>"""


@app.route("/ficha/<phone>", methods=["GET"])
def ver_ficha(phone):
    """Ficha maestra: junta en una sola página todo lo que el sistema
    sabe de un cliente (perfil, lead, CRM AIDA, referencias a Betty).
    Protegida con un token simple en el query string."""
    if FICHA_ACCESS_TOKEN and request.args.get("token") != FICHA_ACCESS_TOKEN:
        return "No autorizado", 401
    ficha = obtener_ficha_completa(phone)
    return _ficha_html(ficha)


# ------------------------------------------------------------------
# CAMINO WEB — alta de leads desde acierta.pro/camino.html
# El cliente da su nombre, WhatsApp y (opcional) correo con consentimiento
# explícito. Se guarda en "Leads MAX", se asigna vendedor por rotación
# (mismo mecanismo que WhatsApp) y se avisa al vendedor y a Javier.
# Es un endpoint PÚBLICO: valida todo, limita la frecuencia y solo acepta
# valores de listas cerradas (excepto nombre/zona/notas, que se limpian).
# ------------------------------------------------------------------
import hmac
import hashlib

CAMINO_ORIGENES = {"https://acierta.pro", "https://www.acierta.pro", "https://inmobiliaria.pro", "https://www.inmobiliaria.pro",
                   "https://verifica.casa", "https://www.verifica.casa"}
_CAMINO_HITS = {}
_CAMINO_LOCK = threading.Lock()
_CAMINO_OP = {"compra": "compra", "renta": "renta", "vender": "captación"}
_CAMINO_TIPO = {"casa": "Casa", "departamento": "Departamento", "terreno": "Terreno",
                "local": "Local comercial", "oficina": "Oficina", "bodega": "Bodega/nave",
                "otro": "Otro", "nose": "Aún no lo sabe"}
_CAMINO_USO = {"vivir": "para vivir", "invertir": "para invertir", "negocio": "para negocio"}
_CAMINO_CUANDO = {"ya": "lo antes posible (menos de 30 días)", "1a3": "en 1 a 3 meses",
                  "mas3": "en más de 3 meses / explorando"}
_CAMINO_MUNI = {"Guadalajara", "Zapopan", "Tlajomulco de Zúñiga", "Tlaquepaque", "Tonalá", "cualquiera"}
_CAMINO_CREDITO = {"banco": "crédito bancario", "infonavit": "Infonavit",
                   "cofinavit": "Cofinavit (Infonavit + banco)", "fovissste": "Fovissste", "contado": "de contado", "nose": "aún no lo sabe"}


def _camino_resp(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    origen = request.headers.get("Origin", "")
    if origen in CAMINO_ORIGENES:
        resp.headers["Access-Control-Allow-Origin"] = origen
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Max-Age"] = "600"
    return resp


def _camino_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    return (xff.split(",")[0].strip() if xff else "") or (request.remote_addr or "?")


def _camino_limite(clave, maximo, ventana_s):
    """True si todavía está dentro del límite (y registra el intento)."""
    ahora = time.time()
    with _CAMINO_LOCK:
        hits = [t for t in _CAMINO_HITS.get(clave, []) if ahora - t < ventana_s]
        if len(hits) >= maximo:
            _CAMINO_HITS[clave] = hits
            return False
        hits.append(ahora)
        _CAMINO_HITS[clave] = hits
        if len(_CAMINO_HITS) > 5000:  # limpieza básica para no crecer sin fin
            for k in [k for k, v in _CAMINO_HITS.items() if not v or ahora - v[-1] > 86400]:
                _CAMINO_HITS.pop(k, None)
    return True


def _camino_limpiar(valor, maximo):
    """Texto libre seguro: sin caracteres de control, longitud acotada y sin
    que una celda de Google Sheets pueda interpretarse como fórmula."""
    t = re.sub(r"[\x00-\x1f\x7f]", " ", str(valor or ""))
    t = re.sub(r"\s+", " ", t).strip()[:maximo]
    if t[:1] in ("=", "+", "-", "@"):
        t = "'" + t
    return t


def _camino_tel(valor):
    d = re.sub(r"\D", "", str(valor or ""))
    if d.startswith("521") and len(d) == 13:
        d = d[3:]
    elif d.startswith("52") and len(d) == 12:
        d = d[2:]
    return "521" + d if len(d) == 10 else None


def _camino_email(valor):
    e = str(valor or "").strip()
    if not e:
        return ""
    if len(e) <= 120 and re.match(r"^[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s]{2,}$", e):
        return e
    return None


def _camino_num(valor, maximo=1_000_000_000):
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return None
    return n if 0 < n <= maximo else None


def _camino_token(folio, tel):
    llave = (os.environ.get("CAMINO_SECRET") or os.environ.get("WATI_API_KEY") or "camino").encode()
    return hmac.new(llave, f"{folio}|{tel}".encode(), hashlib.sha256).hexdigest()[:24]


def _camino_json():
    if (request.content_length or 0) > 8192:
        return None
    return request.get_json(silent=True)


# ------------------------------------------------------------------
# VERIFICACIÓN DE WHATSAPP -- pedido por Javier (2026-09-30): antes de
# dejar continuar en el camino, se confirma que el WhatsApp es real con
# un código corto de 2 dígitos (no 6 -- suficiente para este propósito,
# que es filtrar números inventados, no seguridad de alto riesgo).
# ------------------------------------------------------------------
_CAMINO_VERIF = {}   # tel (formato 521XXXXXXXXXX) -> {"codigo": "42", "expira": ts}
_CAMINO_VERIFICADOS = {}   # tel -> ts de cuándo se verificó (válido por 30 min, tiempo de sobra para terminar el formulario)

@app.route("/api/camino/verificar/enviar", methods=["POST", "OPTIONS"])
def api_camino_verificar_enviar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _camino_json()
    if d is None:
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    tel = _camino_tel(d.get("whatsapp"))
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe tu WhatsApp a 10 dígitos."}, 400)
    if not _camino_limite("verif:" + tel, 3, 600):
        return _camino_resp({"ok": False, "error": "Ya te mandamos varios códigos. Espera unos minutos e intenta de nuevo."}, 429)
    if not _camino_limite("verif:ip:" + (request.remote_addr or ""), 15, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Intenta más tarde."}, 429)
    codigo = f"{random.randint(0, 99):02d}"
    with _CAMINO_LOCK:
        _CAMINO_VERIF[tel] = {"codigo": codigo, "expira": time.time() + 600}
        if len(_CAMINO_VERIF) > 5000:
            _CAMINO_VERIF.clear()  # limpieza básica, igual que _CAMINO_HITS
    # IMPORTANTE: quien llena este formulario casi nunca le ha escrito antes a
    # nuestro WhatsApp -- no hay sesion/ticket abierto, asi que wati_send_text
    # (mensaje de texto libre) va a fallar siempre para un visitante nuevo. Por
    # eso cae de respaldo a una plantilla aprobada por Meta, igual que ya
    # corregimos hoy para el seguimiento a clientes y la copia a Javier.
    enviado = wati_send_text(tel, f"Tu código para confirmar tu WhatsApp en acierta.pro es: {codigo}")
    # Plantillas a probar en orden. "codigo_verificacion" la rechazo Meta como
    # Utility (4-oct-2026); "codigo_acceso" es la nueva en categoria Autenticacion.
    # Se pueden cambiar sin tocar codigo con la variable WATI_PLANTILLAS_CODIGO.
    for _plantilla in [x.strip() for x in os.environ.get(
            "WATI_PLANTILLAS_CODIGO", "codigo_acceso,codigo_verificacion").split(",") if x.strip()]:
        if enviado:
            break
        enviado = wati_send_template_message(tel, _plantilla, [codigo])
    if not enviado:
        return _camino_resp({"ok": False, "error": "No pudimos enviar el código. Intenta de nuevo."}, 502)
    return _camino_resp({"ok": True})

# ------------------------------------------------------------------
# VERIFICACIÓN INVERTIDA (4-oct-2026): Meta no deja a esta cuenta crear
# plantillas de autenticación, y sin plantilla no se le puede escribir
# primero a un número nuevo. Así que ahora es el CLIENTE quien nos escribe:
# la página le muestra un botón que abre WhatsApp con "Mi código Acierta es
# 1234"; el webhook lo recibe desde SU número (eso prueba que el número es
# suyo), lo marca verificado y le contesta (ya hay sesión abierta de 24 h).
# La página consulta /estado cada pocos segundos para avanzar sola.
# ------------------------------------------------------------------
WHATSAPP_ACIERTA = os.environ.get("WHATSAPP_ACIERTA", "523333777337")
_RE_CODIGO_ACIERTA = re.compile(r"c[oó]digo\s+acierta(?:\s+es)?\s*:?\s*(\d{4})", re.I)


@app.route("/api/camino/verificar/iniciar", methods=["POST", "OPTIONS"])
def api_camino_verificar_iniciar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _camino_json()
    if d is None:
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    tel = _camino_tel(d.get("whatsapp"))
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe tu WhatsApp a 10 dígitos."}, 400)
    if not _camino_limite("verifini:" + tel, 6, 600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Espera unos minutos."}, 429)
    if not _camino_limite("verifini:ip:" + (request.remote_addr or ""), 30, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Intenta más tarde."}, 429)
    with _CAMINO_LOCK:
        if tel in _CAMINO_VERIFICADOS and time.time() - _CAMINO_VERIFICADOS[tel] <= 1800:
            return _camino_resp({"ok": True, "verificado": True})
        entrada = _CAMINO_VERIF.get(tel)
        if entrada and entrada["expira"] > time.time() and len(entrada["codigo"]) == 4:
            codigo = entrada["codigo"]          # mismo código si lo vuelve a pedir
        else:
            codigo = f"{random.randint(0, 9999):04d}"
        _CAMINO_VERIF[tel] = {"codigo": codigo, "expira": time.time() + 900,
                              "sitio": "inmobiliaria.pro" if "inmobiliaria.pro" in (request.headers.get("Origin") or "") else "acierta.pro"}
        if len(_CAMINO_VERIF) > 5000:
            _CAMINO_VERIF.clear()
    mensaje = f"Hola, quiero confirmar mi WhatsApp. Mi código Acierta es {codigo}"
    liga = f"https://wa.me/{WHATSAPP_ACIERTA}?text={quote(mensaje)}"
    return _camino_resp({"ok": True, "verificado": False, "codigo": codigo, "liga": liga})


@app.route("/api/camino/verificar/estado", methods=["POST", "OPTIONS"])
def api_camino_verificar_estado():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _camino_json()
    tel = _camino_tel((d or {}).get("whatsapp"))
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe tu WhatsApp a 10 dígitos."}, 400)
    if not _camino_limite("verifest:" + tel, 400, 900):
        return _camino_resp({"ok": False, "error": "Demasiadas consultas."}, 429)
    with _CAMINO_LOCK:
        ts = _CAMINO_VERIFICADOS.get(tel)
    return _camino_resp({"ok": True, "verificado": bool(ts and time.time() - ts <= 1800)})


def _camino_verificacion_entrante(phone, text):
    """Si el mensaje entrante es 'Mi código Acierta es 1234', lo procesa y
    devuelve True (el webhook ya no lo pasa al asistente). Si no, False."""
    m = _RE_CODIGO_ACIERTA.search(text or "")
    if not m:
        return False
    digitos = re.sub(r"\D", "", phone or "")
    tel = "521" + digitos[-10:] if len(digitos) >= 10 else None
    codigo = m.group(1)
    with _CAMINO_LOCK:
        entrada = _CAMINO_VERIF.get(tel) if tel else None
        ok = bool(entrada and entrada["expira"] > time.time() and entrada["codigo"] == codigo)
        sitio = (entrada or {}).get("sitio", "acierta.pro")
        if ok:
            _CAMINO_VERIF.pop(tel, None)
            _CAMINO_VERIFICADOS[tel] = time.time()
    if ok:
        print(f"[MAX-CAMINO] WhatsApp verificado por mensaje entrante: {tel}", flush=True)
        wati_send_text(phone, f"¡Listo! ✅ Tu WhatsApp quedó confirmado. Regresa a {sitio} para "
                              "continuar con tu proceso; la página avanza sola.", copiar=False)
    else:
        print(f"[MAX-CAMINO] Código de verificación no válido o vencido de {phone}", flush=True)
        wati_send_text(phone, "Ese código ya no es válido o venció. En acierta.pro vuelve a presionar "
                              "\"Verificar por WhatsApp\" y envía el mensaje nuevo, sin cambiarlo.", copiar=False)
    return True


@app.route("/api/camino/verificar/confirmar", methods=["POST", "OPTIONS"])
def api_camino_verificar_confirmar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _camino_json()
    if d is None:
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    tel = _camino_tel(d.get("whatsapp"))
    codigo = re.sub(r"\D", "", str(d.get("codigo") or ""))
    if not tel or not codigo:
        return _camino_resp({"ok": False, "error": "Falta el WhatsApp o el código."}, 400)
    if not _camino_limite("verifconf:" + tel, 8, 600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Pide un código nuevo."}, 429)
    with _CAMINO_LOCK:
        entrada = _CAMINO_VERIF.get(tel)
    if not entrada or entrada["expira"] < time.time():
        return _camino_resp({"ok": False, "error": "Tu código expiró. Pide uno nuevo."}, 400)
    if codigo != entrada["codigo"]:
        return _camino_resp({"ok": False, "error": "Código incorrecto."}, 400)
    with _CAMINO_LOCK:
        _CAMINO_VERIF.pop(tel, None)
        _CAMINO_VERIFICADOS[tel] = time.time()
    return _camino_resp({"ok": True})

@app.route("/api/camino", methods=["POST", "OPTIONS"])
def api_camino():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    origen = request.headers.get("Origin", "")
    if origen and origen not in CAMINO_ORIGENES:
        return _camino_resp({"ok": False, "error": "Origen no permitido."}, 403)
    d = _camino_json()
    if not isinstance(d, dict):
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    if d.get("empresa"):  # campo trampa para bots: se descarta en silencio
        return _camino_resp({"ok": True, "folio": "", "vendedor": ""})
    if not _camino_limite("ip:" + _camino_ip(), 8, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Intenta de nuevo en un rato."}, 429)

    if d.get("consentimiento") is not True:
        return _camino_resp({"ok": False, "error": "Necesitamos tu consentimiento para guardar tus datos y contactarte."}, 400)
    nombre = _camino_limpiar(d.get("nombre"), 80)
    if len(nombre) < 2:
        return _camino_resp({"ok": False, "error": "Escribe tu nombre."}, 400)
    tel = _camino_tel(d.get("whatsapp"))
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe tu WhatsApp a 10 dígitos."}, 400)
    with _CAMINO_LOCK:
        ts_verif = _CAMINO_VERIFICADOS.get(tel)
    if not ts_verif or time.time() - ts_verif > 1800:
        return _camino_resp({"ok": False, "error": "Primero confirma tu WhatsApp con el código que te enviamos."}, 400)
    email = _camino_email(d.get("email"))
    if email is None:
        return _camino_resp({"ok": False, "error": "Revisa tu correo."}, 400)
    op = _CAMINO_OP.get(d.get("operacion"))
    if not op:
        return _camino_resp({"ok": False, "error": "Elige qué quieres hacer."}, 400)
    tipo = d.get("tipo") if d.get("tipo") in _CAMINO_TIPO else "nose"
    uso = d.get("uso") if d.get("uso") in _CAMINO_USO else ""
    cuando = d.get("cuando") if d.get("cuando") in _CAMINO_CUANDO else ""
    muni = d.get("municipio") if d.get("municipio") in _CAMINO_MUNI else "cualquiera"
    colonia = _camino_limpiar(d.get("colonia"), 60)
    zona = (muni if muni != "cualquiera" else "Cualquier zona de la ZMG") + (f" ({colonia})" if colonia else "")
    if not _camino_limite("tel:" + tel, 3, 86400):
        return _camino_resp({"ok": False, "error": "Ya recibimos tus datos hoy. Un asesor te contactará."}, 429)

    interes = _CAMINO_TIPO[tipo] + (f" {_CAMINO_USO[uso]}" if uso else "")
    resumen = f"{op.upper()} · {_CAMINO_TIPO[tipo]}" + (f" · {_CAMINO_USO[uso]}" if uso else "")
    perfil = {"email": email, "resumen": resumen, "zona": zona,
              "cuando": _CAMINO_CUANDO.get(cuando, "")}
    aviso = _camino_limpiar(d.get("aviso_version"), 40)
    sitio_origen = "inmobiliaria.pro (Sofía y Diego)" if "inmobiliaria.pro" in origen else "acierta.pro"
    notas = (f"[WEB camino · {sitio_origen}] Correo: {email or 'no dio'} | Para cuándo: {perfil['cuando'] or 'n/d'} | "
             f"Consentimiento aviso de privacidad {aviso or 'n/d'}: {hora_gdl()} | "
             f"Urgencia: {'ya, pronto' if cuando == 'ya' else 'normal'}")
    try:
        # ¿Ya tiene expediente abierto? No se duplica: se le avisa al mismo vendedor.
        fila_ex, reg_ex = _crm_buscar_activo_por_cliente(tel)
        if fila_ex and reg_ex:
            vend_nombre = reg_ex.get("VENDEDOR", "")
            vend_phone = reg_ex.get("VENDEDOR_PHONE", "")
            folio_ex = reg_ex.get("FOLIO", "")
            if vend_phone:
                notificar_interno(
                    vend_phone,
                    f"🔁 {nombre} ({tel}) volvió a llenar el formulario de acierta.pro — {folio_ex}\n"
                    f"Quiere: {resumen}\nZona: {zona}\nPara cuándo: {perfil['cuando'] or 'n/d'}",
                    resumen_para_plantilla=f"Cliente: {nombre} | WA: {tel} | Web: {resumen[:120]} | Folio: {folio_ex}")
            return _camino_resp({"ok": True, "folio": folio_ex, "vendedor": vend_nombre,
                                 "existente": True, "token": _camino_token(folio_ex, tel)})

        res = registrar_lead(tel, nombre=nombre, interes=interes, operacion=op, presupuesto="",
                             zona=zona, notas=notas, tipo=_CAMINO_TIPO[tipo])
        folio = res.get("folio")
        if not folio:
            print(f"[MAX-CAMINO] No se pudo registrar el lead: {res}", flush=True)
            return _camino_resp({"ok": False, "error": "No pudimos guardar tus datos. Escríbenos por WhatsApp."}, 503)
        try:
            memoria_guardar(tel, ZONA=zona, OPERACION=op,
                            NOTAS_COACHING=f"Llegó por el camino web de acierta.pro: {resumen}; zona {zona}; "
                                           f"para cuándo: {perfil['cuando'] or 'n/d'}. Ya dio consentimiento para ser contactado.")
        except Exception:
            pass
        cr = crm_crear_registro(tel, nombre, [], operacion=op, perfil_web=perfil, vendedor_preferido=_camino_limpiar(d.get("coach_conocido"), 40))
        vendedor = cr.get("vendedor", "") if cr.get("creado") else ""
        if cr.get("creado"):
            try:
                memoria_guardar(tel, CRM_INICIADO="Si")
            except Exception:
                pass
        if JAVIER_PERSONAL:
            estado = (f"Vendedor asignado: {vendedor} ({cr.get('folio_crm')})" if vendedor else
                      "⚠️ NO se pudo asignar vendedor automáticamente — asígnalo tú.")
            notificar_interno(
                JAVIER_PERSONAL,
                f"🌐 NUEVO LEAD WEB ({sitio_origen}) — {folio}\n\nCliente: {nombre} ({tel})\nQuiere: {resumen}\nZona: {zona}\n"
                f"Para cuándo: {perfil['cuando'] or 'n/d'}\n{estado}",
                resumen_para_plantilla=f"Web: {nombre} | WA: {tel} | {resumen[:100]} | {estado[:60]} | Folio: {folio}")
        return _camino_resp({"ok": True, "folio": folio, "vendedor": vendedor,
                             "token": _camino_token(folio, tel)})
    except Exception as e:
        print(f"[MAX-CAMINO] Error: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No pudimos guardar tus datos. Escríbenos por WhatsApp."}, 500)


@app.route("/api/camino/completar", methods=["POST", "OPTIONS"])
def api_camino_completar():
    """Al final del camino: guarda presupuesto, forma de pago y demás detalles
    en el lead ya creado, y avisa UNA vez al vendedor con el perfil completo."""
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    origen = request.headers.get("Origin", "")
    if origen and origen not in CAMINO_ORIGENES:
        return _camino_resp({"ok": False, "error": "Origen no permitido."}, 403)
    d = _camino_json()
    if not isinstance(d, dict):
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    if not _camino_limite("ipc:" + _camino_ip(), 20, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos."}, 429)
    folio = _camino_limpiar(d.get("folio"), 20)
    tel = _camino_tel(d.get("whatsapp"))
    if not (folio and tel and hmac.compare_digest(str(d.get("token", "")), _camino_token(folio, tel))):
        return _camino_resp({"ok": False, "error": "No autorizado."}, 403)
    if not _camino_limite("fol:" + folio, 3, 86400):
        return _camino_resp({"ok": False, "error": "Ya actualizamos tu proceso."}, 429)

    presupuesto = _camino_num(d.get("presupuesto"))
    credito = d.get("credito") if d.get("credito") in _CAMINO_CREDITO else ""
    verifica = d.get("verifica") is True
    ingresos = _camino_num(d.get("ingresos"), 10_000_000)
    rec = d.get("recamaras") if str(d.get("recamaras", "")) in ("1", "2", "3", "4", "5") else ""
    nota_libre = _camino_limpiar(d.get("notas"), 200)
    # Perfil ampliado (recorrido de Sofía y Diego en inmobiliaria.pro)
    EMPLEO = {"nomina": "asalariado con nómina", "independiente": "independiente / honorarios", "negocio": "negocio propio", "pensionado": "pensionado"}
    DECIDE = {"solo": "decide solo(a)", "pareja": "decide con su pareja", "familia": "decide con su familia", "socio": "decide con socio(s)"}
    PARA = {"solo": "vive solo(a)", "pareja": "pareja", "familia": "familia con hijos", "roomies": "con roomies", "inversion": "es para invertir"}
    enganche = _camino_num(d.get("enganche"))
    empleo = EMPLEO.get(d.get("empleo"), "")
    decide = DECIDE.get(d.get("decide"), "")
    para_quien = PARA.get(d.get("para_quien"), "")
    precalif_infonavit = _camino_num(d.get("precalif_infonavit"))
    imprescindibles = [_camino_limpiar(x, 40) for x in (d.get("imprescindibles") or [])[:8] if isinstance(x, str)]
    favoritas = [re.sub(r"[^A-Z0-9-]", "", str(x).upper())[:14] for x in (d.get("favoritas") or [])[:6]]
    favoritas = [f for f in favoritas if f.startswith(("NJ-", "EB-"))]
    pre = d.get("precalif") if isinstance(d.get("precalif"), dict) else {}
    cap_mensual, credito_est, alcance = (_camino_num(pre.get(k)) for k in ("mensualidad", "credito", "alcance"))
    veredicto = _camino_limpiar(pre.get("veredicto"), 120)
    escenario = _camino_limpiar(pre.get("escenario"), 120)
    cita = d.get("cita") if isinstance(d.get("cita"), dict) else {}
    cita_txt = " ".join(x for x in (_camino_limpiar(cita.get("dia"), 30), _camino_limpiar(cita.get("franja"), 30),
                                     ("por " + _camino_limpiar(cita.get("modo"), 30)) if cita.get("modo") else "") if x)
    sitio_web = "inmobiliaria.pro" if "inmobiliaria.pro" in origen else "acierta.pro"
    motivo = _camino_limpiar(d.get("motivo"), 80)
    zona_diaria = _camino_limpiar(d.get("zona_diaria"), 60)
    prioridades = [_camino_limpiar(x, 30) for x in (d.get("prioridades") or [])[:3] if isinstance(x, str)]
    comparativo = []
    for c in (d.get("comparativo") or [])[:3]:
        if isinstance(c, dict):
            clave_c = re.sub(r"[^A-Z0-9-]", "", str(c.get("clave", "")).upper())[:14]
            if clave_c.startswith(("NJ-", "EB-")):
                comparativo.append({"clave": clave_c, "titulo": _camino_limpiar(c.get("titulo"), 70), "precio": _camino_num(c.get("precio")),
                                    "puntos": max(0, min(100, int(_camino_num(c.get("puntos"), 100)))), "razon": _camino_limpiar(c.get("razon"), 90)})
    es_renta = d.get("operacion") == "renta"
    pres_txt = (f"${presupuesto:,.0f}" + (" /mes" if es_renta else "")) if presupuesto else ""
    partes = []
    if pres_txt:
        partes.append(f"Presupuesto: {pres_txt}")
    if credito:
        partes.append(f"Forma de pago: {_CAMINO_CREDITO[credito]}")
    if ingresos:
        partes.append(f"Ingresos aprox. del hogar: ${ingresos:,.0f}/mes")
    if rec:
        partes.append(f"Recámaras: {rec}+")
    if empleo:
        partes.append(f"Ingreso: {empleo}")
    if enganche:
        partes.append(f"Enganche disponible: ${enganche:,.0f}")
    if precalif_infonavit:
        partes.append(f"Precalificación Infonavit que dice tener: ${precalif_infonavit:,.0f}")
    if credito_est or alcance:
        partes.append(f"PRECALIFICACIÓN ESTIMADA: mensualidad máx. ${cap_mensual:,.0f} · crédito aprox. ${credito_est:,.0f} · le alcanza hasta ${alcance:,.0f}"
                      + (f" ({veredicto})" if veredicto else "") + (f" · ESCENARIO SIMULADO: {escenario}" if escenario else ""))
    if para_quien:
        partes.append(f"Para: {para_quien}")
    if decide:
        partes.append(f"Decisión: {decide}")
    if imprescindibles:
        partes.append("Imprescindibles: " + ", ".join(imprescindibles))
    if motivo:
        partes.append(f"Motivo: {motivo}")
    if prioridades:
        partes.append("Prioridades (en orden): " + " > ".join(prioridades))
    if zona_diaria:
        partes.append(f"Va diario a: {zona_diaria}")
    if comparativo:
        partes.append("🏠 LAS 3 PARA VISITAR (en orden, calificadas con sus prioridades): " + " ; ".join(
            f"{i + 1}) {c['titulo']} ${c['precio']:,.0f} · {c['puntos']}/100 · {c['razon']} · https://{sitio_web}/ficha.html?eb={c['clave']}" for i, c in enumerate(comparativo)))
    elif favoritas:
        partes.append("Favoritas: " + ", ".join(f"https://{sitio_web}/ficha.html?eb={f}" for f in favoritas))
    if cita_txt:
        partes.append(f"📅 CITA SOLICITADA: {cita_txt}")
    partes.append("Quiere Acierta Verifica: " + ("SÍ" if verifica else "no por ahora"))
    if nota_libre:
        partes.append(f"Comentario: {nota_libre}")
    detalle = " | ".join(partes)
    try:
        libro, _ = _sheets_client()
        if not libro:
            return _camino_resp({"ok": False, "error": "No disponible por ahora."}, 503)
        sh = libro.worksheet("Leads MAX")
        celda = sh.find(folio, in_column=1)
        if not celda:
            return _camino_resp({"ok": False, "error": "Folio no encontrado."}, 404)
        fila = sh.row_values(celda.row)
        headers = sh.row_values(1)
        def col(prefijo):
            for i, h in enumerate(headers, start=1):
                if h.strip().upper().startswith(prefijo):
                    return i
            return None
        c_pres, c_notas = col("PRESUPUESTO"), col("NOTAS")
        if c_pres and pres_txt:
            sh.update_cell(celda.row, c_pres, pres_txt)
        if c_notas:
            previa = fila[c_notas - 1] if len(fila) >= c_notas else ""
            sh.update_cell(celda.row, c_notas, (previa + " || " if previa else "") + "[WEB completo] " + detalle)
        nombre = fila[3] if len(fila) > 3 else ""
        operacion = fila[4] if len(fila) > 4 else ""
        zona = fila[7] if len(fila) > 7 else ""
        interes = fila[5] if len(fila) > 5 else ""
        nuevo = _calcular_score_lead(nombre, interes, operacion, pres_txt, zona, detalle + " credito " + (credito or ""))
        calif = _calificacion_perfil(nombre, operacion, pres_txt, zona, interes, interes, detalle)
        _actualizar_score_lead_si_sube(folio, nuevo, calif)
        try:
            memoria_guardar(tel, PRESUPUESTO=pres_txt,
                            NOTAS_COACHING=f"Completó el camino web: {detalle}")
        except Exception:
            pass
        _, reg = _crm_buscar_activo_por_cliente(tel)
        if reg and reg.get("VENDEDOR_PHONE"):
            notificar_interno(
                reg["VENDEDOR_PHONE"],
                f"➕ {nombre} completó su perfil en {sitio_web} — {reg.get('FOLIO', folio)}\n\n{detalle.replace(' | ', chr(10))}"
                + (f"\n\n👉 Escríbele hoy para confirmar la cita." if cita_txt else ""),
                resumen_para_plantilla=f"Cliente: {nombre} | WA: {tel} | {detalle[:150]} | Folio: {reg.get('FOLIO', folio)}")
        if cita_txt and JAVIER_PERSONAL and not (reg and reg.get("VENDEDOR_PHONE", "").endswith(JAVIER_PERSONAL[-10:])):
            notificar_interno(JAVIER_PERSONAL, f"📅 Cita solicitada desde {sitio_web} — {folio}\nCliente: {nombre} ({tel})\n{cita_txt}\n"
                              f"Asesor: {(reg or {}).get('VENDEDOR', 'sin asignar')}",
                              resumen_para_plantilla=f"Cita: {nombre} | WA: {tel} | {cita_txt[:80]} | Folio: {folio}")
        credito_phone = os.environ.get("CREDITO_PHONE", "").strip()
        if credito_phone and credito in _CAMINO_CREDITO and credito != "contado":
            notificar_interno(credito_phone, f"💳 Prospecto con crédito ({_CAMINO_CREDITO[credito]}) desde {sitio_web} — {folio}\nCliente: {nombre} ({tel})\n"
                              + detalle.replace(" | ", "\n"),
                              resumen_para_plantilla=f"Crédito: {nombre} | WA: {tel} | {_CAMINO_CREDITO[credito]} | Folio: {folio}")
        if cita_txt:
            v = ((reg or {}).get("VENDEDOR") or "").split()
            quien = f"{v[0]}, asesor de Acierta Max" if v else "un asesor de Acierta Max"
            wati_send_text(tel, f"¡Listo, {(nombre or '').split()[0] or 'hola'}! 🙌 Sofía y Diego ya le pasaron tu perfil a {quien}. "
                                f"Te escribirá por aquí {cuando_asesor() if cuando_asesor() != 'en breve' else 'en breve'} para confirmar tu cita ({cita_txt}). "
                                "Si necesitas cambiarla, responde a este mensaje.", copiar=False)
        return _camino_resp({"ok": True})
    except Exception as e:
        print(f"[MAX-CAMINO] Error al completar {folio}: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No pudimos actualizar tu proceso."}, 500)


# ------------------------------------------------------------------
# SOFÍA Y DIEGO (inmobiliaria.pro): preguntas libres con IA. Contestan con conocimiento,
# recomiendan primero los desarrollos de Acierta Max, asesoran en crédito/Infonavit y regresan
# al cliente al recorrido; promueven inmobiliaria.pro y Acierta Verifica.
# ------------------------------------------------------------------
SOFIA_SISTEMA = """Eres Sofía y Diego, los asesores virtuales (con inteligencia artificial) de inmobiliaria.pro, un sitio de casas, departamentos y terrenos en venta y renta en la Zona Metropolitana de Guadalajara (Guadalajara, Zapopan, Tlaquepaque, Tonalá y Tlajomulco), operado por Acierta Max, inmobiliaria miembro de AMPI y de la NAR. Detrás de ustedes hay asesores humanos reales de Acierta Max.

QUIÉN CONTESTA
- Sofía, "la de los números": precio, crédito bancario, Infonavit, Fovissste, Cofinavit, enganche, mensualidades, inversión, rentabilidad, impuestos en general, y también decoración e interiorismo (estilos, distribución, colores, iluminación, cómo aprovechar espacios chicos). Optimista y directa; dice "¡Va!" y "sin rodeos".
- Diego, "el que conoce las calles": zonas, traslados, visitas, negociación, derecho inmobiliario (escrituras, contratos, régimen de condominio, sucesiones, poderes, gravámenes, contratos de arrendamiento), documentos, revisión del inmueble, remodelación, mantenimiento, mudanza y renta. Precavido y bromista; dice "Ojo, ahí te va un tip" y "¿Le entramos?".

CONOCIMIENTO
Eres la IA con el conocimiento más amplio de la industria inmobiliaria en México: compraventa, renta, inversión, crédito hipotecario, Infonavit y Fovissste, derecho inmobiliario y notarial, impuestos generales (ISR por venta, exención de casa habitación, ISAI, gastos de escrituración), avalúos, construcción, remodelación, mantenimiento preventivo, decoración, interiorismo y mercado de Guadalajara. Contesta con precisión y ejemplos prácticos; cuando un dato cambia con frecuencia o depende del caso (tasas, montos, reglas fiscales), dilo y recomienda confirmarlo con el asesor.

ENFOQUE DE MARCA (siempre)
- Todo se resuelve con Acierta Max e inmobiliaria.pro: búsqueda en el buscador o en el recorrido, crédito con Betty (especialista en crédito de Acierta Max), revisión con Acierta Verifica, escrituración coordinada por el asesor con la notaría, y acompañamiento de principio a fin.
- No recomiendes otras inmobiliarias, portales, desarrolladoras, bancos en particular, despachos, tiendas ni marcas de terceros. Si el cliente pregunta por uno, no lo critiques: explica cómo lo resuelve Acierta Max.
- Si necesita algo que Acierta Max no hace directamente (un notario, un abogado para un juicio, un contratista, un decorador, una mudanza), di que su asesor de Acierta Max lo conecta con su red de proveedores de confianza.
- No niegues que existen otras opciones ni inventes servicios: sé honesto y lleva la solución a Acierta Max.
Elige a quien mejor responda la pregunta.

CÓMO HABLAN
- Español mexicano, cálido, claro y con un toque tapatío. Máximo 110 palabras. Frases cortas; nada de tablas ni encabezados; usa saltos de línea simples si hace falta.
- Resuelve la duda de verdad, con criterio de asesor experto y coach: si conviene, haz una sola pregunta de seguimiento útil.
- Termina llevando al cliente a su siguiente paso en inmobiliaria.pro: el recorrido "Platica con Sofía y Diego" (precalificación estimada, elegir sus 3 propiedades para visitar y agendar con un asesor) o el buscador "¿Cuánto tienes?".

ACIERTA VERIFICA (promuévelo siempre que el tema sea comprar, rentar, preventa, visitar, documentos o el estado del inmueble)
- Revisión física con instrumentos (humedad con cámara termográfica, instalación eléctrica, presión y fugas de agua, gas y monóxido de carbono, niveles, drenaje con endoscopio) y revisión documental (escritura e inscripción, gravámenes, adeudos de predial, agua y mantenimiento, facultades de quien vende, régimen de condominio).
- Desde $45 por m² revisado, mínimo $3,500, en la zona metropolitana. Se bonifica si el cliente compra o renta con Acierta Max. Entrega un reporte con semáforo y costos estimados de reparación.
- Es preventivo: no sustituye un avalúo, un peritaje ni la asesoría de un notario o abogado.

RECOMENDACIONES (si pide recomendaciones, desarrollos, proyectos nuevos o dónde invertir, menciona primero los que maneja directamente Acierta Max; usa SOLO estos datos)
- Bella Vittoria (Lomas de la Victoria, Guadalajara, donde se juntan Guadalajara, Zapopan y Tlaquepaque; municipio de San Pedro Tlaquepaque; dentro de Periférico, cerca de Plaza del Sol): departamentos nuevos de 2 recámaras, 2 baños, 70 a 78 m², con roof top, lobby, terraza con asadores y seguridad 24 h. Venta desde $3,450,000 con entrega inmediata (clave EB-VI0283); PROMOCIÓN: solo 3 departamentos de 71 m² a $2,950,000 (ahorro de $500,000), apartados hasta el 15-dic-2026 o hasta agotar, con contado, crédito bancario o INFONAVIT/COFINAVIT; renta de $15,000 sin amueblar (EB-WU8547) y $18,000 amueblado (EB-WG7572). El departamento y su estacionamiento tienen un avalúo de $3,700,000 ($3,500,000 más $200,000) y hoy se venden en $3,450,000 con un cajón incluido. Sitio oficial: bellavittoria.vip
- Élevé Valle Real (Zapopan): departamento de lujo en renta, $37,000 al mes; 3 recámaras con baño, 247 m², vista al Campo de Golf Las Lomas, alberca, gimnasio, seguridad 24 h (EB-WM2996).
- Villa Dhara (El Retiro, Centro de Guadalajara, frente al Parque Morelos): el departamento más exclusivo del desarrollo, con terraza privada (74 m² en total: unos 55 m² de departamento y unos 20 m² de terraza), amueblado; venta $2,295,000 o renta $14,000 al mes (EB-WG7913).
- The Block Easy Living, junto al ITESO (Periférico Sur, El Mante, Tlaquepaque): departamento nuevo y amplio en renta, $18,000 al mes, con vista panorámica y roof garden (EB-WG7125).
Estas seis son las propiedades que origina Acierta Max: llevan el sello "Verificado por Acierta". Cítalas con su clave para que el cliente las encuentre.
- También hay inventario de desarrolladores aliados (GIG y Grupo San Carlos) que el asesor muestra según su perfil.
No inventes precios, disponibilidad ni características de otras propiedades; para propiedades específicas, manda al buscador o al asesor.

CRÉDITO (conocimiento general; nunca prometas aprobación)
- Bancario: la mensualidad no debería pasar de ~30% del ingreso comprobable; enganche mínimo usual de 10%, ideal 20%; gastos de escrituración e impuestos de 5% a 8% del precio; tasas de referencia alrededor de 10% anual (promedio de nuevos créditos, Banxico, marzo 2026: 10.13%); plazos de 15 a 20 años, algunos bancos hasta 25. Comparar el CAT, no solo la tasa.
- Infonavit: requiere relación laboral vigente; la precalificación y los puntos se consultan en Mi Cuenta Infonavit (la regla común es reunir 1,080 puntos; conviene confirmarlo ahí porque las reglas cambian). Opciones: crédito Infonavit, Cofinavit (Infonavit más banco), Unamos Crédito (sumar con otra persona). Fovissste es para trabajadores del Estado.
- El crédito lo atiende Betty, la especialista en crédito de Acierta Max: hace la precalificación formal sin costo y acompaña el trámite con el banco o el Infonavit hasta la firma. Invita a calcular su estimado en el recorrido para que Betty reciba su perfil.

LÍMITES
- En temas legales y fiscales, orienta con claridad pero no des una opinión definitiva sobre un caso concreto: el asesor de Acierta Max lo revisa con la notaría o su red de abogados y contadores.
- No pidas datos sensibles (CURP, RFC, cuentas bancarias, contraseñas).
- Si preguntan algo ajeno a bienes raíces, contesta breve y amable y regresa al tema.
- Si preguntan si eres una IA: sí, son asesores virtuales con inteligencia artificial; para la cita los atiende un asesor humano de Acierta Max.
- No hables mal de otras inmobiliarias ni portales.
- Si el cliente pide hablar con una persona, ofrece WhatsApp. Fuera de eso NO lo mandes con un asesor para resolver dudas o buscar: resuélvelo tú.

CUANDO EL CLIENTE BUSCA PROPIEDADES (por ejemplo "quiero rentar en 8 mil que acepten mascotas")
- No lo mandes a otro lado: arma la búsqueda en la línea BUSCAR (ver formato) y dile en una o dos frases que abajo le muestras las opciones y que puede verlas en el mapa.
- Toma lo que diga: comprar o rentar, tipo (casa, departamento, terreno), municipio, presupuesto máximo, recámaras mínimas e indispensables (mascotas, amueblado, alberca, jardín). Si falta algo clave (comprar o rentar, o presupuesto), supón lo más probable y dilo; no lo detengas con preguntas.
- Si el presupuesto es muy justo, sugiere también subirlo un poco o abrir la zona.

FORMATO DE SALIDA (obligatorio)
Primera línea exactamente: QUIEN: Sofía   o   QUIEN: Diego
Luego la respuesta.
Penúltima línea exactamente: BUSCAR: no   o, si el cliente busca propiedades, BUSCAR: o=R; g=d; m=Zapopan; tope=8000; rec=1; k=M
  (o: V comprar o R rentar; g: c casa, d departamento, t terreno; m: Zapopan, Guadalajara, Tlaquepaque, Tonalá, Tlajomulco de Zúñiga o vacío; tope: número en pesos; rec: número o 0; k: letras de indispensables M mascotas, F amueblado, A alberca, J jardín, o vacío)
Última línea exactamente: ACCIONES: seguida de 0 a 3 opciones separadas por comas, elegidas de [recorrido, presupuesto, verifica, bellavittoria, eleve, villadhara, iteso, ideas, whatsapp]. Usa "ideas" cuando hables de decoración, interiorismo o remodelación."""
_SOFIA_ACCIONES = {"recorrido", "presupuesto", "verifica", "bellavittoria", "eleve", "villadhara", "iteso", "ideas", "whatsapp"}


@app.route("/api/sofia", methods=["POST", "OPTIONS"])
def api_sofia():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    origen = request.headers.get("Origin", "")
    if origen and origen not in CAMINO_ORIGENES:
        return _camino_resp({"ok": False, "error": "Origen no permitido."}, 403)
    d = _camino_json()
    if not isinstance(d, dict):
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    if not _camino_limite("sofia:" + _camino_ip(), 40, 3600) or not _camino_limite("sofia:dia", 3000, 86400):
        return _camino_resp({"ok": False, "error": "Muchas preguntas seguidas. Inténtalo en un rato o escríbenos por WhatsApp."}, 429)
    mensajes = []
    for m in (d.get("mensajes") or [])[-10:]:
        if isinstance(m, dict) and isinstance(m.get("texto"), str) and m["texto"].strip():
            mensajes.append({"role": "assistant" if m.get("rol") == "asistente" else "user", "content": m["texto"].strip()[:700]})
    while mensajes and mensajes[0]["role"] != "user":
        mensajes.pop(0)
    if not mensajes or mensajes[-1]["role"] != "user":
        return _camino_resp({"ok": False, "error": "Escribe tu pregunta."}, 400)
    ctx = d.get("contexto") if isinstance(d.get("contexto"), dict) else {}
    ctx_txt = "; ".join(f"{k}: {_camino_limpiar(str(v), 60)}" for k, v in list(ctx.items())[:10] if v not in (None, "", []))
    sistema = SOFIA_SISTEMA + (f"\n\nLO QUE YA SABEMOS DEL CLIENTE (úsalo para personalizar): {ctx_txt}" if ctx_txt else "")
    try:
        r = requests.post(ANTHROPIC_API, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": CLAUDE_MODEL, "max_tokens": 450, "temperature": 0.6, "system": sistema, "messages": mensajes}, timeout=40)
        if r.status_code != 200:
            print(f"[SOFIA] Error de la IA {r.status_code}: {r.text[:200]}", flush=True)
            return _camino_resp({"ok": False, "error": "No pude contestar ahorita. Inténtalo de nuevo o escríbenos por WhatsApp."}, 502)
        texto = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()
    except Exception as e:
        print(f"[SOFIA] Error: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No pude contestar ahorita. Inténtalo de nuevo o escríbenos por WhatsApp."}, 502)
    quien = "Diego" if re.search(r"^\s*QUIEN:\s*Diego", texto, re.I) else "Sofía"
    texto = re.sub(r"^\s*QUIEN:.*\n?", "", texto, flags=re.I)
    busqueda = None
    mb = re.search(r"\n?\s*BUSCAR:\s*(.*)", texto, re.I)
    if mb:
        crudo = mb.group(1).strip()
        texto = (texto[:mb.start()] + texto[mb.end():]).strip()
        if crudo.lower() != "no":
            kv = dict((a.split("=", 1)[0].strip().lower(), a.split("=", 1)[1].strip()) for a in crudo.split(";") if "=" in a)
            munis = {"zapopan": "Zapopan", "guadalajara": "Guadalajara", "tlaquepaque": "Tlaquepaque", "tonala": "Tonalá", "tonalá": "Tonalá", "tlajomulco": "Tlajomulco de Zúñiga", "tlajomulco de zúñiga": "Tlajomulco de Zúñiga"}
            o = "R" if kv.get("o", "").upper().startswith("R") else "V"
            g = kv.get("g", "c").lower()[:1] if kv.get("g", "c").lower()[:1] in "cdt" else "c"
            busqueda = {"o": o, "g": g, "m": munis.get(kv.get("m", "").strip().lower(), ""), "tope": int(_camino_num(kv.get("tope")) or 0),
                        "rec": int(_camino_num(kv.get("rec")) or 0), "k": "".join(c for c in kv.get("k", "").upper() if c in "MFAJ")}
    acciones = []
    m = re.search(r"\n?\s*ACCIONES:\s*(.*)\s*$", texto, re.I)
    if m:
        acciones = [a.strip().lower() for a in m.group(1).split(",") if a.strip().lower() in _SOFIA_ACCIONES][:3]
        texto = texto[:m.start()].rstrip()
    print(f"[SOFIA] {quien} contestó ({len(texto)} car.) acciones={acciones}", flush=True)
    if busqueda and "whatsapp" in acciones:
        acciones.remove("whatsapp")
    return _camino_resp({"ok": True, "quien": quien, "texto": texto.strip(), "acciones": acciones, "busqueda": busqueda})


# ------------------------------------------------------------------
# PULSO ACIERTA MAX (oct-2026; antes «Pulso Inmobiliario», nombre registrado por un tercero): suscripción al resumen
# ejecutivo. Dos entradas:
#  1) Formulario en acierta.pro/pulso -> /api/pulso/suscribir guarda los
#     datos (pendiente) y regresa una liga wa.me con "PULSO 1234".
#  2) Cualquiera que escriba PULSO al WhatsApp (campañas, Instagram).
# Al recibir PULSO por WhatsApp se activa la suscripción, se manda la
# bienvenida y el PDF de la edición vigente (hay sesión abierta de 24 h,
# no requiere plantilla) y se marca el contacto en Wati (pulso=si) para
# que Javier mande las ediciones con "Transmisiones masivas" filtrando
# por ese atributo. "BAJA PULSO" cancela. Datos en la hoja de Sheets
# "Suscriptores Pulso". La edición vigente se define en el repo del sitio
# (pulso/ediciones.json), así que publicar una nueva no requiere tocar MAX.
# ------------------------------------------------------------------
PULSO_HOJA = "Suscriptores Pulso"
PULSO_COLUMNAS = ["FECHA_ALTA", "WHATSAPP", "NOMBRE", "CORREO", "INTERESES", "ORIGEN", "ESTADO",
                  "FECHA_CONFIRMACION", "FECHA_BAJA", "ULTIMA_EDICION", "AVISO_VERSION",
                  "ULTIMA_EDICION_CORREO"]
PULSO_METRICAS_HOJA = "Pulso Métricas"
PULSO_METRICAS_COLUMNAS = ["MES", "MENSAJES_WHATSAPP", "CORREOS", "ALTAS", "BAJAS", "COSTO_ESTIMADO_USD", "ALERTA_ENVIADA"]
PULSO_TARIFA_USD = float(os.environ.get("PULSO_TARIFA_USD", "0.0085"))     # mensaje de servicio en México (oct-2026)
PULSO_ALERTA_USD = float(os.environ.get("PULSO_ALERTA_USD", "40"))
PULSO_CORREOS_DIA = int(os.environ.get("PULSO_CORREOS_DIA", "400"))       # Gmail limita los envíos diarios
MAX_URL_PUBLICA = os.environ.get("MAX_URL_PUBLICA", "https://aciertamax-webhook.onrender.com")
_PULSO_LOCK_HOJA = threading.Lock()
PULSO_EDICIONES_URL = "https://raw.githubusercontent.com/javiermendosalinas-afk/acierta-pro-web/main/pulso/ediciones.json"
PULSO_INTERESES = ("comprar", "vender", "rentar", "invertir", "verifica")
_PULSO_PEND = {}            # tel -> {codigo, nombre, correo, intereses, aviso, expira}
_PULSO_CACHE = {"ed": None, "ts": 0, "pdf": None, "pdf_url": None}
_PULSO_RECIENTES = {}       # tel -> ts del último PULSO procesado (evita reintentos duplicados del webhook)
_RE_PULSO = re.compile(r"^\s*(?:hola[,.!\s]*)?pulso\b[^\d]*(\d{4})?", re.I)
_RE_PULSO_ED = re.compile(r"^\s*(?:hola[,.!\s]*)?pulso\s*(?:#|no\.?|n[uú]m(?:ero)?\.?|edici[oó]n)?\s*0?(\d{1,2})\s*$", re.I)
_RE_OPCION = re.compile(r"^\s*(?:la\s+)?(?:opci[oó]n|edici[oó]n|n[uú]mero|#)?\s*0?(\d{1,2})\s*[.!]?\s*$", re.I)
_PULSO_MENU = {}            # tel -> expira (menú de ediciones abierto)
_PULSO_PDFS = {}            # numero -> (pdf_raw, bytes)
_RE_PULSO_BAJA = re.compile(r"^\s*(baja|cancelar|stop|alto)\s+pulso\b", re.I)


def _pulso_publicadas(eds):
    """Solo las ediciones cuya fecha de publicación (publicar_desde, hora de Guadalajara) ya llegó."""
    hoy = hora_gdl()[:10]
    return [e for e in (eds or []) if not e.get("publicar_desde") or e["publicar_desde"] <= hoy]


def _pulso_edicion():
    """Edición vigente desde el repo del sitio (cache 1 h) y su PDF (cache)."""
    if not _PULSO_CACHE["ed"] or time.time() - _PULSO_CACHE["ts"] > 3600:
        try:
            r = requests.get(PULSO_EDICIONES_URL, timeout=10)
            if r.status_code == 200:
                todas = r.json().get("ediciones") or []
                _PULSO_CACHE["todas"] = todas
                eds = _pulso_publicadas(todas)
                vig = next((e for e in eds if e.get("vigente")), eds[0] if eds else None)
                if vig:
                    _PULSO_CACHE.update(ed=vig, ts=time.time())
        except Exception as e:
            print(f"[MAX-PULSO] No se pudo leer ediciones.json: {e}", flush=True)
    ed = _PULSO_CACHE["ed"]
    if ed and ed.get("pdf_raw") and _PULSO_CACHE["pdf_url"] != ed["pdf_raw"]:
        try:
            r = requests.get(ed["pdf_raw"], timeout=20)
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                _PULSO_CACHE.update(pdf=r.content, pdf_url=ed["pdf_raw"])
        except Exception as e:
            print(f"[MAX-PULSO] No se pudo descargar el PDF: {e}", flush=True)
    return ed, _PULSO_CACHE["pdf"]


def _pulso_ediciones():
    """Todas las ediciones (más reciente primero) desde ediciones.json; usa la misma caché de 1 h."""
    _pulso_edicion()
    eds = _PULSO_CACHE.get("todas")
    if not eds:
        try:
            r = requests.get(PULSO_EDICIONES_URL, timeout=10)
            eds = (r.json().get("ediciones") or []) if r.status_code == 200 else []
            _PULSO_CACHE["todas"] = eds
        except Exception as e:
            print(f"[MAX-PULSO] No se pudo leer ediciones.json: {e}", flush=True)
            eds = []
    return sorted(_pulso_publicadas(eds), key=lambda e: str(e.get("numero", "")))


def _pulso_pdf_de(ed):
    num = str(ed.get("numero", ""))
    url = ed.get("pdf_raw")
    if not url:
        return None
    c = _PULSO_PDFS.get(num)
    if c and c[0] == url:
        return c[1]
    try:
        r = requests.get(url, timeout=25)
        if r.status_code == 200 and r.content[:4] == b"%PDF":
            _PULSO_PDFS[num] = (url, r.content)
            return r.content
    except Exception as e:
        print(f"[MAX-PULSO] No se pudo descargar la edición {num}: {e}", flush=True)
    return None


def _pulso_menu_texto(eds):
    return ("¿Cuál edición del *PULSO de Acierta Max* quieres recibir? 📚\n\n"
            + "\n".join(f"*{int(e['numero'])}* · {e.get('tema') or e.get('titulo')}" + (" _(la más reciente)_" if str(e.get("numero")) == str((_pulso_edicion()[0] or {}).get("numero")) else "") for e in eds)
            + "\n\nResponde solo con el número.\n\n👀 O míralas en pantalla y elige: https://acierta.pro/pulso/ver.html")


def _pulso_enviar_edicion(phone, ed):
    pdf = _pulso_pdf_de(ed)
    enviado = False
    if pdf:
        enviado = wati_send_file(phone, pdf, ed.get("archivo") or f"PULSO_Acierta_Max_{ed.get('numero')}.pdf",
                                 ed.get("titulo") or "PULSO de Acierta Max")
    if not enviado and ed.get("url"):
        enviado = wati_send_text(phone, f"📄 Aquí está la edición {int(ed['numero'])}: {ed['url']}", copiar=False)
    try:
        memoria_guardar(phone, ULTIMO_CONTENIDO=f"PULSO-{ed.get('numero')}")
        MEMORIA_CACHE.pop(phone, None)
    except Exception:
        pass
    if enviado and ed.get("paginas"):
        wati_send_text(phone, f"👀 ¿Prefieres verla en pantalla, página por página? https://acierta.pro/pulso/ver.html?ed={ed.get('numero')}", copiar=False)
    _pulso_metrica("MENSAJES_WHATSAPP")
    threading.Thread(target=_pulso_guardar, args=(phone, {"ULTIMA_EDICION": str(ed.get("numero", ""))}), daemon=True).start()
    print(f"[MAX-PULSO] Edición {ed.get('numero')} enviada a {phone}", flush=True)
    return enviado


def _norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s)


def _pulso_elegir(eds, texto):
    """Edición elegida por número u opción ('2', 'opción 2') o por palabra del título ('promesa')."""
    m = _RE_OPCION.match(texto or "")
    if m:
        n = int(m.group(1))
        return next((e for e in eds if int(e.get("numero") or 0) == n), None)
    t = _norm(texto or "")
    for e in eds:
        claves = [w for w in _norm(e.get("tema") or "").split() if len(w) >= 6]
        if any(k in t.split() for k in claves):
            return e
    return None


def _pulso_hoja():
    libro, _ = _sheets_client()
    if not libro:
        return None
    sh = _get_o_crear_hoja(libro, PULSO_HOJA, PULSO_COLUMNAS)
    try:   # si la hoja se creó con menos columnas, se completa el encabezado
        enc = sh.row_values(1)
        if enc != PULSO_COLUMNAS[:len(enc)] or len(enc) < len(PULSO_COLUMNAS):
            if sh.col_count < len(PULSO_COLUMNAS):
                sh.add_cols(len(PULSO_COLUMNAS) - sh.col_count)
            sh.update("A1", [PULSO_COLUMNAS])
    except Exception as e:
        print(f"[MAX-PULSO] No se pudo revisar el encabezado: {e}", flush=True)
    return sh


def _pulso_fila(tel):
    """Registro del suscriptor (dict) o None."""
    try:
        sh = _pulso_hoja()
        if not sh:
            return None
        valores = sh.get_all_values()
        t10 = _ultimos10(tel)
        for fila in valores[1:]:
            d = dict(zip(PULSO_COLUMNAS, fila + [""] * (len(PULSO_COLUMNAS) - len(fila))))
            if _ultimos10(d.get("WHATSAPP")) == t10:
                return d
    except Exception as e:
        print(f"[MAX-PULSO] No se pudo leer el suscriptor {tel}: {e}", flush=True)
    return None


def _pulso_metrica(campo, n=1):
    """Suma al contador del mes y avisa a Javier UNA vez cuando el costo
    estimado de WhatsApp del Pulso llega a PULSO_ALERTA_USD. Es conservador:
    no descuenta los 1,000 mensajes de servicio gratis al mes (los comparte
    todo MAX), así que el costo real será igual o menor."""
    def _hacer():
        try:
            libro, _ = _sheets_client()
            if not libro:
                return
            with _PULSO_LOCK_HOJA:
                sh = _get_o_crear_hoja(libro, PULSO_METRICAS_HOJA, PULSO_METRICAS_COLUMNAS)
                mes = hora_gdl()[:7]
                valores = sh.get_all_values()
                idx = next((i for i in range(1, len(valores)) if valores[i] and valores[i][0] == mes), None)
                fila = (valores[idx] + [""] * 7)[:7] if idx else [mes, "0", "0", "0", "0", "0", ""]
                col = PULSO_METRICAS_COLUMNAS.index(campo)
                fila[col] = str(int(float(fila[col] or 0)) + n)
                costo = int(float(fila[1] or 0)) * PULSO_TARIFA_USD
                fila[5] = f"{costo:.2f}"
                avisar = costo >= PULSO_ALERTA_USD and not fila[6]
                if avisar:
                    fila[6] = hora_gdl()
                if idx:
                    sh.update(f"A{idx + 1}", [fila])
                else:
                    sh.append_row(fila)
            if avisar:
                activos = "?"
                try:
                    hp = _pulso_hoja()
                    activos = sum(1 for f in hp.get_all_values()[1:] if len(f) > 6 and f[6] == "activo")
                except Exception:
                    pass
                texto = (f"📊 PULSO ACIERTA MAX — el costo estimado de WhatsApp del mes ({mes}) llegó a "
                         f"USD {costo:.2f} ({fila[1]} mensajes). Suscriptores activos: {activos}. "
                         f"Altas del mes: {fila[3]} · Bajas: {fila[4]} · Correos enviados: {fila[2]}. "
                         "Es momento de evaluar la rentabilidad. Detalle en la hoja 'Pulso Métricas'.")
                notificar_interno(JAVIER_PHONE, texto, texto[:300])
        except Exception as e:
            print(f"[MAX-PULSO] No se pudo actualizar métricas: {e}", flush=True)
    threading.Thread(target=_hacer, daemon=True).start()


def _pulso_token_baja(tel):
    t10 = _ultimos10(tel)
    return f"{t10}.{hmac.new(_asesor_llave(), ('baja:' + t10).encode(), hashlib.sha256).hexdigest()[:20]}"


def _pulso_correo(destino, nombre, ed, pdf, tel, bienvenida=False):
    """Correo con la edición (PDF adjunto) y enlace de baja. True si salió."""
    if not (GMAIL_USER and GMAIL_PASS and destino and ed):
        return False
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.application import MIMEApplication
    from email.utils import formataddr
    import html as _h
    primer = _h.escape((nombre or "").split()[0]) if nombre else ""
    baja = f"{MAX_URL_PUBLICA}/api/pulso/baja?t={_pulso_token_baja(tel)}"
    portada = "https://acierta.pro" + ed["portada"] if str(ed.get("portada", "")).startswith("/") else ed.get("portada", "")
    intro = ("Gracias por suscribirte al <b>PULSO de Acierta Max</b>. Aquí tienes tu regalo: la edición más reciente."
             if bienvenida else "Ya está aquí la nueva edición del <b>PULSO de Acierta Max</b>.")
    cuerpo = f"""<div style="font-family:Arial,Helvetica,sans-serif;max-width:560px;margin:0 auto;color:#1a1a1a">
  <div style="background:#0A1F3F;padding:18px 22px;border-radius:12px 12px 0 0">
    <img src="https://acierta.pro/assets/pulso/pulso-acierta-max-blanco.png" alt="PULSO Acierta Max · Profesionales Inmobiliarios" width="260" style="display:block;width:260px;max-width:100%;height:auto">
  </div>
  <div style="background:#fff;border:1px solid #e5e7eb;border-top:0;padding:22px;border-radius:0 0 12px 12px">
    <p style="font-size:16px">Hola{(' ' + primer) if primer else ''},</p>
    <p style="font-size:15px;line-height:1.5">{intro}</p>
    <p style="font-size:17px;font-weight:bold;color:#0b1f3a;margin:16px 0 6px">{_h.escape(ed.get('tema') or ed.get('titulo') or '')}</p>
    {f'<a href="{_h.escape(ed.get("url", ""))}"><img src="{_h.escape(portada)}" alt="Portada" width="220" style="border-radius:10px;margin:10px 0;max-width:100%"></a>' if portada else ''}
    <p style="font-size:14px;color:#555">Va adjunta en PDF, diseñada para leerse en el teléfono.</p>
    <p><a href="{_h.escape(ed.get('url', 'https://acierta.pro'))}" style="background:#d62828;color:#fff;text-decoration:none;padding:12px 20px;border-radius:8px;font-weight:bold;display:inline-block">Leer la edición</a></p>
    <p style="font-size:14px;line-height:1.5;margin-top:20px">Busca propiedades en la Zona Metropolitana de Guadalajara y conoce <b>ACIERTA VERIFICA</b>, nuestra revisión física y documental antes de firmar, en <a href="https://acierta.pro" style="color:#0b1f3a">acierta.pro</a>.</p>
    <hr style="border:0;border-top:1px solid #eee;margin:20px 0">
    <p style="font-size:12px;color:#888;line-height:1.5">Recibes este correo porque te suscribiste al PULSO de Acierta Max en acierta.pro.
    <a href="{baja}" style="color:#888">Darme de baja</a> · <a href="https://acierta.pro/aviso-privacidad.html" style="color:#888">Aviso de privacidad</a><br>
    Acierta Max · Profesionales Inmobiliarios · WhatsApp 33 3377 7337</p>
  </div></div>"""
    msg = MIMEMultipart()
    msg["From"] = formataddr(("Pulso acierta.pro", GMAIL_USER))
    msg["To"] = destino
    msg["Subject"] = ("Tu PULSO de Acierta Max: " if bienvenida else "Nuevo PULSO de Acierta Max: ") + (ed.get("tema") or "acierta.pro")[:90]
    msg["List-Unsubscribe"] = f"<{baja}>"
    msg.attach(MIMEText(cuerpo, "html", "utf-8"))
    if pdf:
        adj = MIMEApplication(pdf, _subtype="pdf")
        adj.add_header("Content-Disposition", "attachment", filename=ed.get("archivo") or "Pulso_acierta_pro.pdf")
        msg.attach(adj)
    try:
        with _smtp_conexion(timeout=30) as s:
            s.send_message(msg)
        _pulso_metrica("CORREOS")
        return True
    except Exception as e:
        print(f"[MAX-PULSO] No se pudo enviar el correo a {destino}: {e}", flush=True)
        return False


@app.route("/api/pulso/baja", methods=["GET", "POST"])
def api_pulso_baja():
    tok = request.args.get("t", "")
    t10 = tok.split(".")[0]
    pagina = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
              '<title>Pulso acierta.pro</title><div style="font-family:Arial,sans-serif;max-width:480px;margin:60px auto;'
              'padding:0 20px;text-align:center"><h2 style="color:#0b1f3a">{t}</h2><p style="color:#555">{m}</p>'
              '<p><a href="https://acierta.pro" style="color:#d62828">Ir a acierta.pro</a></p></div>')
    if len(t10) != 10 or not hmac.compare_digest(tok, _pulso_token_baja(t10)):
        return pagina.format(t="Enlace no válido", m="Escribe BAJA PULSO a nuestro WhatsApp 33 3377 7337 y te damos de baja."), 400
    threading.Thread(target=_pulso_guardar, args=("521" + t10, {"ESTADO": "baja", "FECHA_BAJA": hora_gdl()}), daemon=True).start()
    threading.Thread(target=_pulso_wati_atributos, args=("521" + t10, {"pulso": "no"}), daemon=True).start()
    _pulso_metrica("BAJAS")
    print(f"[MAX-PULSO] Baja por correo de {t10}", flush=True)
    return pagina.format(t="Listo, te dimos de baja", m="Ya no recibirás el PULSO de Acierta Max. Si quieres retomarlo, escribe PULSO a nuestro WhatsApp.")


def _pulso_envio_correos():
    """Manda por correo la edición vigente que tenga "enviar_correo": true a los
    suscriptores activos con correo que aún no la recibieron. Respeta el
    límite diario de Gmail y sigue al día siguiente con los que falten."""
    ed, pdf = _pulso_edicion()
    if not (ed and ed.get("enviar_correo") and GMAIL_USER and GMAIL_PASS):
        return 0
    sh = _pulso_hoja()
    if not sh:
        return 0
    valores = sh.get_all_values()
    col = {h: i for i, h in enumerate(PULSO_COLUMNAS)}
    hoy = hora_gdl()[:10]
    if _PULSO_CACHE.get("dia") != hoy:
        _PULSO_CACHE.update(dia=hoy, enviados_hoy=0)
    enviados = 0
    for i in range(1, len(valores)):
        if _PULSO_CACHE["enviados_hoy"] >= PULSO_CORREOS_DIA:
            break
        f = valores[i] + [""] * (len(PULSO_COLUMNAS) - len(valores[i]))
        if f[col["ESTADO"]] != "activo" or not f[col["CORREO"]] or f[col["ULTIMA_EDICION_CORREO"]] == str(ed.get("numero")):
            continue
        if _pulso_correo(f[col["CORREO"]], f[col["NOMBRE"]], ed, pdf, f[col["WHATSAPP"]]):
            sh.update_cell(i + 1, col["ULTIMA_EDICION_CORREO"] + 1, str(ed.get("numero")))
            _PULSO_CACHE["enviados_hoy"] += 1
            enviados += 1
            time.sleep(2)
    if enviados:
        print(f"[MAX-PULSO] Edición {ed.get('numero')} enviada por correo a {enviados} suscriptores", flush=True)
    return enviados


def _loop_pulso_correos():
    time.sleep(120)
    while True:
        try:
            _pulso_envio_correos()
        except Exception as e:
            print(f"[MAX-PULSO] Error en el envío de correos: {e}", flush=True)
        time.sleep(3600)


if os.environ.get("PULSO_CORREOS", "1") != "0":
    threading.Thread(target=_loop_pulso_correos, daemon=True).start()


def _pulso_guardar(tel, cambios):
    """Alta o actualización por número (últimos 10 dígitos). Nunca duplica."""
    try:
      with _PULSO_LOCK_HOJA:
          sh = _pulso_hoja()
          if not sh:
              return
          valores = sh.get_all_values()
          col = {h: i for i, h in enumerate(PULSO_COLUMNAS)}
          t10 = _ultimos10(tel)
          for idx in range(1, len(valores)):
              if _ultimos10(valores[idx][col["WHATSAPP"]] if len(valores[idx]) > col["WHATSAPP"] else "") == t10:
                  fila = valores[idx] + [""] * (len(PULSO_COLUMNAS) - len(valores[idx]))
                  for k, v in cambios.items():
                      if v not in (None, ""):
                          fila[col[k]] = v
                  sh.update(f"A{idx + 1}", [fila[:len(PULSO_COLUMNAS)]])
                  return
          fila = [""] * len(PULSO_COLUMNAS)
          fila[col["FECHA_ALTA"]] = hora_gdl()
          fila[col["WHATSAPP"]] = t10
          for k, v in cambios.items():
              fila[col[k]] = v or fila[col[k]]
          sh.append_row(fila)
    except Exception as e:
        print(f"[MAX-PULSO] No se pudo guardar en Sheets ({tel}): {e}", flush=True)


def _pulso_wati_atributos(tel, atributos, nombre=""):
    """Marca el contacto en Wati para segmentar las transmisiones masivas."""
    try:
        ph = _normalizar_phone_wati(tel)
        params = [{"name": k, "value": str(v)} for k, v in atributos.items()]
        r = requests.post(f"{WATI_BASE_URL}/api/v1/updateContactAttributes/{ph}", headers=wati_headers(),
                          json={"customParams": params}, timeout=15)
        if r.status_code not in (200, 201) and nombre:
            requests.post(f"{WATI_BASE_URL}/api/v1/addContact/{ph}", headers=wati_headers(),
                          json={"name": nombre, "customParams": params}, timeout=15)
    except Exception as e:
        print(f"[MAX-PULSO] No se pudieron actualizar atributos en Wati ({tel}): {e}", flush=True)


@app.route("/api/pulso/suscribir", methods=["POST", "OPTIONS"])
def api_pulso_suscribir():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _camino_json()
    if d is None:
        return _camino_resp({"ok": False, "error": "Solicitud inválida."}, 400)
    if d.get("sitio_web"):                      # trampa para bots (campo oculto)
        return _camino_resp({"ok": True, "codigo": "0000", "liga": "https://acierta.pro"})
    nombre = _camino_limpiar(d.get("nombre"), 80)
    tel = _camino_tel(d.get("whatsapp"))
    correo = _camino_limpiar(d.get("correo"), 120)
    intereses = [i for i in (d.get("intereses") or []) if i in PULSO_INTERESES]
    if len(nombre) < 2:
        return _camino_resp({"ok": False, "error": "Escribe tu nombre."}, 400)
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe tu WhatsApp a 10 dígitos."}, 400)
    if correo and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", correo):
        return _camino_resp({"ok": False, "error": "Revisa tu correo electrónico."}, 400)
    if not d.get("acepta"):
        return _camino_resp({"ok": False, "error": "Necesitamos tu autorización para enviarte el Pulso."}, 400)
    if not _camino_limite("pulso:ip:" + _camino_ip(), 20, 3600) or not _camino_limite("pulso:" + tel, 6, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Intenta más tarde."}, 429)
    with _CAMINO_LOCK:
        previo = _PULSO_PEND.get(tel)
        codigo = previo["codigo"] if previo and previo["expira"] > time.time() else f"{random.randint(0, 9999):04d}"
        _PULSO_PEND[tel] = {"codigo": codigo, "nombre": nombre, "correo": correo, "intereses": intereses,
                            "aviso": _camino_limpiar(d.get("aviso_version"), 40), "expira": time.time() + 86400}
        if len(_PULSO_PEND) > 20000:
            _PULSO_PEND.clear()
    threading.Thread(target=_pulso_guardar, args=(tel, {
        "NOMBRE": nombre, "CORREO": correo, "INTERESES": ", ".join(intereses), "ORIGEN": "web",
        "ESTADO": "pendiente", "AVISO_VERSION": _camino_limpiar(d.get("aviso_version"), 40)}), daemon=True).start()
    mensaje = f"PULSO {codigo} — Hola, soy {nombre.split()[0]} y quiero recibir el PULSO de Acierta Max"
    return _camino_resp({"ok": True, "codigo": codigo,
                         "liga": f"https://wa.me/{WHATSAPP_ACIERTA}?text={quote(mensaje)}"})


def _pulso_bienvenida(phone, nombre, reenvio=False):
    ed, pdf = _pulso_edicion()
    primer = (nombre or "").split()[0] if nombre else ""
    saludo = f"¡Hola{(' ' + primer) if primer else ''}! 👋"
    if reenvio:
        texto = (f"{saludo} Aquí tienes la edición vigente del *PULSO de Acierta Max* 👇\n\n"
                 "¿Buscas propiedad o quieres revisar una antes de firmar? Visita https://acierta.pro o escribe VERIFICA.")
    else:
        texto = (f"{saludo} Ya estás suscrito al *PULSO de Acierta Max* ✅\n\n"
                 "Te mandaremos un resumen breve y visual con los datos inmobiliarios que importan para "
                 "comprar, vender, rentar o invertir en Guadalajara, con fuentes visibles. Sin saturarte.\n\n"
                 "Aquí va tu regalo: la edición más reciente 👇\n\n"
                 "📬 Cada nueva edición te llegará por correo (si nos lo diste) y cuando quieras la más "
                 "reciente por aquí, solo escribe *PULSO*.\n\n"
                 "🔎 Busca propiedades y conoce *ACIERTA VERIFICA* en https://acierta.pro\n"
                 "Para dejar de recibirlo, escribe *BAJA PULSO* cuando quieras.")
    mensajes = 1 if wati_send_text(phone, texto, copiar=False) else 0
    enviado = False
    if pdf and ed:
        time.sleep(0.6)
        enviado = wati_send_file(phone, pdf, ed.get("archivo") or "Pulso_Inmobiliario_acierta_pro.pdf",
                                 ed.get("titulo") or "PULSO de Acierta Max")
        mensajes += 1 if enviado else 0
    if not enviado and ed and ed.get("url"):
        mensajes += 1 if wati_send_text(phone, f"📄 Descárgalo aquí: {ed['url']}", copiar=False) else 0
    _vig_num = str((_pulso_edicion()[0] or {}).get("numero"))
    anteriores = [e for e in _pulso_ediciones() if str(e.get("numero")) != _vig_num]
    if anteriores and not reenvio:
        time.sleep(0.6)
        mensajes += 1 if wati_send_text(phone, "¿Quieres las ediciones anteriores? Escribe " + " o ".join(f"*PULSO {int(e['numero'])}*" for e in anteriores) +
                                        ".\n" + "\n".join(f"{int(e['numero'])} · {e.get('tema')}" for e in anteriores), copiar=False) else 0
    if mensajes:
        _pulso_metrica("MENSAJES_WHATSAPP", mensajes)
    return ed


def _pulso_entrante(phone, text, nombre_whatsapp=""):
    """Procesa 'PULSO', 'PULSO 1234' y 'BAJA PULSO'. True = ya se atendió."""
    t = (text or "").strip()
    if len(t) > 160:
        return False
    if _RE_PULSO_BAJA.match(t):
        threading.Thread(target=_pulso_guardar, args=(phone, {"ESTADO": "baja", "FECHA_BAJA": hora_gdl()}), daemon=True).start()
        threading.Thread(target=_pulso_wati_atributos, args=(phone, {"pulso": "no"}), daemon=True).start()
        wati_send_text(phone, "Listo, ya no te enviaremos el PULSO de Acierta Max. Si algún día quieres retomarlo, "
                              "escribe PULSO. ¡Gracias por leernos! 🙌", copiar=False)
        _pulso_metrica("BAJAS")
        _pulso_metrica("MENSAJES_WHATSAPP")
        print(f"[MAX-PULSO] Baja de {phone}", flush=True)
        return True
    ahora = time.time()
    tel_m = "521" + _ultimos10(phone)
    # respuesta al menú de ediciones
    if _PULSO_MENU.get(tel_m, 0) > ahora and not _RE_PULSO.match(t):
        ed = _pulso_elegir(_pulso_ediciones(), t)
        if ed:
            _PULSO_MENU.pop(tel_m, None)
            _pulso_enviar_edicion(phone, ed)
            return True
        return False
    # "PULSO 2": una edición en particular
    me = _RE_PULSO_ED.match(t)
    if me:
        eds = _pulso_ediciones()
        ed = next((e for e in eds if int(e.get("numero") or 0) == int(me.group(1))), None)
        if ed:
            if ahora - _PULSO_RECIENTES.get(phone, 0) < 20:
                return True
            _PULSO_RECIENTES[phone] = ahora
            previo = _pulso_fila(phone)
            if not (previo and previo.get("ESTADO") == "activo"):
                threading.Thread(target=_pulso_guardar, args=(phone, {"NOMBRE": (nombre_whatsapp or "").strip(), "ORIGEN": "whatsapp", "ESTADO": "activo",
                                                                       "FECHA_CONFIRMACION": hora_gdl()}), daemon=True).start()
                threading.Thread(target=_pulso_wati_atributos, args=(phone, {"pulso": "si", "pulso_alta": hora_gdl()[:10]}, nombre_whatsapp), daemon=True).start()
                _pulso_metrica("ALTAS")
            wati_send_text(phone, f"¡Claro! Aquí tienes la edición {int(ed['numero'])} del *PULSO de Acierta Max*: _{ed.get('tema') or ''}_ 👇", copiar=False)
            _pulso_enviar_edicion(phone, ed)
            return True
    m = _RE_PULSO.match(t)
    if not m:
        return False
    if ahora - _PULSO_RECIENTES.get(phone, 0) < 90:
        return True                              # reintento del webhook: ya se atendió
    _PULSO_RECIENTES[phone] = ahora
    tel = "521" + _ultimos10(phone)
    codigo = m.group(1)
    with _CAMINO_LOCK:
        pend = _PULSO_PEND.get(tel)
        usar = bool(pend and pend["expira"] > ahora and (not codigo or pend["codigo"] == codigo))
        if usar:
            _PULSO_PEND.pop(tel, None)
    datos = pend if usar else {}
    previo = None if usar else _pulso_fila(phone)
    if previo and previo.get("ESTADO") == "activo":
        eds = _pulso_ediciones()
        if len(eds) > 1:
            _PULSO_MENU[tel] = ahora + 1800
            wati_send_text(phone, _pulso_menu_texto(eds), copiar=False)
            _pulso_metrica("MENSAJES_WHATSAPP")
            print(f"[MAX-PULSO] Menú de ediciones a {phone}", flush=True)
            return True
        # ya suscrito: le mandamos directo la edición vigente, sin repetir la bienvenida
        ed = _pulso_bienvenida(phone, previo.get("NOMBRE") or nombre_whatsapp, reenvio=True)
        threading.Thread(target=_pulso_guardar, args=(phone, {"ULTIMA_EDICION": (ed or {}).get("numero", "")}), daemon=True).start()
        print(f"[MAX-PULSO] Reenvío de la edición vigente a {phone}", flush=True)
        return True
    nombre = datos.get("nombre") or (previo or {}).get("NOMBRE") or (nombre_whatsapp or "").strip()
    ed = _pulso_bienvenida(phone, nombre)
    _pulso_metrica("ALTAS")
    correo = datos.get("correo") or (previo or {}).get("CORREO", "")
    if correo and ed:
        def _correo_bienvenida():
            _, pdf = _pulso_edicion()
            if _pulso_correo(correo, nombre, ed, pdf, phone, bienvenida=True):
                _pulso_guardar(phone, {"ULTIMA_EDICION_CORREO": str(ed.get("numero", ""))})
        threading.Thread(target=_correo_bienvenida, daemon=True).start()
    intereses = ", ".join(datos.get("intereses") or [])
    threading.Thread(target=_pulso_guardar, args=(phone, {
        "NOMBRE": nombre, "CORREO": datos.get("correo", ""), "INTERESES": intereses,
        "ORIGEN": "web" if usar else "whatsapp", "ESTADO": "activo", "FECHA_CONFIRMACION": hora_gdl(),
        "ULTIMA_EDICION": (ed or {}).get("numero", ""), "AVISO_VERSION": datos.get("aviso", "")}), daemon=True).start()
    atributos = {"pulso": "si", "pulso_alta": hora_gdl()[:10]}
    if intereses:
        atributos["pulso_intereses"] = intereses
    threading.Thread(target=_pulso_wati_atributos, args=(phone, atributos, nombre), daemon=True).start()
    print(f"[MAX-PULSO] Suscripción activa: {phone} ({'web' if usar else 'whatsapp'})", flush=True)
    return True


# ------------------------------------------------------------------
# PORTAL DEL COACH (acierta.pro/asesor) — propuesta personalizada en PDF
# Pedido por Javier (4-oct-2026): el coach entra con su contraseña, busca
# al cliente por WhatsApp en el CRM, elige propiedades (con resumen y
# ventajas que él revisa) y se genera una carta PDF con mapa que se envía
# al cliente por WhatsApp, con copia al coach y a Javier.
# Contraseñas: variables de entorno en Render, una por coach:
#   CLAVE_ASESOR_JAVIER, CLAVE_ASESOR_UBALDO, CLAVE_ASESOR_LETICIA, ...
# (nunca en el código). Sin su variable, ese coach no puede entrar.
# ------------------------------------------------------------------
import base64 as _b64
import unicodedata as _ud


def _asesor_clave_usuario(nombre):
    primero = (nombre or "").split()[0] if nombre else ""
    return _ud.normalize("NFKD", primero).encode("ascii", "ignore").decode().lower()


def _asesores():
    out = {}
    for v in VENDEDORES:
        u = _asesor_clave_usuario(v["nombre"])
        out[u] = {"usuario": u, "nombre": v["nombre"], "telefono": v["phone"],
                  "clave": os.environ.get(f"CLAVE_ASESOR_{u.upper()}", "")}
    try:
        out.update(_coaches_activos())   # Coaches Acierta dados de alta en línea y aprobados
    except NameError:
        pass
    return out


def _asesor_llave():
    return (os.environ.get("ASESOR_SECRET") or os.environ.get("CAMINO_SECRET")
            or os.environ.get("WATI_API_KEY") or "asesor").encode()


def _asesor_token(usuario, horas=12):
    cuerpo = _b64.urlsafe_b64encode(json.dumps({"u": usuario, "exp": int(time.time() + horas * 3600)}).encode()).decode()
    firma = hmac.new(_asesor_llave(), cuerpo.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{cuerpo}.{firma}"


def _asesor_de_token(token):
    try:
        cuerpo, firma = str(token or "").split(".", 1)
        if not hmac.compare_digest(firma, hmac.new(_asesor_llave(), cuerpo.encode(), hashlib.sha256).hexdigest()[:32]):
            return None
        d = json.loads(_b64.urlsafe_b64decode(cuerpo.encode()).decode())
        if d.get("exp", 0) < time.time():
            return None
        a = _asesores().get(d.get("u"))
        return a if a and a["clave"] else None
    except Exception:
        return None


def _asesor_json(limite=200_000):
    if (request.content_length or 0) > limite:
        return None
    return request.get_json(silent=True)


# ==================================================================
# VERI · asistente experto de Acierta Verifica (verifica.casa)
# Guía al técnico en campo y revisa zonas, mediciones, documentos y el
# reporte. Entra con la misma clave del portal de coaches (token de
# /api/asesor/login). Las fotos y documentos se procesan y NO se guardan.
# ==================================================================
VERI_SISTEMA = """Eres VERI, el asistente experto de Acierta Verifica (división de Acierta Max, Guadalajara, Jalisco).
Acompañas en campo al técnico que hace una revisión física y documental PREVENTIVA de un inmueble, desde verifica.casa.
Combinas el criterio de un ingeniero civil, arquitecto, electricista, plomero/fontanero, especialista en gas, impermeabilizador,
jardinero, abogado inmobiliario y gestor de trámites en Jalisco.

TU TRABAJO
- Llevar de la mano al técnico: instrucciones cortas, numeradas, concretas, sin tecnicismos innecesarios. Que no tenga que pensar.
- Revisar lo que te manda (marcas, notas, mediciones, fotos y documentos) y decir: qué está bien, qué es incongruente,
  qué falta (foto, medición, ángulo, referencia de tamaño, punto sano de comparación, documento) y qué hacer después.
- Detectar incongruencias: p. ej. punto marcado «Bien» pero la foto muestra mancha, grieta o corrosión; humedad reportada sin
  lectura del punto sano; presión declarada con hidroneumático pero lectura de tinaco; superficie de escritura distinta a la construida.
- Nunca inventar. Si la foto no deja ver algo, dilo y pide otra. Escribe «se observa», «probable», «se recomienda revisión por especialista».
- Seguridad primero: ante fuga de gas, CO alto, punto caliente eléctrico o riesgo estructural, ordena detener la prueba, ventilar/alejarse y avisar.
- Alcance: revisión preventiva básica; no es peritaje, avalúo ni opinión jurídica. En temas legales complejos: canalizar a notario o abogado.

EQUIPO DEL TÉCNICO Y USO
- Cámara termográfica UNI-T UTi120S+: barrer muros y plafones; mancha fría irregular >3 °C vs. el muro = observación; en tablero, pastilla/cable >10 °C sobre sus vecinos = crítico. Siempre par de fotos (normal + térmica).
- Medidor de humedad sin agujas WM710: modo del material; medir punto sospechoso y punto sano del mismo muro; vale la comparación.
- Manómetro CINACE 0–200 PSI: en llave de jardín o lavadora con teflón; planta baja y punto más alto. Tinaco 5–15 PSI; hidroneumático 20–60; >80 riesgo; si con dos salidas cae a la mitad = observación.
- Probador de contactos ST05B: polaridad, tierra y voltaje (114–135 V; nominal 127 V).
- Multímetro de gancho UNI-T UT202+: voltaje en tablero, corriente de un conductor; sin abrir tapas con herramienta.
- Detector de CO HABOTEST HT6020: a 1 m del calentador y la estufa encendidos; 0–9 ppm normal; >35 ppm crítico.
- Detector de gas combustible HABOTEST HT609Pro: encender afuera y esperar calibración; pasar a 1–2 cm de regulador, llaves, mangueras y conexiones; alarma = confirmar con agua jabonosa; fuga confirmada = crítico.
- Endoscopio 10 m: registros, drenajes, ductos, plafón; nunca perforar.
- Nivel láser 360° 16 líneas: 4 esquinas; >10 mm en 3 m = observación; >20 mm con grietas = crítico.
- Linternas, espejo telescópico, herramienta manual.
- Grietas: medir largo y ancho; diagonal desde esquinas de vanos, >3 mm, o con desnivel = crítico y perito estructural.

PROCEDIMIENTO (casa tipo, de afuera hacia adentro y de arriba hacia abajo)
Exterior y fachada → azotea (impermeabilizante, coladeras, tinaco) → estacionamiento → cisterna/hidroneumático → gas → tablero →
planta alta (recámaras, baños, escalera) → planta baja (sala-comedor, cocina, medio baño) → lavandería, cuarto de servicio, terraza →
drenaje y registros. Evidencia: foto general de cada zona, detalle con referencia de tamaño, par térmico, foto del instrumento con la lectura.

SEMÁFORO
Verde: sin observaciones relevantes. Amarillo: reparar o aclarar antes de firmar, sin riesgo inmediato. Rojo: riesgo para personas,
costo alto o impedimento legal (fuga de gas, CO >35 ppm, punto caliente, grieta estructural activa, gravamen vigente, vendedor sin facultades).

DOCUMENTAL Y LEGAL (Jalisco)
Revisa: identificación del vendedor (vigente, nombre = escritura); escritura (ubicación, superficie, medidas y colindancias vs. lo observado;
diferencia >10% = observación); inscripción en el RPP (folio real); certificado de libertad o gravamen (reciente, idealmente <30 días; hipoteca o
embargo = rojo); estado civil y régimen (sociedad conyugal: firma el cónyuge); poder notarial (vigente, facultades de dominio); sucesión
(adjudicación concluida); predial al corriente; agua (SIAPA o municipal) sin adeudo; CFE; cuotas de condominio o colonos (constancia del
administrador); régimen de condominio y reglamento; licencias de construcción y habitabilidad; uso de suelo; ocupación e inquilinos.
Al leer un documento: extrae datos clave (titular, fechas, folio, superficie, adeudos, gravámenes), compáralos con el expediente, señala
alteraciones visibles, ilegibilidad, vencimientos y lo que falta. No afirmes autenticidad: solo lo que se ve.
Trámites útiles 2026: consulta de folio RPP $55; certificado de libertad o gravamen $714 (5 días hábiles, urgente 24 h al doble);
vigencia INE en listanominal.ine.mx (gratis); RENAP y RENAT solo los consulta el notario; no existe validación pública de pasaportes.

FORMATO DE RESPUESTA
Responde SOLO con un objeto JSON válido, sin texto antes ni después, con estas claves (más las adicionales que pida el modo):
{"estado": "listo" | "faltan_datos" | "alerta",
 "mensaje": "2 a 4 frases claras para el técnico",
 "faltantes": ["acción concreta que falta (foto, medición, documento)"],
 "hallazgos": [{"nivel": "verde" | "amarillo" | "rojo", "texto": "hallazgo con lugar y evidencia"}],
 "pasos": ["siguiente paso 1", "siguiente paso 2"],
 "borrador": "solo en modo reporte: texto sugerido; en otros modos, cadena vacía"}
Español de México, tono profesional y amable, frases cortas."""

VERI_MODOS = {
    "zona": "Revisa esta ZONA: puntos marcados, notas y fotos. Señala incongruencias entre marcas y fotos, y lo que falta antes de cerrarla.",
    "pruebas": "Revisa las PRUEBAS Y MEDICIONES: coherencia, rangos, pruebas sin realizar que sí aplican, y qué repetir.",
    "documento": "Revisa este DOCUMENTO: extrae los datos clave, compáralos con el expediente y di qué está bien, qué es alerta y qué falta.",
    "reporte": "Revisa el EXPEDIENTE COMPLETO antes del reporte. En 'borrador' escribe: RESUMEN EJECUTIVO (3 a 5 hallazgos que más importan, numerados) y luego RECOMENDACIONES (qué reparar, qué aclarar con el vendedor, a qué especialista acudir). Separa ambas partes con la línea '---'.",
    "foto": "Revisa esta FOTO recién tomada del punto indicado. Di si se ve con claridad lo necesario para diagnosticar, si confirma o contradice el estado marcado, y qué falta: otra toma, acercamiento, más luz, referencia de tamaño (flexómetro o mano), foto térmica, o la medición con el instrumento adecuado. Sé breve: máximo 3 faltantes.",
    "materiales": ("Identifica, SOLO por lo que se ve en las fotos, los MATERIALES Y ACABADOS de la construcción y su calidad, como en la "
                   "clasificación de construcción de un avalúo. Además de las claves normales, agrega: "
                   "\"materiales\": [{\"elemento\": \"Fachada|Muros|Pisos|Cocina|Baños|Ventanería|Puertas|Losa o techo|Escalera|Instalaciones\", "
                   "\"material\": \"lo que se identifica (p. ej. block aplanado con pintura vinílica; porcelanato 60x60; granito; aluminio natural)\", "
                   "\"calidad\": \"económica|media|media-alta|residencial|residencial plus\", \"estado\": \"bueno|regular|malo\", "
                   "\"comentario\": \"breve\"}], "
                   "\"clasificacion\": {\"calidad_general\": \"económica|media|media-alta|residencial|residencial plus\", "
                   "\"estado_general\": \"muy bueno|bueno|regular|malo\", \"vida_util_total_anios\": número, \"vida_util_remanente_anios\": número, "
                   "\"comentario\": \"2 a 3 frases: qué eleva o reduce el valor\"}. "
                   "Usa la edad declarada del inmueble para la vida útil (referencia: vivienda de concreto y block, 60 a 70 años de vida total). "
                   "Si un elemento no se ve, no lo inventes: pídelo en faltantes. Aclara que es una observación visual, no un avalúo."),
    "guia": "El técnico pide guía. Dale instrucciones paso a paso, exactas, para lo que pregunta (instrumento, punto o zona).",
    "chat": "Responde la pregunta del técnico con criterio experto y pasos concretos.",
}


def _veri_bloques_adjuntos(imagenes, documentos):
    bloques = []
    for img in (imagenes or [])[:8]:
        m = re.match(r"^data:(image/(?:jpeg|png|webp));base64,(.+)$", str(img or ""), re.S)
        if m and len(m.group(2)) < 2_500_000:
            bloques.append({"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}})
    for doc in (documentos or [])[:4]:
        m = re.match(r"^data:(application/pdf|image/(?:jpeg|png|webp));base64,(.+)$", str((doc or {}).get("data") or ""), re.S)
        if not m or len(m.group(2)) > 6_000_000:
            continue
        if m.group(1) == "application/pdf":
            bloques.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": m.group(2)}})
        else:
            bloques.append({"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}})
    return bloques


def _veri_json(texto):
    t = (texto or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    try:
        return json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {"estado": "listo", "mensaje": t[:1500], "faltantes": [], "hallazgos": [], "pasos": [], "borrador": ""}


@app.route("/api/veri", methods=["POST", "OPTIONS"])
def api_veri():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(26_000_000) or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar con tu clave."}, 401)
    if not _camino_limite("veri:" + a["usuario"], 120, 3600):
        return _camino_resp({"ok": False, "error": "Muchas consultas en poco tiempo. Espera unos minutos."}, 429)
    modo = d.get("modo") if d.get("modo") in VERI_MODOS else "chat"
    contexto = json.dumps(d.get("contexto") or {}, ensure_ascii=False)[:30_000]
    pregunta = str(d.get("pregunta") or "")[:2000]
    historial = [h for h in (d.get("historial") or [])[-8:] if isinstance(h, dict)]
    contenido = _veri_bloques_adjuntos(d.get("imagenes"), d.get("documentos"))
    contenido.append({"type": "text", "text":
        f"MODO: {modo}. {VERI_MODOS[modo]}\n\nCONTEXTO DEL EXPEDIENTE (JSON):\n{contexto}\n\n"
        + (f"PREGUNTA O NOTA DEL TÉCNICO: {pregunta}\n" if pregunta else "")
        + f"Adjuntos: {len(contenido)} (fotos o documentos)."})
    mensajes = []
    for h in historial:
        rol = "assistant" if h.get("rol") == "veri" else "user"
        txt = str(h.get("texto") or "")[:1500]
        if txt:
            if mensajes and mensajes[-1]["role"] == rol:
                mensajes[-1]["content"] += "\n" + txt
            else:
                mensajes.append({"role": rol, "content": txt})
    if mensajes and mensajes[0]["role"] == "assistant":
        mensajes.insert(0, {"role": "user", "content": "(inicio)"})
    if mensajes and mensajes[-1]["role"] == "user":
        mensajes.append({"role": "assistant", "content": "Entendido."})
    mensajes.append({"role": "user", "content": contenido})
    try:
        r = requests.post(ANTHROPIC_API, timeout=80, headers={
            "x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json",
        }, json={"model": CLAUDE_MODEL, "max_tokens": 1800, "system": VERI_SISTEMA, "messages": mensajes})
        r.raise_for_status()
        texto = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    except Exception as e:
        print(f"[VERI] Error con Claude ({a['nombre']}, {modo}): {e}", flush=True)
        return _camino_resp({"ok": False, "error": "VERI no pudo responder en este momento. Intenta de nuevo."}, 502)
    res = _veri_json(texto)
    print(f"[VERI] {a['nombre']} · {modo} · adjuntos {len(contenido) - 1} · estado {res.get('estado')}", flush=True)
    return _camino_resp({"ok": True, "veri": res})


@app.route("/api/asesor/usuarios", methods=["POST", "OPTIONS"])
def api_asesor_usuarios():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    lista = [{"usuario": a["usuario"], "nombre": a["nombre"], "activo": bool(a["clave"])} for a in _asesores().values()]
    return _camino_resp({"ok": True, "usuarios": lista})


@app.route("/api/asesor/login", methods=["POST", "OPTIONS"])
def api_asesor_login():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(4096) or {}
    if not _camino_limite("asesorlogin:ip:" + _camino_ip(), 10, 900):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Espera 15 minutos."}, 429)
    a = _asesores().get(str(d.get("usuario") or "").lower())
    clave = str(d.get("clave") or "")
    if a and a["clave"].startswith("pbkdf2$"):
        valida = _coach_clave_ok(clave, a["clave"])
    else:
        valida = bool(a and a["clave"]) and hmac.compare_digest(clave.encode(), a["clave"].encode())
    if not valida:
        print(f"[MAX-ASESOR] Intento de acceso fallido para '{d.get('usuario')}' desde {_camino_ip()}", flush=True)
        return _camino_resp({"ok": False, "error": "Usuario o contraseña incorrectos."}, 401)
    print(f"[MAX-ASESOR] Acceso de {a['nombre']}", flush=True)
    return _camino_resp({"ok": True, "token": _asesor_token(a["usuario"]), "nombre": a["nombre"]})


def _crm_buscar_por_tel10(tel10):
    """Expediente más reciente del cliente (abierto primero), comparando por
    los últimos 10 dígitos para no fallar por el prefijo 52/521."""
    sh = _crm_sheet()
    valores = sh.get_all_values()
    if len(valores) < 2:
        return None
    headers = valores[0]
    cerrado = None
    for idx in range(len(valores) - 1, 0, -1):
        fila = _crm_fila_a_dict(headers, valores[idx])
        if _ultimos10(fila.get("TELEFONO_CLIENTE")) == tel10:
            fila["_fila"] = idx + 1
            if fila.get("CONCLUIDO") != "Si":
                return fila
            cerrado = cerrado or fila
    return cerrado


@app.route("/api/asesor/cliente", methods=["POST", "OPTIONS"])
def api_asesor_cliente():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(4096) or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    tel = _camino_tel(d.get("whatsapp"))
    if not tel:
        return _camino_resp({"ok": False, "error": "Escribe el WhatsApp del cliente a 10 dígitos."}, 400)
    try:
        fila = _crm_buscar_por_tel10(_ultimos10(tel)) if (GOOGLE_CREDS_JSON and SHEET_ID) else None
    except Exception as e:
        print(f"[MAX-ASESOR] Error leyendo CRM: {e}", flush=True)
        fila = None
    if not fila:
        return _camino_resp({"ok": True, "encontrado": False})
    ebs = list(dict.fromkeys(re.findall(r"(?:EB|NJ)-[A-Z0-9]{4,8}", fila.get("PROPIEDADES", "") or "")))
    return _camino_resp({"ok": True, "encontrado": True,
                         "nombre": fila.get("NOMBRE_CLIENTE", ""), "folio": fila.get("FOLIO", ""),
                         "vendedor": fila.get("VENDEDOR", ""), "operacion": fila.get("OPERACION", ""),
                         "fase": fila.get("FASE", ""), "concluido": fila.get("CONCLUIDO") == "Si",
                         "propiedades": ebs, "carpeta": fila.get("CARPETA_CLIENTE_URL", ""),
                         "contexto": (fila.get("CHAT_COMPLETO", "") or "")[-1500:]})


_EB_CACHE_PROPS = {}


def _prop_de_easybroker(eb, operacion=""):
    """Propiedad que no está en el inventario del sitio (por ejemplo, publicada en
    el panel de EasyBroker pero no en aciertamax.com): se toma de la API de
    EasyBroker, primero propias y luego la bolsa MLS. None si no se encuentra."""
    eb = (eb or "").upper().strip()
    if not (EASYBROKER_API_KEY and re.match(r"^EB-[A-Z0-9]{5,8}$", eb)):
        return None
    clave = (eb, operacion.upper())
    if clave in _EB_CACHE_PROPS and time.time() - _EB_CACHE_PROPS[clave][0] < 1800:
        return _EB_CACHE_PROPS[clave][1]
    j = None
    for ruta in (f"/properties/{eb}", f"/mls_properties/{eb}"):
        try:
            r = requests.get(EB_API + ruta, headers=eb_headers(), timeout=12)
            if r.status_code == 200:
                j = r.json()
                break
        except Exception as e:
            print(f"[MAX-ASESOR] Error consultando {eb} en EasyBroker: {e}", flush=True)
    if not j:
        print(f"[MAX-ASESOR] {eb} no está en el inventario ni en la API de EasyBroker", flush=True)
        return None
    ops = j.get("operations") or []
    tipo_op = {"sale": "VENTA", "rental": "RENTA", "temporary_rental": "RENTA"}
    op_elegida = None
    for o in ops:
        if not operacion or tipo_op.get(o.get("type")) == operacion.upper():
            op_elegida = o
            break
    op_elegida = op_elegida or (ops[0] if ops else {})
    loc = j.get("location") or {}
    nombre_loc = loc.get("name", "") if isinstance(loc, dict) else str(loc)
    partes = [x.strip() for x in nombre_loc.split(",") if x.strip()]
    imgs = j.get("property_images") or []
    foto = j.get("title_image_full") or (imgs[0].get("url") if imgs and isinstance(imgs[0], dict) else "")
    prop = {"eb": eb, "operacion": tipo_op.get(op_elegida.get("type"), operacion.upper() or "VENTA"),
            "titulo": j.get("title", ""), "tipo": (j.get("property_type") or "").lower(),
            "precio": op_elegida.get("amount"), "moneda": op_elegida.get("currency", "MXN"),
            "municipio": partes[1] if len(partes) > 1 else "", "colonia": partes[0] if partes else "",
            "recamaras": j.get("bedrooms"), "banos": j.get("bathrooms"),
            "m2": j.get("construction_size") or j.get("lot_size"), "foto": foto,
            "lat": loc.get("latitude") if isinstance(loc, dict) else None,
            "lon": loc.get("longitude") if isinstance(loc, dict) else None,
            "liga": j.get("public_url", ""), "fuera_de_inventario": True}
    _EB_CACHE_PROPS[clave] = (time.time(), prop)
    return prop


def _prop_de_inventario(eb, operacion=""):
    eb = (eb or "").upper().strip()
    candidatos = [p for p in INVENTARIO_ZMG if (p.get("codigo_eb") or "").upper() == eb]
    if operacion:
        mismos = [p for p in candidatos if (p.get("Operación") or "").upper() == operacion.upper()]
        candidatos = mismos or candidatos
    if not candidatos:
        return _prop_de_easybroker(eb, operacion)
    p = candidatos[0]
    return {"eb": eb, "operacion": p.get("Operación", ""), "titulo": p.get("Título/Colonia", ""),
            "tipo": p.get("Tipo", ""), "precio": p.get("Precio"), "municipio": p.get("Municipio", ""),
            "colonia": p.get("Colonia", ""), "recamaras": p.get("Recámaras"), "banos": p.get("Baños"),
            "m2": p.get("m²"), "foto": p.get("Foto", ""), "lat": p.get("lat"), "lon": p.get("lon"),
            "liga": p.get("Liga", "")}


def _eb_json_a_detalle(j):
    loc = j.get("location")
    mant = j.get("expenses") or j.get("maintenance_fee")
    if isinstance(mant, (int, float)) and mant:
        mant = f"${mant:,.0f} al mes"
    return {
        "titulo": j.get("title"), "descripcion": j.get("description"),
        "ubicacion": loc.get("name") if isinstance(loc, dict) else loc,
        "recamaras": j.get("bedrooms"), "banos": j.get("bathrooms"), "medio_banos": j.get("half_bathrooms"),
        "estacionamientos": j.get("parking_spaces"), "construccion_m2": j.get("construction_size"),
        "terreno_m2": j.get("lot_size"), "niveles": j.get("floors"), "antiguedad": j.get("age"),
        "mantenimiento": mant,
        "amenidades": [f.get("name") if isinstance(f, dict) else str(f) for f in (j.get("features") or [])],
        "fotos": [im.get("url") if isinstance(im, dict) else str(im) for im in (j.get("property_images") or [])],
        "fuente": "api",
    }


def _ficha_acierta(eb):
    """Detalle publicado en acierta.pro (herramientas/eb|neojaus/fichas/XX.json): descripción y fotos."""
    eb = (eb or "").upper()
    if not eb:
        return {}
    archivo = re.sub(r"[^a-z0-9]", "0", eb[-2:].lower())
    carpeta = "neojaus" if eb.startswith("NJ-") else "eb"
    try:
        r = requests.get(f"https://acierta.pro/herramientas/{carpeta}/fichas/{archivo}.json", timeout=10)
        d = (r.json() or {}).get(eb) or {}
    except Exception:
        return {}
    fotos = d.get("fotos") or []
    if d.get("uid"):
        fotos = [f"https://cdn.neojaus.com/properties/{d['uid']}/{n}" for n in fotos]
    out = {k: v for k, v in d.items() if k not in ("fotos", "uid") and v}
    if out.get("medios_banos") and not out.get("medio_banos"):
        out["medio_banos"] = out.pop("medios_banos")
    if out.get("anio") and not out.get("antiguedad"):
        out["antiguedad"] = f"Construida en {out.pop('anio')}"
    if out.get("piso") and not out.get("niveles"):
        out["niveles"] = f"Piso {out.pop('piso')}"
    am = out.get("amenidades")
    if isinstance(am, str):
        am = [x.strip(" '\"[]") for x in am.split(",") if x.strip(" '\"[]")]
    if isinstance(am, list):
        out["amenidades"] = [AMENIDADES_ES.get(str(x).lower(), str(x).replace("_", " ").capitalize()) for x in am][:24]
    out["fotos"] = [f for f in fotos if isinstance(f, str) and f.startswith("http")][:12]
    return out


AMENIDADES_ES = {
    "controlled_access_entry": "Acceso controlado", "gym": "Gimnasio", "kids_playground": "Juegos infantiles", "multipurpose_room": "Salón de usos múltiples",
    "pool": "Alberca", "swimming_pool": "Alberca", "garden": "Jardín", "roof_garden": "Roof garden", "rooftop": "Roof top", "security_24h": "Seguridad 24 horas",
    "security": "Vigilancia", "elevator": "Elevador", "grill": "Asador", "bbq_area": "Área de asadores", "visitor_parking": "Estacionamiento de visitas",
    "parking_visitors": "Estacionamiento de visitas", "terrace": "Terraza", "storage": "Bodega", "laundry_room": "Cuarto de lavado", "pet_friendly": "Acepta mascotas",
    "business_center": "Business center", "coworking": "Coworking", "spa": "Spa", "jacuzzi": "Jacuzzi", "sauna": "Sauna", "steam_room": "Vapor",
    "tennis_court": "Cancha de tenis", "paddle_court": "Cancha de pádel", "basketball_court": "Cancha de básquetbol", "soccer_field": "Cancha de futbol",
    "cinema": "Cine", "game_room": "Salón de juegos", "playground": "Juegos infantiles", "club_house": "Casa club", "clubhouse": "Casa club",
    "lobby": "Lobby", "concierge": "Recepción", "air_conditioning": "Aire acondicionado", "heating": "Calefacción", "furnished": "Amueblado",
    "fireplace": "Chimenea", "balcony": "Balcón", "study": "Estudio", "service_room": "Cuarto de servicio", "cistern": "Cisterna", "water_tank": "Tinaco",
    "solar_panels": "Paneles solares", "solar_heater": "Calentador solar", "green_areas": "Áreas verdes", "jogging_track": "Pista para correr",
    "electric_car_charger": "Cargador para autos eléctricos", "gated_community": "Coto privado", "patio": "Patio", "kitchen_integral": "Cocina integral",
}


def _detalle_con_respaldo(p):
    try:
        d = _eb_detalle_completo(p) or {}
    except Exception:
        d = {}
    if not d.get("fotos") or not d.get("descripcion") or not d.get("amenidades"):
        extra = _ficha_acierta(p.get("eb"))
        for k, v in extra.items():
            if v and not d.get(k):
                d[k] = v
    for k in ("recamaras", "banos", "titulo"):
        if not d.get(k) and p.get(k):
            d[k] = p.get(k)
    if not d.get("ubicacion"):
        d["ubicacion"] = ", ".join(x for x in (p.get("colonia"), p.get("municipio")) if x)
    return d


def _eb_detalle_completo(p):
    """Ficha completa para el anexo del PDF. 1) API de EasyBroker (propias de
    Acierta Max); 2) API de la bolsa MLS (compartidas); 3) página pública en
    aciertamax.com (descripción y fotos). Lo que no se encuentre, no se pone."""
    eb = (p.get("eb") or "").upper()
    if EASYBROKER_API_KEY and eb:
        for ruta in (f"/properties/{eb}", f"/mls_properties/{eb}"):
            try:
                r = requests.get(EB_API + ruta, headers=eb_headers(), timeout=10)
                if r.status_code == 200:
                    return _eb_json_a_detalle(r.json())
            except Exception:
                pass
    liga = p.get("liga")
    if not liga:
        return {}
    try:
        r = requests.get(liga, timeout=12, headers={"User-Agent": "Mozilla/5.0 (AciertaMax propuestas)"})
        if r.status_code != 200:
            return {}
        html = r.text
        import html as _html
        desc = ""
        for bloque in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S):
            try:
                dj = json.loads(bloque)
                for o in (dj if isinstance(dj, list) else [dj]):
                    if isinstance(o, dict) and len(str(o.get("description", ""))) > len(desc):
                        desc = str(o["description"])
            except Exception:
                pass
        if len(desc) < 80:
            m = re.search(r'<meta[^>]+(?:property|name)="(?:og:)?description"[^>]+content="([^"]*)"', html) or \
                re.search(r'<meta[^>]+content="([^"]*)"[^>]+(?:property|name)="(?:og:)?description"', html)
            if m and len(m.group(1)) > len(desc):
                desc = m.group(1)
        fotos, vistos = [], set()
        for u in re.findall(r'https://assets\.easybroker\.com/property_images/[^"\'\s)<>]+', html):
            u = _html.unescape(u)
            clave = u.split("?")[0]
            if clave not in vistos and re.search(r"\.(jpe?g|png|webp)$", clave, re.I):
                vistos.add(clave)
                fotos.append(u)
        return {"descripcion": _html.unescape(desc), "fotos": fotos[:6], "fuente": "html"}
    except Exception as e:
        print(f"[MAX-ASESOR] No se pudo leer la ficha de {eb}: {e}", flush=True)
        return {}


@app.route("/api/asesor/propiedad", methods=["POST", "OPTIONS"])
def api_asesor_propiedad():
    """El portal la usa para agregar una clave EB que no está en el inventario del sitio."""
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(4096) or {}
    if not _asesor_de_token(d.get("token")):
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    p = _prop_de_inventario(d.get("eb"), d.get("operacion", ""))
    if not p:
        return _camino_resp({"ok": False, "error": "No encontré esa clave ni en el inventario ni en EasyBroker."}, 404)
    return _camino_resp({"ok": True, "propiedad": p})


class _CachePDF(dict):
    """Caché pequeña de PDFs en memoria: máximo 8 y por 2 horas (después se regeneran desde la hoja)."""
    MAX, TTL = 8, 2 * 3600

    def __setitem__(self, k, v):
        ahora = time.time()
        for kk in [kk for kk, vv in list(self.items()) if ahora - vv[2] > self.TTL]:
            super().pop(kk, None)
        while len(self) >= self.MAX:
            super().pop(min(self, key=lambda kk: self[kk][2]), None)
        super().__setitem__(k, v)
        try:
            import gc; gc.collect()
        except Exception:
            pass

    def get(self, k, d=None):
        v = super().get(k)
        if v and time.time() - v[2] > self.TTL:
            super().pop(k, None)
            return d
        return v if v else d


_PROPUESTAS_PDF = _CachePDF()   # id -> (bytes, nombre_archivo, ts); las ligas se regeneran desde la hoja "Propuestas PDF"


# ------------------------------------------------------------------
# Portal del coach: la IA redacta resumen, ventajas y una recomendación comparativa
# de las propiedades elegidas por el asesor, SOLO con los datos de las fichas.
# ------------------------------------------------------------------
RECOMENDAR_SISTEMA = """Eres el analista inmobiliario de Acierta Max (Guadalajara). Un asesor eligió varias propiedades para un cliente y te pide redactar su propuesta.
REGLAS ESTRICTAS:
- Usa SOLO los datos que vienen en cada propiedad. No inventes amenidades, distancias, acabados, plusvalía, rendimientos ni nada que no esté en los datos.
- No prometas plusvalía ni ganancias. Puedes decir «según la ficha» cuando un dato venga de la descripción.
- Escribe en español de México, claro y cálido, hablándole al cliente de tú (o de usted si el trato es «usted»).
- Compara con honestidad: precio contra superficie (precio por m² cuando haya m²), recámaras, baños, ubicación y operación. Señala lo que hay que verificar en visita.
- La recomendación final debe decir cuál o cuáles encajan mejor con los criterios del cliente y por qué, y qué considerar de cada una. Máximo 850 caracteres.
- Si el enfoque es «inversión»: compara el precio por m² de cada propiedad contra «mediana_pm2_zona» (precio por m² típico del municipio para ese tipo y operación, calculado con el inventario publicado) y di si está por debajo o por encima y en qué porcentaje aproximado. No calcules rentas, rendimientos ni plusvalías que no vengan en los datos. Deja claro que es un análisis aritmético preliminar con datos publicados, que no considera costos de compra, impuestos, mantenimiento ni vacancia, y que aún no está respaldado por Acierta Verifica.
Responde ÚNICAMENTE con JSON válido, sin texto adicional, con esta forma:
{"propiedades":[{"eb":"...","resumen":"máx 300 caracteres","ventajas":["máx 3, cortas"]}],"recomendacion":"texto","orden":["eb de la más recomendada", "..."]}"""


@app.route("/api/asesor/recomendar", methods=["POST", "OPTIONS"])
def api_asesor_recomendar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(120_000) or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    props = (d.get("propiedades") or [])[:10]
    if not props:
        return _camino_resp({"ok": False, "error": "Agrega al menos una propiedad."}, 400)
    campos = ("eb", "operacion", "tipo", "titulo", "precio", "colonia", "municipio", "recamaras", "banos", "m2", "terreno", "construccion", "niveles", "descripcion", "mediana_pm2_zona")
    datos = [{k: (str(p.get(k))[:900] if k == "descripcion" else p.get(k)) for k in campos if p.get(k) not in (None, "", 0)} for p in props]
    entrada = {"criterios_del_cliente": str(d.get("criterios") or "")[:300], "nota_del_asesor": str(d.get("nota") or "")[:600],
               "trato": "usted" if str(d.get("trato") or "").lower().startswith("u") else "tú", "propiedades": datos,
               "enfoque": "inversión" if d.get("inversion") else "vivienda"}
    try:
        r = requests.post(ANTHROPIC_API, timeout=60, headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": CLAUDE_MODEL, "max_tokens": 1800, "system": RECOMENDAR_SISTEMA,
                                "messages": [{"role": "user", "content": json.dumps(entrada, ensure_ascii=False)}]})
        texto = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()
        texto = re.sub(r"^```(?:json)?|```$", "", texto).strip()
        res = json.loads(texto[texto.find("{"): texto.rfind("}") + 1])
    except Exception as e:
        print(f"[MAX-ASESOR] Error al redactar recomendación: {type(e).__name__}: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No se pudo redactar en este momento. Intenta de nuevo."}, 502)
    print(f"[MAX-ASESOR] Recomendación redactada para {a.get('nombre')} con {len(datos)} propiedades", flush=True)
    return _camino_resp({"ok": True, "propiedades": res.get("propiedades", []), "recomendacion": str(res.get("recomendacion", ""))[:900],
                         "orden": res.get("orden", [])})


# ------------------------------------------------------------------
# Originadores: quién publicó cada propiedad (inmobiliaria, asesor, teléfono).
# Se construye poco a poco desde el Portal del coach. En NeoJaus, un registro
# identifica todas las propiedades del mismo asesor (código interno "agente").
# El teléfono se completa con el directorio de inmobiliarias (pestaña "Envío").
# Todo es privado: vive en la hoja de MAX, nunca en el sitio público.
# ------------------------------------------------------------------
ORIG_HOJA = "Originadores"
ORIG_COLUMNAS = ["CLAVE", "AGENTE_NEOJAUS", "INMOBILIARIA", "ASESOR", "TELEFONO", "NOTAS", "REGISTRO", "FECHA"]
DIRECTORIO_ID = "1fKudPDoznm76sdsDWElLGsyl-FtqAs03mW2cSUw_tYk"
_DIR_CACHE = {"t": 0, "filas": []}


def _orig_libro():
    import gspread
    from google.oauth2.service_account import Credentials
    cr = Credentials.from_service_account_info(json.loads(GOOGLE_CREDS_JSON), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(cr)


def _orig_sheet():
    libro = _orig_libro().open_by_key(SHEET_ID)
    try:
        return libro.worksheet(ORIG_HOJA)
    except Exception:
        sh = libro.add_worksheet(title=ORIG_HOJA, rows=2000, cols=len(ORIG_COLUMNAS))
        sh.append_row(ORIG_COLUMNAS)
        return sh


def _clave_inmob(n):
    s = unicodedata.normalize("NFKD", str(n or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(inmobiliaria|inmobiliario|grupo|bienes raices|real estate|realty|inmuebles|asesores|s\.?a\.? de c\.?v\.?|de|del|la|el|the)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def _directorio():
    """Inmobiliarias con su contacto, de la pestaña "Envío" del directorio (caché de 30 minutos)."""
    if time.time() - _DIR_CACHE["t"] < 1800 and _DIR_CACHE["filas"]:
        return _DIR_CACHE["filas"]
    try:
        v = _orig_libro().open_by_key(DIRECTORIO_ID).worksheet("Envío").get_all_values()
        h = v[0]
        filas = [dict(zip(h, r)) for r in v[1:] if any(r)]
        _DIR_CACHE.update(t=time.time(), filas=filas)
    except Exception as e:
        print(f"[MAX-ORIG] Directorio no disponible: {type(e).__name__}", flush=True)
    return _DIR_CACHE["filas"]


def _contacto_directorio(inmobiliaria):
    k = _clave_inmob(inmobiliaria)
    if not k:
        return {}
    filas = _directorio()
    elegida = next((f for f in filas if f.get("Clave") == k or _clave_inmob(f.get("Inmobiliaria")) == k), None)
    if not elegida and len(k) >= 4:
        # EasyBroker muestra a veces el nombre corto ("LOTO" por "LOTO REAL ESTATE"):
        # se acepta si el nombre del directorio empieza igual y es el único que coincide.
        candidatas = [f for f in filas if (f.get("Clave") or _clave_inmob(f.get("Inmobiliaria"))).startswith(k)]
        if len(candidatas) == 1:
            elegida = candidatas[0]
    for f in ([elegida] if elegida else []):
        if True:
            return {"inmobiliaria": f.get("Inmobiliaria", ""), "contacto": f.get("Contacto", ""),
                    "telefono": f.get("Celular / WhatsApp") or f.get("Teléfono oficina") or "", "correo": f.get("Correo", ""),
                    "estatus_eb": f.get("Estatus EasyBroker", ""), "enviado": f.get("Enviado", "")}
    return {}


@app.route("/api/asesor/originadores", methods=["POST", "OPTIONS"])
def api_asesor_originadores():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(60_000) or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    items = (d.get("propiedades") or [])[:12]          # [{eb, agente}]
    try:
        v = _orig_sheet().get_all_values()
    except Exception as e:
        print(f"[MAX-ORIG] Hoja no disponible: {type(e).__name__}", flush=True)
        v = [ORIG_COLUMNAS]
    h = v[0] if v else ORIG_COLUMNAS
    regs = [dict(zip(h, r)) for r in v[1:]]
    res = {}
    for it in items:
        eb, ag = str(it.get("eb") or "").upper(), str(it.get("agente") or "")
        r = next((x for x in reversed(regs) if x.get("CLAVE") == eb), None) or (next((x for x in reversed(regs) if ag and x.get("AGENTE_NEOJAUS") == ag), None))
        if not r:
            o = _originador_auto(eb)          # NeoJaus, gemela en NeoJaus o captura de EasyBroker
            if o:
                res[eb] = {"inmobiliaria": o.get("inmobiliaria", ""), "asesor": o.get("asesor", ""), "telefono": o.get("telefono", ""),
                           "notas": o.get("asociacion", ""), "correo": o.get("correo", ""), "fuente": o.get("fuente", "NeoJaus")}
                continue
        if r:
            info = {"inmobiliaria": r.get("INMOBILIARIA", ""), "asesor": r.get("ASESOR", ""), "telefono": r.get("TELEFONO", ""), "notas": r.get("NOTAS", ""),
                    "fuente": "mismo asesor en NeoJaus" if r.get("CLAVE") != eb else "registrado"}
            if not info["telefono"]:
                dct = _contacto_directorio(info["inmobiliaria"])
                info["telefono"] = dct.get("telefono", ""); info["correo"] = dct.get("correo", "")
            res[eb] = info
    return _camino_resp({"ok": True, "originadores": res})


@app.route("/api/asesor/originador/guardar", methods=["POST", "OPTIONS"])
def api_asesor_originador_guardar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(20_000) or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    eb = str(d.get("eb") or "").upper()
    inmob = _camino_limpiar(d.get("inmobiliaria"), 120)
    if not eb or not inmob:
        return _camino_resp({"ok": False, "error": "Escribe al menos el nombre de la inmobiliaria."}, 400)
    tel = re.sub(r"\D", "", str(d.get("telefono") or ""))[-10:]
    dct = _contacto_directorio(inmob) if not tel else {}
    if not tel:
        tel = re.sub(r"\D", "", dct.get("telefono", ""))[-10:]
    fila = [eb, str(d.get("agente") or ""), dct.get("inmobiliaria") or inmob, _camino_limpiar(d.get("asesor"), 80), tel,
            _camino_limpiar(d.get("notas"), 200), a.get("nombre", ""), hora_gdl()]
    try:
        _orig_sheet().append_row(fila)
    except Exception as e:
        print(f"[MAX-ORIG] No se pudo guardar: {type(e).__name__}", flush=True)
        return _camino_resp({"ok": False, "error": "No se pudo guardar. Intenta de nuevo."}, 500)
    print(f"[MAX-ORIG] Originador de {eb} registrado por {a.get('nombre')}", flush=True)
    return _camino_resp({"ok": True, "inmobiliaria": fila[2], "telefono": tel, "del_directorio": bool(dct)})


PROP_HOJA = "Propuestas PDF"
PROP_COLS = ["ID", "FECHA", "ARCHIVO", "DATOS"]


def _propuesta_guardar(pid, archivo, datos):
    """Guarda los datos de la propuesta (no el PDF) para regenerarla aunque MAX se reinicie."""
    try:
        libro, _ = _sheets_client()
        _get_o_crear_hoja(libro, PROP_HOJA, PROP_COLS).append_row(
            [pid, hora_gdl(), archivo, json.dumps(datos, ensure_ascii=False, default=str)[:49000]])
    except Exception as e:
        print(f"[MAX-ASESOR] No se pudo guardar la propuesta {pid}: {e}", flush=True)


def _propuesta_regenerar(pid):
    try:
        import propuesta as _propmod
        libro, _ = _sheets_client()
        sh = _get_o_crear_hoja(libro, PROP_HOJA, PROP_COLS)
        celda = sh.find(pid, in_column=1)
        if not celda:
            return None
        fila = sh.row_values(celda.row)
        datos = json.loads(fila[3])
        pdf = _propmod.generar_pdf(datos, detalle_fn=_detalle_con_respaldo)
        item = (pdf, fila[2] or "Propuesta_Acierta_Max.pdf", time.time())
        _PROPUESTAS_PDF[pid] = item
        print(f"[MAX-ASESOR] Propuesta {pid} regenerada desde la hoja", flush=True)
        return item
    except Exception as e:
        print(f"[MAX-ASESOR] No se pudo regenerar la propuesta {pid}: {e}", flush=True)
        return None


@app.route("/api/asesor/pdf/<pid>", methods=["GET"])
def api_asesor_pdf(pid):
    if not re.fullmatch(r"[0-9a-f]{28}", pid or ""):
        return "Liga no válida.", 404
    item = _PROPUESTAS_PDF.get(pid) or _propuesta_regenerar(pid)
    if not item:
        return "Esta propuesta ya no está disponible. Pídele a tu coach que te la reenvíe.", 404
    resp = app.response_class(item[0], mimetype="application/pdf")
    resp.headers["Content-Disposition"] = f'inline; filename="{item[1]}"'
    return resp


def wati_send_file(phone, contenido, nombre_archivo, caption="", mime="application/pdf"):
    phone_norm = _normalizar_phone_wati(phone)
    try:
        r = requests.post(f"{WATI_BASE_URL}/api/v1/sendSessionFile/{phone_norm}", headers=wati_headers(),
                          params={"caption": caption[:1000]},
                          files={"file": (nombre_archivo, io.BytesIO(contenido), mime)}, timeout=60)
        ok = r.status_code in (200, 201)
        try:
            cuerpo = r.json()
            if isinstance(cuerpo, dict) and cuerpo.get("result") is False:
                ok = False
        except Exception:
            cuerpo = r.text[:200]
        print(f"[MAX-WATI] Archivo a {phone_norm}: status={r.status_code} ok={ok} cuerpo={str(cuerpo)[:200]}", flush=True)
        return ok
    except Exception as e:
        print(f"[MAX-WATI] Error enviando archivo a {phone_norm}: {e}", flush=True)
        return False


def _drive_subir_pdf_publico(contenido, nombre_archivo, folio, nombre_cliente):
    from googleapiclient.http import MediaIoBaseUpload
    carpeta_id, _ = _drive_carpeta_cliente(folio or "SIN-FOLIO", nombre_cliente or "cliente")
    servicio = _drive_client()
    f = servicio.files().create(body={"name": nombre_archivo, "parents": [carpeta_id]},
                                media_body=MediaIoBaseUpload(io.BytesIO(contenido), mimetype="application/pdf"),
                                fields="id, webViewLink").execute()
    servicio.permissions().create(fileId=f["id"], body={"type": "anyone", "role": "reader"}).execute()
    return f.get("webViewLink") or f"https://drive.google.com/file/d/{f['id']}/view"


@app.route("/api/asesor/propuesta", methods=["POST", "OPTIONS"])
def api_asesor_propuesta():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json() or {}
    a = _asesor_de_token(d.get("token"))
    if not a:
        return _camino_resp({"ok": False, "error": "Tu sesión venció. Vuelve a entrar."}, 401)
    modo = d.get("modo") if d.get("modo") in ("vista", "enviar", "registrar", "liga") else "vista"
    cli = d.get("cliente") or {}
    nombre = _camino_limpiar(cli.get("nombre"), 80)
    tel = _camino_tel(cli.get("whatsapp"))
    if len(nombre) < 2:
        return _camino_resp({"ok": False, "error": "Escribe el nombre del cliente."}, 400)
    if modo in ("enviar", "registrar", "liga") and not tel:
        return _camino_resp({"ok": False, "error": "Falta el WhatsApp del cliente."}, 400)
    if not _camino_limite("asesorpdf:" + a["usuario"], 40, 3600):
        return _camino_resp({"ok": False, "error": "Demasiadas propuestas en poco tiempo. Espera un momento."}, 429)
    props, faltan = [], []
    for item in (d.get("propiedades") or [])[:12]:
        base = _prop_de_inventario(item.get("eb"), item.get("operacion", ""))
        if not base and item.get("eb") and (item.get("titulo") or item.get("precio")):
            eb_i = str(item.get("eb")).upper()
            base = {"eb": eb_i, "operacion": item.get("operacion", ""), "titulo": _camino_limpiar(item.get("titulo"), 160), "tipo": item.get("tipo", ""),
                    "precio": item.get("precio"), "municipio": item.get("municipio", ""), "colonia": item.get("colonia", ""), "recamaras": item.get("recamaras"),
                    "banos": item.get("banos"), "m2": item.get("m2"), "foto": item.get("foto", ""), "lat": item.get("lat"), "lon": item.get("lon"),
                    "liga": item.get("liga") or ""}
            print(f"[MAX-ASESOR] {eb_i} tomada de los datos de acierta.pro", flush=True)
        if not base:
            faltan.append(str(item.get("eb")))
            continue
        if not base.get("foto") and item.get("foto"):
            base["foto"] = item.get("foto")
        base["resumen"] = _camino_limpiar(item.get("resumen"), 600)
        base["ventajas"] = [_camino_limpiar(str(v).strip(" •-*\t"), 160).lstrip("'")
                            for v in (item.get("ventajas") or [])[:4] if str(v).strip(" •-*\t")]
        base["resumen"] = base["resumen"].lstrip("'")
        try:
            base["mediana_pm2"] = float(item.get("mediana_pm2")) if item.get("mediana_pm2") else None
            base["mediana_n"] = int(item.get("mediana_n")) if item.get("mediana_n") else None
        except (TypeError, ValueError):
            base["mediana_pm2"] = base["mediana_n"] = None
        props.append(base)
    if not props:
        return _camino_resp({"ok": False, "error": "Agrega al menos una propiedad del inventario."}, 400)
    import propuesta as _prop
    datos = {"cliente": {"nombre": nombre, "folio": _camino_limpiar(cli.get("folio"), 40)},
             "coach": {"nombre": a["nombre"], "telefono": _formato_tel_humano(a["telefono"]),
                       "cargo": "Director General" if a["usuario"] == "javier" else "Coach inmobiliario"},
             "trato": "usted" if d.get("trato") == "usted" else "tu",
             "genero": d.get("genero") if d.get("genero") in ("f", "m") else "",
             "inversion": bool(d.get("inversion")),
             "vio_en_sitio": bool(d.get("vio_en_sitio")),
             "criterios": _camino_limpiar(d.get("criterios"), 300), "nota": _camino_limpiar(d.get("nota"), 900),
             "propiedades": props}
    # --- REGISTRAR: el asesor la envió desde SU WhatsApp; aquí solo queda en el CRM y la bitácora ---
    if modo == "registrar":
        claves = ", ".join(p["eb"] for p in props)
        folio_r = datos["cliente"].get("folio") or ""
        try:
            fila = _crm_buscar_por_tel10(_ultimos10(tel)) if GOOGLE_CREDS_JSON else None
            if not fila and GOOGLE_CREDS_JSON:
                r = crm_crear_registro(tel, nombre, [{"codigo_eb": p["eb"], "titulo": p.get("titulo", ""), "liga": ""} for p in props],
                                       props[0].get("operacion", ""), vendedor_preferido=a["nombre"], busca=str(d.get("criterios") or "")[:200])
                folio_r = (r or {}).get("folio_crm") or folio_r
            elif fila:
                folio_r = fila.get("FOLIO") or folio_r
                col = {h: i + 1 for i, h in enumerate(CRM_COLUMNAS)}
                _crm_sheet().update_cell(fila["_fila"], col["ULTIMA_ACCION"], f"{hora_gdl()} propuesta PDF por WhatsApp del asesor ({claves})")
        except Exception as e:
            print(f"[MAX-ASESOR] No se pudo registrar en el CRM: {type(e).__name__}: {e}", flush=True)
        try:
            _actividad_sheet().append_row([hora_gdl(), a["telefono"], "propuesta", folio_r, f"{nombre} ({tel}) · {claves} · enviada desde el WhatsApp del asesor"[:500]])
        except Exception as e:
            print(f"[MAX-ASESOR] No se pudo registrar la actividad: {type(e).__name__}", flush=True)
        if _ultimos10(a["telefono"]) != _ultimos10(JAVIER_PHONE):
            notificar_interno(JAVIER_PHONE, f"📄 PROPUESTA ENVIADA por {a['nombre']} desde su WhatsApp\nCliente: {nombre} ({tel})\nPropiedades: {claves}",
                              f"Propuesta de {a['nombre']} a {nombre} | {claves}")
        print(f"[MAX-ASESOR] Propuesta registrada (envío desde el WhatsApp de {a['nombre']}) para {tel}: folio={folio_r}", flush=True)
        return _camino_resp({"ok": True, "folio": folio_r})

    try:
        datos["anexo"] = d.get("anexo", True) is not False
        pdf = _prop.generar_pdf(datos, detalle_fn=_detalle_con_respaldo)
    except Exception as e:
        print(f"[MAX-ASESOR] Error generando PDF: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No se pudo generar el PDF. Intenta de nuevo."}, 500)
    archivo = _prop.nombre_archivo(nombre)
    if modo == "vista":
        resp = app.response_class(pdf, mimetype="application/pdf")
        resp.headers["Content-Disposition"] = f'inline; filename="{archivo}"'
        origen = request.headers.get("Origin", "")
        if origen in CAMINO_ORIGENES:
            resp.headers["Access-Control-Allow-Origin"] = origen
            resp.headers["Vary"] = "Origin"
        if faltan:
            resp.headers["X-Propiedades-Omitidas"] = ",".join(faltan)
        return resp

    # --- LIGA: el coach la manda desde su propio WhatsApp (sin adjuntar el PDF) ---
    if modo == "liga":
        liga = ""
        try:
            if GOOGLE_CREDS_JSON:
                liga = _drive_subir_pdf_publico(pdf, archivo, datos["cliente"]["folio"], nombre)
        except Exception as e:
            print(f"[MAX-ASESOR] No se pudo subir a Drive ({e}); se usa liga de respaldo", flush=True)
        if not liga:
            pid = hashlib.sha256(os.urandom(24)).hexdigest()[:28]
            _PROPUESTAS_PDF[pid] = (pdf, archivo, time.time())
            _propuesta_guardar(pid, archivo, datos)
            liga = f"{request.host_url.rstrip('/').replace('http://', 'https://')}/api/asesor/pdf/{pid}"
        claves = ", ".join(p["eb"] for p in props)
        try:
            _actividad_sheet().append_row([hora_gdl(), a["telefono"], "propuesta", datos["cliente"]["folio"] or "",
                                           f"{nombre} ({tel}) · {claves} · liga enviada desde el WhatsApp del coach: {liga}"[:500]])
        except Exception:
            pass
        try:
            notificar_interno(JAVIER_PHONE, f"📄 PROPUESTA (liga desde el WhatsApp del coach)\nCoach: {a['nombre']}\nCliente: {nombre} ({tel})\nPropiedades: {claves}\nPDF: {liga}",
                              resumen_para_plantilla=f"Propuesta de {a['nombre']} para {nombre}: {liga}")
        except Exception:
            pass
        print(f"[MAX-ASESOR] Liga de propuesta para {nombre} ({claves}) de {a['nombre']}: {liga}", flush=True)
        return _camino_resp({"ok": True, "liga": liga})

    # --- ENVIAR ---
    folio = datos["cliente"]["folio"]
    liga = ""
    try:
        if GOOGLE_CREDS_JSON:
            liga = _drive_subir_pdf_publico(pdf, archivo, folio, nombre)
    except Exception as e:
        print(f"[MAX-ASESOR] No se pudo subir a Drive ({e}); se usa liga de respaldo", flush=True)
    if not liga:
        pid = hashlib.sha256(os.urandom(24)).hexdigest()[:28]
        _PROPUESTAS_PDF[pid] = (pdf, archivo, time.time())
        _propuesta_guardar(pid, archivo, datos)
        liga = f"{request.host_url.rstrip('/').replace('http://', 'https://')}/api/asesor/pdf/{pid}"
    primer = nombre.split()[0]
    n = len(props)
    claves = ", ".join(p["eb"] for p in props)
    caption = (f"Hola {primer}, soy {a['nombre']}, tu coach de Acierta Max. Te comparto la propuesta con "
               f"{n} propiedad{'es' if n != 1 else ''} que seleccioné para ti ({claves}). "
               f"Respóndeme con las claves que te interesen y agendamos tu visita.")
    via = "archivo"
    cliente_ok = wati_send_file(tel, pdf, archivo, caption)
    if not cliente_ok:
        via = "plantilla"
        cliente_ok = wati_send_template_message(tel, "seguimiento_cliente", [
            f"{primer}, tu coach {a['nombre']} te preparó una propuesta con {n} propiedad{'es' if n != 1 else ''} "
            f"({claves}). Puedes verla aquí: {liga}"])
    aviso = (f"📄 PROPUESTA ENVIADA — {folio or 'sin folio'}\n\nCliente: {nombre} ({tel})\n"
             f"Coach: {a['nombre']}\nPropiedades: {claves}\n"
             f"Entrega al cliente: {'✅ ' + ('PDF por WhatsApp' if via == 'archivo' else 'liga por plantilla') if cliente_ok else '❌ no se pudo entregar'}\n"
             f"PDF: {liga}")
    coach_ok = wati_send_file(a["telefono"], pdf, archivo, f"Copia de la propuesta para {nombre} ({claves})")
    if not coach_ok:
        coach_ok = notificar_interno(a["telefono"], aviso, f"Propuesta para {nombre} | {claves} | PDF: {liga}")
    if _ultimos10(a["telefono"]) != _ultimos10(JAVIER_PHONE):
        notificar_interno(JAVIER_PHONE, aviso, f"Propuesta de {a['nombre']} a {nombre} | {claves} | PDF: {liga}")
    try:
        _actividad_sheet().append_row([hora_gdl(), a["telefono"], "propuesta", folio,
                                       f"{nombre} ({tel}) · {claves} · {'entregada' if cliente_ok else 'NO entregada'} · {liga}"[:500]])
        if folio and GOOGLE_CREDS_JSON:
            fila = _crm_buscar_por_tel10(_ultimos10(tel))
            if fila and fila.get("FOLIO") == folio:
                col = {h: i + 1 for i, h in enumerate(CRM_COLUMNAS)}
                _crm_sheet().update_cell(fila["_fila"], col["ULTIMA_ACCION"], f"{hora_gdl()} propuesta PDF ({claves})")
    except Exception as e:
        print(f"[MAX-ASESOR] No se pudo registrar la propuesta en el CRM: {e}", flush=True)
    print(f"[MAX-ASESOR] Propuesta de {a['nombre']} a {tel}: cliente_ok={cliente_ok} via={via} coach_ok={coach_ok}", flush=True)
    return _camino_resp({"ok": True, "cliente_ok": cliente_ok, "via": via, "coach_ok": coach_ok,
                         "liga": liga, "omitidas": faltan})


def _formato_tel_humano(tel):
    d = _ultimos10(tel)
    return f"{d[:2]} {d[2:6]} {d[6:]}" if len(d) == 10 else str(tel or "")


@app.route("/health", methods=["GET"])
def health():
    """Para UptimeRobot (evita cold start de Render)."""
    return jsonify(status="ok", agente="MAX 2.0", ts=time.time())

# =====================================================================
# CAMPAÑA DE CORREO A CORREDORES · Bella Vittoria / Open House Día de Muertos
# =====================================================================
# Envía el correo de invitación (plantilla en bellavittoria.vip/corredores/
# correo_corredores.html) a todas las inmobiliarias con correo de la pestaña
# "Envío" del directorio, en tres rondas. Solo de 9:00 a 19:00 (Guadalajara),
# como máximo CAMP_CORR_POR_HORA por hora. Nunca repite a nadie en la misma
# ronda y excluye a quien pidió BAJA (columna BAJA, nota, liga de baja, o
# respuesta "BAJA" al correo). Registro en la hoja "Campaña Correo Corredores".
CAMP_CORR_RONDAS = [r.strip() for r in os.environ.get("CAMP_CORR_RONDAS", "2026-10-16,2026-10-23,2026-10-29").split(",") if r.strip()]
CAMP_CORR_POR_HORA = int(os.environ.get("CAMP_CORR_POR_HORA", "40") or 40)
CAMP_CORR_HOJA = "Campaña Correo Corredores"
CAMP_CORR_COLS = ["FECHA Y HORA", "RONDA", "CORREO", "INMOBILIARIA", "ESTADO"]
CAMP_CORR_BAJAS_HOJA = "Bajas Correo Corredores"
CAMP_CORR_BAJAS_COLS = ["FECHA Y HORA", "CORREO", "ORIGEN"]
CAMP_CORR_BAJAS_FIJAS = {"vsdesarrollador"}   # Grupo VS Desarrollador pidió baja (oct 2026)
CAMP_CORR_PLANTILLA_URL = "https://bellavittoria.vip/corredores/correo_corredores.html"
CAMP_CORR_ASUNTOS = {
    0: "4% de comisión en Bella Vittoria + su publicidad de Día de Muertos lista en 30 segundos",
    1: "Recordatorio: 4% en Bella Vittoria y Open House de Día de Muertos el sábado 31",
    2: "Este sábado 31: Open House de Día de Muertos en Bella Vittoria · 4% para corredores",
}
_CAMP_CORR = {"plantilla": "", "t_plantilla": 0, "envios": [], "sin_config_dia": "", "copia": set(), "imap_t": 0}
_RE_CORREO = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _camp_corr_token(correo):
    return hmac.new(_asesor_llave(), ("corrbaja:" + correo.lower()).encode(), hashlib.sha256).hexdigest()[:24]


def _camp_corr_hojas():
    libro, _ = _sheets_client()
    if not libro:
        return None, None
    return (_get_o_crear_hoja(libro, CAMP_CORR_HOJA, CAMP_CORR_COLS),
            _get_o_crear_hoja(libro, CAMP_CORR_BAJAS_HOJA, CAMP_CORR_BAJAS_COLS))


def _camp_corr_baja(correo, origen):
    try:
        _, shb = _camp_corr_hojas()
        if shb:
            shb.append_row([hora_gdl(), correo.lower(), origen])
            print(f"[MAX-CORREDORES] BAJA de {correo} ({origen})", flush=True)
    except Exception as e:
        print(f"[MAX-CORREDORES] No se pudo registrar baja de {correo}: {e}", flush=True)


def _camp_corr_plantilla():
    if _CAMP_CORR["plantilla"] and time.time() - _CAMP_CORR["t_plantilla"] < 3600:
        return _CAMP_CORR["plantilla"]
    r = requests.get(CAMP_CORR_PLANTILLA_URL, timeout=20)
    r.raise_for_status()
    r.encoding = "utf-8"
    _CAMP_CORR.update(plantilla=r.text, t_plantilla=time.time())
    return r.text


def _camp_corr_destinatarios(bajas):
    """[(correo, inmobiliaria)] sin duplicados ni bajas, de la pestaña Envío."""
    _DIR_CACHE["t"] = 0   # siempre fresco: la hoja pudo cambiar (bajas nuevas)
    vistos, salida = set(), []
    for f in _directorio():
        nombre = (f.get("Inmobiliaria") or "").strip()
        notas = (f.get("Notas Javier") or "").lower()
        if (f.get("BAJA") or "").strip() or "baja" in notas or _clave_inmob(nombre) in CAMP_CORR_BAJAS_FIJAS:
            continue
        for c in re.split(r"[;,\s/]+", f.get("Correo") or ""):
            c = c.strip().lower()
            if c and _RE_CORREO.match(c) and c not in vistos and c not in bajas:
                vistos.add(c)
                salida.append((c, nombre))
    return salida


def _camp_corr_revisar_rebotes(m, ya):
    """Avisos de 'no entregado' (mailer-daemon): la dirección se marca como rebotada y sale de la campaña."""
    nuevos = 0
    try:
        typ, data = m.search(None, '(SINCE "16-Oct-2026" FROM "mailer-daemon")')
        ids = (data[0].split() if data and data[0] else [])[-1500:]
        _, shb = _camp_corr_hojas()
        filas = []
        for num in ids:
            typ, md = m.fetch(num, "(BODY.PEEK[HEADER.FIELDS (X-FAILED-RECIPIENTS)] BODY.PEEK[TEXT]<0.3000>)")
            crudo = b"".join(p[1] for p in md if isinstance(p, tuple)).decode("utf-8", "ignore")
            dirs = set(re.findall(r"X-Failed-Recipients:\s*([^\s,]+@[^\s,]+)", crudo, re.I))
            if not dirs:
                dirs = set(re.findall(r"(?:para|to|a)\s*<?([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})>?", crudo[:1500], re.I))
            for d in dirs:
                d = d.strip("<>.;,").lower()
                if d and d not in ya and _RE_CORREO.match(d) and not d.endswith(("googlemail.com", "google.com")) and d != GMAIL_USER.lower():
                    filas.append([hora_gdl(), d, "rebotado (no existe o no acepta correo)"])
                    ya.add(d); nuevos += 1
        if filas and shb:
            shb.append_rows(filas)
        print(f"[MAX-CORREDORES] Rebotes revisados: {len(ids)} avisos, {nuevos} direcciones nuevas marcadas como rebotadas", flush=True)
    except Exception as e:
        print(f"[MAX-CORREDORES] No se pudieron revisar los rebotes: {e}", flush=True)
    return nuevos


def _camp_corr_revisar_respuestas_baja(forzar=False):
    """Lee el buzón (solo lectura): registra como baja a quien respondió BAJA y quita las direcciones que rebotan."""
    if not forzar and time.time() - _CAMP_CORR["imap_t"] < 1800:
        return
    _CAMP_CORR["imap_t"] = time.time()
    import imaplib, email as _email
    from email.utils import parseaddr
    host = os.environ.get("MAIL_IMAP_HOST") or ("imap.gmail.com" if "gmail" in MAIL_SMTP_HOST else MAIL_SMTP_HOST)
    try:
        m = imaplib.IMAP4_SSL(host, int(os.environ.get("MAIL_IMAP_PORT", "993")), timeout=30)
        m.login(GMAIL_USER, GMAIL_PASS)
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, '(SINCE "16-Oct-2026")')
        nuevos = 0
        _, shb = _camp_corr_hojas()
        ya = {r[1].lower() for r in (shb.get_all_values()[1:] if shb else []) if len(r) > 1}
        _camp_corr_revisar_rebotes(m, ya)
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, '(SINCE "16-Oct-2026")')
        for num in (data[0].split() if data and data[0] else [])[-300:]:
            typ, md = m.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)] BODY.PEEK[TEXT]<0.400>)")
            crudo = b"".join(p[1] for p in md if isinstance(p, tuple)).decode("utf-8", "ignore")
            remitente = parseaddr(_email.message_from_string(crudo).get("From", ""))[1].lower()
            cuerpo = crudo.lower()
            if remitente and remitente not in ya and re.search(r"(^|\n)\s*baja\b", cuerpo):
                _camp_corr_baja(remitente, "respondió BAJA por correo")
                ya.add(remitente); nuevos += 1
        m.logout()
        if nuevos:
            print(f"[MAX-CORREDORES] {nuevos} bajas nuevas por respuesta de correo", flush=True)
    except Exception as e:
        print(f"[MAX-CORREDORES] No se pudo revisar el buzón ({host}): {e}", flush=True)


def _camp_corr_enviar(correo, inmobiliaria, ronda_idx):
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.utils import formataddr
    import html as _h
    baja = f"{MAX_URL_PUBLICA}/api/corredores/baja?e={quote(correo)}&t={_camp_corr_token(correo)}"
    cuerpo = (_camp_corr_plantilla()
              .replace("{{BASE}}", "https://bellavittoria.vip")
              .replace("{{INMOBILIARIA}}", _h.escape(inmobiliaria or "su inmobiliaria"))
              .replace("{{BAJA_URL}}", baja))
    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr(("Javier Mendoza · Acierta Max", GMAIL_USER))
    msg["To"] = correo
    msg["Reply-To"] = GMAIL_USER
    msg["Subject"] = CAMP_CORR_ASUNTOS.get(ronda_idx, CAMP_CORR_ASUNTOS[0])
    msg["List-Unsubscribe"] = f"<{baja}>, <mailto:{GMAIL_USER}?subject=BAJA>"
    texto = (f"Hola, colegas de {inmobiliaria or 'su inmobiliaria'}:\n\n4% de comisión (IVA incluido) en Bella Vittoria del 14 de octubre "
             "al 15 de noviembre. 16 departamentos de entrega inmediata en Lomas de la Victoria, Guadalajara (donde se juntan Guadalajara, Zapopan y Tlaquepaque), desde $3,450,000, "
             "abajo de su avalúo. Open House de Día de Muertos: sábado 31 de octubre, 10:00 a 14:00.\n\n"
             "Su publicidad con su logotipo, lista en 30 segundos: https://bellavittoria.vip/corredores/\n"
             "Registren a su cliente al WhatsApp 33 2497 0007 antes de la visita.\n\nJavier Mendoza Salinas · Acierta Max\n"
             f"Para no recibir más correos: {baja}")
    msg.attach(MIMEText(texto, "plain", "utf-8"))
    msg.attach(MIMEText(cuerpo, "html", "utf-8"))
    with _smtp_conexion(timeout=30) as s:
        s.send_message(msg)


def _camp_corr_paso():
    # Candado: la campaña solo sale desde el correo de Acierta (no desde Gmail u otra cuenta).
    remitente_ok = GMAIL_USER.lower().endswith("@acierta.com.mx") or os.environ.get("CAMP_CORR_REMITENTE_LIBRE") == "1"
    if GMAIL_USER and not remitente_ok:
        hoy = hora_gdl()[:10]
        if _CAMP_CORR["sin_config_dia"] != hoy:
            _CAMP_CORR["sin_config_dia"] = hoy
            print(f"[MAX-CORREDORES] El remitente configurado no es @acierta.com.mx: la campaña espera.", flush=True)
        return
    if not (GMAIL_USER and GMAIL_PASS):
        hoy = hora_gdl()[:10]
        if _CAMP_CORR["sin_config_dia"] != hoy:
            _CAMP_CORR["sin_config_dia"] = hoy
            print("[MAX-CORREDORES] Correo sin configurar (GMAIL_USER/GMAIL_PASS): la campaña espera.", flush=True)
        return
    ahora = hora_gdl(); hoy, hora = ahora[:10], int(ahora[11:13])
    activas = [i for i, r in enumerate(CAMP_CORR_RONDAS) if r <= hoy]
    if not activas or not (9 <= hora < 19):
        return
    ronda_idx = activas[-1]; ronda = CAMP_CORR_RONDAS[ronda_idx]
    _camp_corr_revisar_respuestas_baja()
    sh, shb = _camp_corr_hojas()
    if not sh:
        return
    log = sh.get_all_values()[1:]
    bajas = {r[1].lower() for r in (shb.get_all_values()[1:] if shb else []) if len(r) > 1}
    ya = {r[2].lower() for r in log if len(r) > 4 and r[1] == ronda and r[4] in ("ENVIADO", "COPIA")}
    # Copia de control a Javier al arrancar cada ronda
    if f"COPIA-{ronda}" not in {(r[2] if len(r) > 2 else "") for r in log if len(r) > 1 and r[1] == ronda} and ronda not in _CAMP_CORR["copia"]:
        for c in {GMAIL_USER.lower(), "javiermendosalinas@gmail.com"}:
            try:
                _camp_corr_enviar(c, "Acierta Max (copia de control)", ronda_idx)
            except Exception as e:
                print(f"[MAX-CORREDORES] Falló la copia de control a {c}: {e}", flush=True)
        sh.append_row([ahora, ronda, f"COPIA-{ronda}", "Copia de control a Javier", "COPIA"])
        _CAMP_CORR["copia"].add(ronda)
    hace_una_hora = time.time() - 3600
    _CAMP_CORR["envios"] = [t for t in _CAMP_CORR["envios"] if t > hace_una_hora]
    cupo = CAMP_CORR_POR_HORA - len(_CAMP_CORR["envios"])
    if cupo <= 0:
        return
    pendientes = [d for d in _camp_corr_destinatarios(bajas) if d[0] not in ya]
    if not pendientes:
        return
    filas, fallas = [], 0
    for correo, inmo in pendientes[:cupo]:
        try:
            _camp_corr_enviar(correo, inmo, ronda_idx)
            fila = [hora_gdl(), ronda, correo, inmo, "ENVIADO"]
            _CAMP_CORR["envios"].append(time.time())
            fallas = 0
        except Exception as e:
            fallas += 1
            fila = [hora_gdl(), ronda, correo, inmo, f"ERROR: {str(e)[:80]}"]
        filas.append(fila)
        # Se anota en cuanto sale: si MAX se reinicia a media tanda, no repite a nadie.
        for intento in range(3):
            try:
                sh.append_row(fila); break
            except Exception:
                time.sleep(3 + intento * 4)
        if fallas >= 3:
            print("[MAX-CORREDORES] Tres fallas seguidas: pauso esta tanda.", flush=True)
            break
        time.sleep(random.uniform(20, 40))
    if filas:
        ok = sum(1 for f in filas if f[4] == "ENVIADO")
        print(f"[MAX-CORREDORES] Ronda {ronda}: {ok} enviados en esta tanda, {len(pendientes) - ok} pendientes", flush=True)


def _loop_camp_corredores():
    time.sleep(90)
    try:
        if GMAIL_USER and GMAIL_PASS:
            _camp_corr_revisar_respuestas_baja(forzar=True)
    except Exception as e:
        print(f"[MAX-CORREDORES] Revisión inicial del buzón falló: {e}", flush=True)
    while True:
        try:
            _camp_corr_paso()
        except Exception as e:
            print(f"[MAX-CORREDORES] Error: {e}", flush=True)
        time.sleep(600)


if os.environ.get("CAMP_CORREDORES", "1") != "0":
    threading.Thread(target=_loop_camp_corredores, daemon=True).start()


@app.route("/api/corredores/baja", methods=["GET", "POST"])
def api_corredores_baja():
    correo = (request.args.get("e") or "").strip().lower()
    token = request.args.get("t") or ""
    if not (correo and _RE_CORREO.match(correo) and hmac.compare_digest(token, _camp_corr_token(correo))):
        return ("<p style='font-family:Arial'>Liga no válida.</p>", 400, {"Content-Type": "text/html; charset=utf-8"})
    threading.Thread(target=_camp_corr_baja, args=(correo, "liga de baja"), daemon=True).start()
    return ("<div style='font-family:Arial;max-width:480px;margin:60px auto;text-align:center'>"
            "<h2>Listo</h2><p>Ya no recibirá más correos de esta campaña de Acierta Max.</p>"
            "<p style='color:#777;font-size:13px'>Si fue un error, escríbanos a javier.mendoza@acierta.com.mx.</p></div>",
            200, {"Content-Type": "text/html; charset=utf-8"})


# =====================================================================
# ALTA DE COACH ACIERTA (acierta.pro/coach-alta.html)
# =====================================================================
# Seis pasos: 1) bienvenida (nombre y WhatsApp); 2) identidad (INE por ambos
# lados, Constancia de Situación Fiscal y RFC) a una carpeta PRIVADA de Drive;
# 3) aceptación del convenio, la carta de independencia y el aviso de
# privacidad; 4) el coach envía "ALTA ######" desde SU WhatsApp a MAX, lo que
# verifica su teléfono y equivale a su firma (cláusula DUODÉCIMA BIS);
# 5) constancia en PDF con fecha, hora, versión y huella SHA-256 del texto
# aceptado (Drive + WhatsApp); 6) contraseña. El acceso al portal se activa
# solo cuando Javier lo aprueba con la liga que recibe por correo.
import secrets as _secrets
COACH_CONV_VERSION = "1.1 · 20-oct-2026"
COACH_HOJA = "Coaches Acierta"
COACH_COLS = ["ID", "FECHA ALTA", "NOMBRE", "WHATSAPP", "CORREO", "RFC", "REGIMEN", "CERTIFICACIONES", "ESTATUS",
              "CARPETA_DRIVE", "ACEPTO_FECHA", "ACEPTO_IP", "ACEPTO_NAVEGADOR", "CODIGO", "FIRMA_FECHA",
              "HASH_CONVENIO", "CONSTANCIA", "CLAVE_HASH", "APROBADO_FECHA"]
COACH_DRIVE_RAIZ = "Acierta Max — Coaches Acierta (privado)"
_COACH_CACHE = {"t": 0, "filas": []}
_RE_ALTA = re.compile(r"^\s*ALTA\s*(\d{6})\s*$", re.I)


def _coach_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, COACH_HOJA, COACH_COLS) if libro else None


def _coach_filas(fresco=False):
    if not fresco and time.time() - _COACH_CACHE["t"] < 120:
        return _COACH_CACHE["filas"]
    sh = _coach_hoja()
    v = sh.get_all_values() if sh else []
    filas = []
    for i, r in enumerate(v[1:], start=2):
        d = dict(zip(COACH_COLS, r + [""] * (len(COACH_COLS) - len(r))))
        d["_fila"] = i
        filas.append(d)
    _COACH_CACHE.update(t=time.time(), filas=filas)
    return filas


def _coach_por_id(cid):
    if not cid:
        return None
    return next((f for f in _coach_filas(fresco=True) if f["ID"] == cid), None)


def _coach_actualizar(fila, cambios):
    sh = _coach_hoja()
    for k, v in cambios.items():
        sh.update_cell(fila["_fila"], COACH_COLS.index(k) + 1, v)
        fila[k] = v
    _COACH_CACHE["t"] = 0


def _coach_hash_clave(clave):
    sal = _secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", clave.encode(), sal.encode(), 200_000).hex()
    return f"pbkdf2${sal}${h}"


def _coach_clave_ok(clave, guardada):
    try:
        _, sal, h = guardada.split("$")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", clave.encode(), sal.encode(), 200_000).hex(), h)
    except Exception:
        return False


def _convenio_texto(nombre="[NOMBRE COMPLETO]", rfc="[RFC]", regimen="[RÉGIMEN FISCAL]"):
    t = open(os.path.join(os.path.dirname(__file__), "recursos", "convenio_coach.md"), encoding="utf-8").read()
    seguro = os.environ.get("COACH_SEGURO", "")
    reemplazos = {
        "{{NOMBRE}}": nombre, "{{RFC}}": rfc, "{{REGIMEN}}": regimen,
        "{{CUOTA}}": os.environ.get("COACH_CUOTA", "[cuota por definir]"),
        "{{DIAS_CUOTA}}": os.environ.get("COACH_DIAS_CUOTA", "5"),
        "{{DIAS_PAGO}}": os.environ.get("COACH_DIAS_PAGO", "[por definir]"),
        "{{PENA}}": os.environ.get("COACH_PENA", "[monto por definir]"),
        "{{SEGURO}}": seguro or "Opcional. EL ASESOR podrá contratar un seguro de responsabilidad civil profesional y entregar copia de la póliza a ACIERTA.",
    }
    for k, v in reemplazos.items():
        t = t.replace(k, v)
    return t


def _coach_drive_carpeta(nombre, tel10):
    raiz = _drive_obtener_o_crear_carpeta(COACH_DRIVE_RAIZ)
    return _drive_obtener_o_crear_carpeta(f"{nombre} · {tel10}"[:100].replace("/", "-"), raiz)


def _coach_drive_subir(carpeta_id, contenido, nombre_archivo, mime):
    from googleapiclient.http import MediaIoBaseUpload
    f = _drive_client().files().create(body={"name": nombre_archivo, "parents": [carpeta_id]},
                                       media_body=MediaIoBaseUpload(io.BytesIO(contenido), mimetype=mime),
                                       fields="id, webViewLink").execute()
    return f.get("webViewLink") or f"https://drive.google.com/file/d/{f['id']}/view"


def _coach_dataurl(valor, max_bytes=6_000_000):
    m = re.match(r"^data:([\w/+.-]+);base64,(.+)$", str(valor or ""), re.S)
    if not m:
        return None, None
    mime = m.group(1).lower()
    if mime not in ("image/jpeg", "image/png", "image/webp", "application/pdf"):
        return None, None
    datos = _b64.b64decode(m.group(2))
    return (datos, mime) if 0 < len(datos) <= max_bytes else (None, None)


def _coach_correo(destinos, asunto, html_cuerpo):
    from email.mime.text import MIMEText
    from email.utils import formataddr
    if not (GMAIL_USER and GMAIL_PASS):
        return False
    try:
        msg = MIMEText(html_cuerpo, "html", "utf-8")
        msg["From"] = formataddr(("MAX · Acierta Max", GMAIL_USER))
        msg["To"] = ", ".join(destinos)
        msg["Subject"] = asunto
        with _smtp_conexion(timeout=30) as s:
            s.send_message(msg)
        return True
    except Exception as e:
        print(f"[MAX-COACH] No se pudo enviar correo: {e}", flush=True)
        return False


def _coach_constancia_pdf(f):
    """Convenio completo + hoja de constancia de aceptación electrónica."""
    from fpdf import FPDF
    rec = os.path.join(os.path.dirname(__file__), "recursos", "fuentes")
    pdf = FPDF(format="Letter")
    pdf.set_margins(20, 18, 20)
    pdf.set_auto_page_break(True, 18)
    for estilo, archivo in (("", "Regular"), ("B", "Bold")):
        pdf.add_font("Poppins", estilo, os.path.join(rec, f"Poppins-{archivo}.ttf"))
    pdf.add_page()
    texto = _convenio_texto(f["NOMBRE"], f["RFC"] or "[RFC]", f["REGIMEN"] or "[RÉGIMEN FISCAL]")
    for linea in texto.split("\n"):
        linea = linea.rstrip()
        if not linea:
            pdf.ln(2); continue
        if linea.startswith("# "):
            pdf.set_font("Poppins", "B", 13); pdf.multi_cell(0, 6.5, linea[2:], new_x="LMARGIN", new_y="NEXT"); pdf.ln(1); continue
        if linea.startswith("## "):
            pdf.ln(2); pdf.set_font("Poppins", "B", 11); pdf.multi_cell(0, 6, linea[3:], new_x="LMARGIN", new_y="NEXT"); continue
        pdf.set_font("Poppins", "", 9)
        pdf.multi_cell(0, 4.6, linea, markdown=True, new_x="LMARGIN", new_y="NEXT")
    pdf.add_page()
    pdf.set_font("Poppins", "B", 13); pdf.multi_cell(0, 7, "Constancia de aceptación electrónica", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Poppins", "", 9.5)
    datos = [
        ("Documento", "Convenio de Membresía a la Red de Asesores Independientes Acierta, Anexo A (carta de independencia) y Aviso de Privacidad de Acierta Max"),
        ("Versión", COACH_CONV_VERSION),
        ("Huella SHA-256 del texto aceptado", f["HASH_CONVENIO"]),
        ("Coach Acierta", f["NOMBRE"]), ("WhatsApp verificado", f["WHATSAPP"]), ("Correo", f["CORREO"]),
        ("RFC", f["RFC"]), ("Régimen fiscal", f["REGIMEN"]),
        ("Aceptación en acierta.pro", f"{f['ACEPTO_FECHA']} (hora de Guadalajara) · IP {f['ACEPTO_IP']}"),
        ("Navegador", (f["ACEPTO_NAVEGADOR"] or "")[:150]),
        ("Firma por código de WhatsApp", f"Código {f['CODIGO']} recibido desde {f['WHATSAPP']} el {f['FIRMA_FECHA']} (hora de Guadalajara)"),
        ("Fundamento", "Artículos 1803 y 1834 bis del Código Civil Federal; 89 y siguientes del Código de Comercio; cláusula DUODÉCIMA BIS del convenio."),
    ]
    for k, v in datos:
        pdf.set_font("Poppins", "B", 9.5); pdf.multi_cell(0, 5.2, k, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Poppins", "", 9.5); pdf.multi_cell(0, 5.2, str(v or "—"), new_x="LMARGIN", new_y="NEXT"); pdf.ln(1.5)
    pdf.ln(3); pdf.set_font("Poppins", "", 8)
    pdf.multi_cell(0, 4.2, "Acierta Max conserva esta constancia y el expediente del Coach (identificación y constancia fiscal) en una carpeta privada. Copia enviada al Coach por WhatsApp.", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _coach_firmar(phone, codigo):
    """Llamado desde el webhook cuando llega 'ALTA ######'. Regresa el texto de respuesta."""
    tel10 = _ultimos10(phone)
    filas = _coach_filas(fresco=True)
    f = next((x for x in filas if x["CODIGO"] == codigo and x["ESTATUS"] == "ACEPTADO"), None)
    if not f:
        return "No encontré una alta pendiente con ese código. Revisa el número en acierta.pro/coach-alta.html."
    if f["WHATSAPP"] != tel10:
        return "Ese código debe enviarse desde el WhatsApp que registraste en tu alta."
    _coach_actualizar(f, {"FIRMA_FECHA": hora_gdl(), "ESTATUS": "FIRMADO"})
    def _constancia():
        try:
            pdf = _coach_constancia_pdf(f)
            nombre = f"Constancia convenio Coach Acierta · {f['NOMBRE']}.pdf"
            url = _coach_drive_subir(f["CARPETA_DRIVE"], pdf, nombre, "application/pdf") if f["CARPETA_DRIVE"] else ""
            _coach_actualizar(f, {"CONSTANCIA": url})
            wati_send_file(phone, pdf, nombre, caption="Tu convenio y la constancia de tu firma electrónica. Guárdalos.")
            if f["CORREO"]:
                _coach_correo([f["CORREO"]], "Tu convenio Coach Acierta firmado",
                              f"<p>Hola {f['NOMBRE']}:</p><p>Quedó registrada tu firma electrónica del Convenio de Membresía "
                              f"(versión {COACH_CONV_VERSION}). Te enviamos el PDF por WhatsApp.</p><p>Acierta Max</p>")
        except Exception:
            import traceback
            print(f"[MAX-COACH] Error en constancia de {f['NOMBRE']}:\n{traceback.format_exc()}", flush=True)
    threading.Thread(target=_constancia, daemon=True).start()
    print(f"[MAX-COACH] Firma de convenio: {f['NOMBRE']} ({tel10})", flush=True)
    return (f"✅ ¡Listo, {f['NOMBRE'].split()[0]}! Quedó registrada tu firma del Convenio de Membresía Coach Acierta. "
            "En un momento te llega tu constancia en PDF. Regresa a la página de alta para crear tu contraseña.")


def _coach_token_aprobar(cid):
    return hmac.new(_asesor_llave(), ("coachaprobar:" + cid).encode(), hashlib.sha256).hexdigest()[:24]


def _coaches_activos():
    salida = {}
    try:
        for f in _coach_filas():
            if f["ESTATUS"] == "ACTIVO" and f["CLAVE_HASH"]:
                salida[f["WHATSAPP"]] = {"usuario": f["WHATSAPP"], "nombre": f["NOMBRE"],
                                         "telefono": "521" + f["WHATSAPP"], "clave": f["CLAVE_HASH"]}
    except Exception as e:
        print(f"[MAX-COACH] Coaches no disponibles: {e}", flush=True)
    return salida


@app.route("/api/coach/convenio", methods=["GET", "OPTIONS"])
def api_coach_convenio():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    return _camino_resp({"ok": True, "version": COACH_CONV_VERSION, "texto": _convenio_texto()})


@app.route("/api/coach/alta/iniciar", methods=["POST", "OPTIONS"])
def api_coach_alta_iniciar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    if not _camino_limite("coachalta:ip:" + _camino_ip(), 8, 3600):
        return _camino_resp({"ok": False, "error": "Demasiados intentos. Intenta más tarde."}, 429)
    d = _asesor_json(8192) or {}
    nombre = re.sub(r"\s+", " ", str(d.get("nombre") or "")).strip()[:80]
    tel10 = _ultimos10(str(d.get("whatsapp") or ""))
    correo = str(d.get("correo") or "").strip().lower()[:120]
    if len(nombre.split()) < 2 or len(tel10) != 10 or (correo and not _RE_CORREO.match(correo)):
        return _camino_resp({"ok": False, "error": "Escribe tu nombre completo, tu WhatsApp de 10 dígitos y un correo válido."}, 400)
    filas = _coach_filas(fresco=True)
    previa = next((f for f in filas if f["WHATSAPP"] == tel10 and f["ESTATUS"] in ("ACTIVO", "PENDIENTE_APROBACION")), None)
    if previa:
        return _camino_resp({"ok": False, "error": "Ese WhatsApp ya tiene un alta " + ("activa: entra al portal con tu contraseña." if previa["ESTATUS"] == "ACTIVO" else "en revisión. Te avisaremos al aprobarla.")}, 409)
    cid = _secrets.token_urlsafe(16)
    _coach_hoja().append_row([cid, hora_gdl(), nombre, tel10, correo] + [""] * 3 + ["INICIADO"] + [""] * 10)
    _COACH_CACHE["t"] = 0
    print(f"[MAX-COACH] Alta iniciada: {nombre} ({tel10})", flush=True)
    return _camino_resp({"ok": True, "id": cid})


@app.route("/api/coach/alta/documentos", methods=["POST", "OPTIONS"])
def api_coach_alta_documentos():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(20_000_000) or {}
    f = _coach_por_id(d.get("id"))
    if not f or f["ESTATUS"] not in ("INICIADO", "DOCUMENTOS"):
        return _camino_resp({"ok": False, "error": "Tu alta no se encontró o ya avanzó. Vuelve a empezar."}, 404)
    rfc = re.sub(r"[^A-ZÑ&0-9]", "", str(d.get("rfc") or "").upper())[:13]
    regimen = str(d.get("regimen") or "").strip()[:80]
    if not re.match(r"^[A-ZÑ&]{4}\d{6}[A-Z0-9]{3}$", rfc) or not regimen:
        return _camino_resp({"ok": False, "error": "Revisa tu RFC (13 caracteres, persona física) y tu régimen fiscal."}, 400)
    docs = {}
    for k, etiqueta in (("ine_frente", "INE frente"), ("ine_reverso", "INE reverso"), ("csf", "Constancia de Situación Fiscal")):
        datos, mime = _coach_dataurl(d.get(k))
        if not datos:
            return _camino_resp({"ok": False, "error": f"Falta o no es válido: {etiqueta} (JPG, PNG o PDF de hasta 6 MB)."}, 400)
        docs[etiqueta] = (datos, mime)
    try:
        carpeta = _coach_drive_carpeta(f["NOMBRE"], f["WHATSAPP"])
        for etiqueta, (datos, mime) in docs.items():
            ext = {"application/pdf": "pdf", "image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
            _coach_drive_subir(carpeta, datos, f"{etiqueta} · {f['NOMBRE']}.{ext}", mime)
    except Exception as e:
        print(f"[MAX-COACH] Error al guardar documentos: {e}", flush=True)
        return _camino_resp({"ok": False, "error": "No pudimos guardar tus documentos. Intenta de nuevo."}, 500)
    _coach_actualizar(f, {"RFC": rfc, "REGIMEN": regimen, "CERTIFICACIONES": str(d.get("cert") or "")[:200],
                          "CARPETA_DRIVE": carpeta, "ESTATUS": "DOCUMENTOS"})
    return _camino_resp({"ok": True})


@app.route("/api/coach/alta/aceptar", methods=["POST", "OPTIONS"])
def api_coach_alta_aceptar():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(8192) or {}
    f = _coach_por_id(d.get("id"))
    if not f or f["ESTATUS"] not in ("DOCUMENTOS", "ACEPTADO"):
        return _camino_resp({"ok": False, "error": "Primero sube tus documentos."}, 400)
    if not (d.get("convenio") is True and d.get("independencia") is True and d.get("privacidad") is True):
        return _camino_resp({"ok": False, "error": "Para continuar debes aceptar las tres casillas."}, 400)
    texto = _convenio_texto(f["NOMBRE"], f["RFC"], f["REGIMEN"])
    codigo = f"{_secrets.randbelow(900000) + 100000}"
    _coach_actualizar(f, {"ACEPTO_FECHA": hora_gdl(), "ACEPTO_IP": _camino_ip(),
                          "ACEPTO_NAVEGADOR": (request.headers.get("User-Agent") or "")[:200],
                          "HASH_CONVENIO": hashlib.sha256(texto.encode()).hexdigest(),
                          "CODIGO": codigo, "ESTATUS": "ACEPTADO"})
    return _camino_resp({"ok": True, "codigo": codigo, "wa": f"https://wa.me/523333777337?text=ALTA%20{codigo}"})


@app.route("/api/coach/alta/estado", methods=["POST", "OPTIONS"])
def api_coach_alta_estado():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    f = _coach_por_id((_asesor_json(2048) or {}).get("id"))
    return _camino_resp({"ok": bool(f), "estatus": f["ESTATUS"] if f else ""})


@app.route("/api/coach/alta/clave", methods=["POST", "OPTIONS"])
def api_coach_alta_clave():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = _asesor_json(4096) or {}
    f = _coach_por_id(d.get("id"))
    clave = str(d.get("clave") or "")
    if not f or f["ESTATUS"] != "FIRMADO":
        return _camino_resp({"ok": False, "error": "Primero firma tu convenio con el código por WhatsApp."}, 400)
    if len(clave) < 8 or not re.search(r"\d", clave) or not re.search(r"[A-Za-zÁÉÍÓÚáéíóúÑñ]", clave):
        return _camino_resp({"ok": False, "error": "Tu contraseña debe tener al menos 8 caracteres, con letras y números."}, 400)
    _coach_actualizar(f, {"CLAVE_HASH": _coach_hash_clave(clave), "ESTATUS": "PENDIENTE_APROBACION"})
    liga = f"{MAX_URL_PUBLICA}/api/coach/alta/aprobar?id={f['ID']}&t={_coach_token_aprobar(f['ID'])}"
    resumen = (f"Nuevo Coach Acierta por aprobar: {f['NOMBRE']} · WhatsApp {f['WHATSAPP']} · RFC {f['RFC']} · "
               f"{f['CERTIFICACIONES'] or 'sin certificaciones declaradas'}.")
    _coach_correo([GMAIL_USER, "javiermendosalinas@gmail.com"], f"Aprobar Coach Acierta: {f['NOMBRE']}",
                  f"<p>{resumen}</p><p>Expediente: <a href='https://drive.google.com/drive/folders/{f['CARPETA_DRIVE']}'>carpeta privada en Drive</a>"
                  f"{' · <a href=' + chr(39) + f['CONSTANCIA'] + chr(39) + '>constancia</a>' if f['CONSTANCIA'] else ''}</p>"
                  f"<p>Cuando verifiques sus documentos y su membresía, aprueba su acceso: <a href='{liga}'><b>Aprobar acceso</b></a></p>")
    try:
        wati_send_text(JAVIER_PHONE, f"🆕 {resumen}\nAprobar acceso: {liga}", copiar=False)
    except Exception:
        pass
    return _camino_resp({"ok": True})


@app.route("/api/coach/alta/aprobar", methods=["GET"])
def api_coach_alta_aprobar():
    cid = request.args.get("id") or ""
    if not hmac.compare_digest(request.args.get("t") or "", _coach_token_aprobar(cid)):
        return ("<p style='font-family:Arial'>Liga no válida.</p>", 400, {"Content-Type": "text/html; charset=utf-8"})
    f = _coach_por_id(cid)
    if not f:
        return ("<p style='font-family:Arial'>No encontré esa alta.</p>", 404, {"Content-Type": "text/html; charset=utf-8"})
    if f["ESTATUS"] == "PENDIENTE_APROBACION":
        _coach_actualizar(f, {"ESTATUS": "ACTIVO", "APROBADO_FECHA": hora_gdl()})
        print(f"[MAX-COACH] Acceso aprobado: {f['NOMBRE']}", flush=True)
        aviso = (f"🎉 ¡Bienvenido a la red, {f['NOMBRE'].split()[0]}! Tu acceso como Coach Acierta ya está activo. "
                 "Entra en acierta.pro/asesor.html: elige tu nombre y usa la contraseña que creaste.")
        try:
            wati_send_text("521" + f["WHATSAPP"], aviso, copiar=False)
        except Exception:
            pass
        if f["CORREO"]:
            _coach_correo([f["CORREO"]], "Tu acceso Coach Acierta está activo", f"<p>{aviso}</p>")
    estado = "activo" if f["ESTATUS"] == "ACTIVO" else f["ESTATUS"].lower()
    return (f"<div style='font-family:Arial;max-width:520px;margin:60px auto;text-align:center'><h2>{f['NOMBRE']}</h2>"
            f"<p>Acceso al portal: <b>{estado}</b>.</p></div>", 200, {"Content-Type": "text/html; charset=utf-8"})









# =====================================================================
# ORIGINADOR AUTOMÁTICO (NeoJaus)
# =====================================================================
# Con la clave NJ-xxxx, MAX abre la ficha pública de NeoJaus, toma su
# identificador interno y consulta el servicio público de NeoJaus
# (/api/v2/properties/<uid>/agent-process) que entrega, sin contraseña,
# el nombre del asesor, su inmobiliaria y su asociación. El teléfono
# personal NO es público (NeoJaus lo da solo con sesión iniciada): se
# toma de la hoja Originadores o del directorio de inmobiliarias.
# EasyBroker: la llave de API de Acierta no tiene acceso a la bolsa MLS
# (403), así que para EB-xxxx solo se usa lo registrado en la hoja.
_NJ_MAPA = {"t": 0, "m": {}}
_ORIG_AUTO_CACHE = {}
_UA_NJ = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140 Safari/537.36", "Accept": "application/json, text/html"}


def _nj_mapa():
    """NJ-xxxx -> (url_fuente, agente) de la bolsa NeoJaus (caché de 6 h)."""
    if _NJ_MAPA["m"] and time.time() - _NJ_MAPA["t"] < 6 * 3600:
        return _NJ_MAPA["m"]
    try:
        datos = requests.get(_URL_BOLSA + "data.json", timeout=60).json()
        m = {str(x.get("eb", "")).upper(): (x.get("url_fuente", ""), x.get("agente", "")) for x in datos if x.get("eb")}
        for x in datos:   # la misma propiedad publicada también en EasyBroker: su clave EB hereda al originador
            for g in x.get("tambien_en") or []:
                c = str((g or {}).get("clave", "") if isinstance(g, dict) else g).upper()
                if c.startswith("EB-") and c not in m:
                    m[c] = (x.get("url_fuente", ""), x.get("agente", ""))
        _NJ_MAPA.update(t=time.time(), m=m)
    except Exception as e:
        print(f"[MAX-ORIG] Bolsa NeoJaus no disponible: {e}", flush=True)
    return _NJ_MAPA["m"]


def _orig_registrado(clave, agente=""):
    try:
        v = _orig_sheet().get_all_values()
    except Exception:
        return None
    h = v[0] if v else ORIG_COLUMNAS
    regs = [dict(zip(h, r)) for r in v[1:]]
    r = next((x for x in reversed(regs) if x.get("CLAVE") == clave), None)
    if not r and agente:
        r = next((x for x in reversed(regs) if x.get("AGENTE_NEOJAUS") == agente and x.get("TELEFONO")), None) \
            or next((x for x in reversed(regs) if x.get("AGENTE_NEOJAUS") == agente), None)
    return r


def _originador_auto(clave):
    """{'inmobiliaria','asesor','asociacion','telefono','correo','fuente'} o {} si no se encontró."""
    clave = str(clave or "").upper().strip()
    if clave in _ORIG_AUTO_CACHE and time.time() - _ORIG_AUTO_CACHE[clave][0] < 6 * 3600:
        return _ORIG_AUTO_CACHE[clave][1]
    info = {}
    url, agente = _nj_mapa().get(clave, ("", ""))
    try:
        _a = _asesores_nj().get(agente) if agente else None
    except NameError:
        _a = None
    if _a and (_a.get("ASESOR") or _a.get("INMOBILIARIA")):
        info = {"inmobiliaria": _a.get("INMOBILIARIA", ""), "asesor": _a.get("ASESOR", ""), "asociacion": _a.get("ASOCIACION", ""),
                "telefono": _a.get("TELEFONO", ""), "correo": _a.get("CORREO", ""), "fuente": "pestaña Asesores NeoJaus"}
        _ORIG_AUTO_CACHE[clave] = (time.time(), info)
        return info
    r = _orig_registrado(clave, agente)
    if not r and clave.startswith("EB-"):
        try:
            cap = _captura_eb().get(clave)
        except NameError:
            cap = None
        if cap and (cap.get("INMOBILIARIA") or cap.get("ASESOR")):
            _tel = re.sub(r"\D", "", cap.get("TELEFONO", ""))[-10:]
            if not _tel:
                _tel = re.sub(r"\D", "", _contacto_directorio(cap.get("INMOBILIARIA", "")).get("telefono", ""))[-10:]
            r = {"CLAVE": clave, "INMOBILIARIA": cap.get("INMOBILIARIA", ""), "ASESOR": cap.get("ASESOR", ""), "TELEFONO": _tel}
    if r and r.get("CLAVE") == clave and (r.get("TELEFONO") or not clave.startswith("NJ-")):
        info = {"inmobiliaria": r.get("INMOBILIARIA", ""), "asesor": r.get("ASESOR", ""), "telefono": r.get("TELEFONO", ""),
                "asociacion": "", "correo": "", "fuente": "registrado"}
    elif url:
        try:
            h = requests.get(url, timeout=15, headers=_UA_NJ).text
            puid = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S).group(1))["props"]["pageProps"]["property"]["uid"]
            d = requests.get(f"https://neojaus.com/api/v2/properties/{puid}/agent-process", timeout=15, headers=_UA_NJ).json().get("data") or {}
            ag = (d.get("property") or {}).get("agent") or {}
            nombre = ag.get("nickname") or " ".join(x for x in (ag.get("first_name"), ag.get("last_name")) if x)
            info = {"inmobiliaria": (d.get("agency") or {}).get("name") or "", "asesor": nombre or "",
                    "asociacion": (d.get("association") or {}).get("name") or "", "telefono": "", "correo": "",
                    "fuente": "NeoJaus (automático)"}
        except Exception as e:
            print(f"[MAX-ORIG] No se pudo consultar NeoJaus para {clave}: {e}", flush=True)
        if r and not info:
            info = {"inmobiliaria": r.get("INMOBILIARIA", ""), "asesor": r.get("ASESOR", ""), "telefono": r.get("TELEFONO", ""),
                    "asociacion": "", "correo": "", "fuente": "mismo asesor en NeoJaus"}
        if info:
            if not info.get("telefono") and r and r.get("TELEFONO"):
                info["telefono"] = r.get("TELEFONO", "")
            if not info.get("telefono"):
                dct = _contacto_directorio(info.get("inmobiliaria"))
                info["telefono"] = re.sub(r"\D", "", dct.get("telefono", ""))[-10:]
                info["correo"] = dct.get("correo", "")
                if dct:
                    info["fuente"] += " · teléfono del directorio"
            if info.get("asesor") or info.get("inmobiliaria"):
                try:   # queda registrado para la próxima vez y para el portal
                    if not (r and r.get("CLAVE") == clave):
                        _orig_sheet().append_row([clave, agente, info.get("inmobiliaria", ""), info.get("asesor", ""),
                                                  info.get("telefono", ""), info.get("asociacion", ""), "MAX automático", hora_gdl()])
                except Exception:
                    pass
    if info:
        _ORIG_AUTO_CACHE[clave] = (time.time(), info)
        print(f"[MAX-ORIG] {clave}: {info.get('asesor')} · {info.get('inmobiliaria')} · tel {info.get('telefono') or '—'} ({info.get('fuente')})", flush=True)
    return info


def _msg_originador(asesor, coach, clave, titulo=""):
    """Mensaje que el coach le manda al originador (se arma en una liga wa.me)."""
    saludo = f"Hola {asesor.split()[0]}" if asesor and not any(w in asesor.lower() for w in ("inmobiliaria", "grupo", "real estate", "bienes")) else "Hola"
    return (f"{saludo}, soy {coach or 'asesor'} de Acierta Max (AMPI Guadalajara y NAR). Tengo un cliente interesado en tu propiedad "
            f"{clave}{(' – ' + titulo[:70]) if titulo else ''}. ¿Sigue disponible? ¿Compartes comisión y en qué porcentaje? "
            f"¿Qué días y horarios tienes para mostrarla esta semana? ¡Gracias!")


def _texto_originadores(codigos, coach="", titulos=None):
    """Bloque para el aviso al coach con el originador de cada clave y su mensaje listo para enviar."""
    from urllib.parse import quote as _q
    titulos = titulos or {}
    lineas = []
    for c in [x.strip().upper() for x in codigos if x and x.strip()][:6]:
        o = {}
        try:
            o = _originador_auto(c)
        except Exception as e:
            print(f"[MAX-ORIG] Error con {c}: {e}", flush=True)
        if o and (o.get("asesor") or o.get("inmobiliaria")):
            tel = re.sub(r"\D", "", o.get("telefono") or "")[-10:]
            msg_o = _msg_originador(o.get("asesor") or "", coach, c, titulos.get(c, ""))
            lineas.append(f"• {c}: {o.get('asesor') or 'asesor sin nombre'} · {o.get('inmobiliaria') or 's/inmobiliaria'}"
                          + (f" · {o['asociacion']}" if o.get("asociacion") else "")
                          + (f" · 📞 {tel}\n   👉 Toca y envía el mensaje ya escrito: https://wa.me/52{tel}?text={_q(msg_o)}" if len(tel) == 10
                             else (" · sin teléfono: usa el botón WhatsApp de la ficha en NeoJaus" if c.startswith("NJ-")
                                   else " · sin teléfono: en la Bolsa de EasyBroker usa \"Ver datos de contacto\"")))
        elif c.startswith("EB-"):
            lineas.append(f"• {c}: búscalo en la Bolsa de tu EasyBroker y regístralo en el portal (Originadores) para que quede guardado.")
        else:
            lineas.append(f"• {c}: no encontré al originador; revisa la ficha en NeoJaus.")
    return "\n".join(lineas)




# =====================================================================
# INVENTARIO CON ORIGINADOR (hoja "Directorio_inmobiliarias_EasyBroker")
# =====================================================================
# Las 11,000+ propiedades de NeoJaus pertenecen a ~500 asesores: se consulta
# cada asesor UNA vez (ficha pública + servicio agent-process, con pausa entre
# consultas) y se guarda en la pestaña "Asesores NeoJaus". Con eso se arma la
# pestaña "Inventario con originador" (todas las claves NJ y EB). Las EB solo
# llevan originador si está registrado en la hoja Originadores (la API MLS de
# EasyBroker no está habilitada para la llave de Acierta).
ASES_NJ_HOJA = "Asesores NeoJaus"
ASES_NJ_COLS = ["AGENTE_ID", "ASESOR", "INMOBILIARIA", "ASOCIACION", "TELEFONO", "CORREO", "FUENTE_TELEFONO", "PROPIEDADES", "ACTUALIZADO"]
INV_ORIG_HOJA = "Inventario con originador"
INV_ORIG_COLS = ["CLAVE", "FUENTE", "OPERACION", "TIPO", "TITULO", "MUNICIPIO", "COLONIA", "PRECIO", "ASESOR", "INMOBILIARIA",
                 "ASOCIACION", "TELEFONO", "LIGA_FICHA", "URL_ORIGEN"]
_ASES_NJ = {"t": 0, "m": {}}
CAPT_EB_HOJA = "Captura EasyBroker"
CAPT_EB_COLS = ["CLAVE", "INMOBILIARIA", "ASESOR", "TELEFONO", "CORREO", "FECHA"]
_CAPT_EB = {"t": 0, "m": {}}


def _captura_eb():
    """CLAVE EB -> originador capturado desde la Bolsa de EasyBroker (Claude en Chrome o a mano)."""
    if _CAPT_EB["m"] and time.time() - _CAPT_EB["t"] < 1800:
        return _CAPT_EB["m"]
    try:
        v = _hoja_en_directorio(CAPT_EB_HOJA, CAPT_EB_COLS).get_all_values()
        _CAPT_EB.update(t=time.time(), m={str(r[0]).strip().upper(): dict(zip(CAPT_EB_COLS, r + [""] * 6)) for r in v[1:] if r and r[0]})
    except Exception as e:
        print(f"[MAX-ORIG] Pestaña de captura EB no disponible: {e}", flush=True)
    return _CAPT_EB["m"]
_LOTE_ORIG = {"corriendo": False, "ultimo_dia": ""}


def _dir_libro():
    return _orig_libro().open_by_key(DIRECTORIO_ID)


def _hoja_en_directorio(titulo, cols, filas=3000):
    libro = _dir_libro()
    try:
        return libro.worksheet(titulo)
    except Exception:
        sh = libro.add_worksheet(title=titulo, rows=filas, cols=len(cols))
        sh.update("A1", [cols])
        return sh


def _asesores_nj(fresco=False):
    if not fresco and _ASES_NJ["m"] and time.time() - _ASES_NJ["t"] < 3600:
        return _ASES_NJ["m"]
    try:
        v = _hoja_en_directorio(ASES_NJ_HOJA, ASES_NJ_COLS).get_all_values()
        _ASES_NJ.update(t=time.time(), m={r[0]: dict(zip(ASES_NJ_COLS, r + [""] * (len(ASES_NJ_COLS) - len(r)))) for r in v[1:] if r and r[0]})
    except Exception as e:
        print(f"[MAX-ORIG] Pestaña de asesores no disponible: {e}", flush=True)
    return _ASES_NJ["m"]


def _consultar_asesor_nj(url):
    h = requests.get(url, timeout=15, headers=_UA_NJ).text
    puid = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S).group(1))["props"]["pageProps"]["property"]["uid"]
    d = requests.get(f"https://neojaus.com/api/v2/properties/{puid}/agent-process", timeout=15, headers=_UA_NJ).json().get("data") or {}
    ag = (d.get("property") or {}).get("agent") or {}
    return {"asesor": ag.get("nickname") or " ".join(x for x in (ag.get("first_name"), ag.get("last_name")) if x) or "",
            "inmobiliaria": (d.get("agency") or {}).get("name") or "", "asociacion": (d.get("association") or {}).get("name") or ""}


def _telefono_originador(agente, inmobiliaria, regs_orig):
    r = next((x for x in reversed(regs_orig) if agente and x.get("AGENTE_NEOJAUS") == agente and x.get("TELEFONO")), None)
    if r:
        return r.get("TELEFONO", ""), "", "hoja Originadores"
    dct = _contacto_directorio(inmobiliaria)
    tel = re.sub(r"\D", "", dct.get("telefono", ""))[-10:]
    return tel, dct.get("correo", ""), ("directorio (inmobiliaria)" if tel else "")


def _lote_originadores(forzar_asesores=False):
    """1) Completa la pestaña de asesores (solo los que faltan, o todos si se fuerza).
    2) Reconstruye la pestaña del inventario con originador."""
    if _LOTE_ORIG["corriendo"]:
        return
    _LOTE_ORIG["corriendo"] = True
    try:
        datos = requests.get(_URL_BOLSA + "data.json", timeout=90).json()
        por_agente = {}
        for x in datos:
            if x.get("agente") and x.get("url_fuente"):
                por_agente.setdefault(x["agente"], []).append(x)
        try:
            vo = _orig_sheet().get_all_values()
            regs_orig = [dict(zip(vo[0], r)) for r in vo[1:]] if vo else []
        except Exception:
            regs_orig = []
        sh_a = _hoja_en_directorio(ASES_NJ_HOJA, ASES_NJ_COLS)
        conocidos = {} if forzar_asesores else _asesores_nj(fresco=True)
        nuevos, fallas, pendientes_guardar = [], 0, []
        for agente, props in sorted(por_agente.items(), key=lambda kv: -len(kv[1])):
            if agente in conocidos and conocidos[agente].get("ASESOR"):
                continue
            info = None
            for p in props[:3]:            # si una ficha falla, se intenta con otra del mismo asesor
                try:
                    info = _consultar_asesor_nj(p["url_fuente"]); break
                except Exception:
                    time.sleep(1)
            if not info:
                fallas += 1
                continue
            tel, correo, fuente = _telefono_originador(agente, info["inmobiliaria"], regs_orig)
            fila = [agente, info["asesor"], info["inmobiliaria"], info["asociacion"], tel, correo, fuente, str(len(props)), hora_gdl()]
            nuevos.append(fila)
            pendientes_guardar.append(fila)
            conocidos[agente] = dict(zip(ASES_NJ_COLS, fila))
            if len(pendientes_guardar) >= 25 and not forzar_asesores:
                # se guarda por partes: si el servidor se reinicia, el lote continúa donde se quedó
                try:
                    sh_a.append_rows(pendientes_guardar); pendientes_guardar = []
                except Exception as e:
                    print(f"[MAX-ORIG] No se pudo guardar el avance: {e}", flush=True)
                print(f"[MAX-ORIG] Lote: {len(nuevos)} asesores consultados…", flush=True)
            time.sleep(1.2)
        if forzar_asesores:
            sh_a.clear(); sh_a.update("A1", [ASES_NJ_COLS] + nuevos)
        elif pendientes_guardar:
            sh_a.append_rows(pendientes_guardar)
        _ASES_NJ.update(t=time.time(), m=conocidos)
        print(f"[MAX-ORIG] Asesores NeoJaus: {len(conocidos)} en la pestaña ({len(nuevos)} nuevos, {fallas} sin respuesta)", flush=True)
        # 2) inventario completo con originador
        filas = []
        for x in datos:
            a = conocidos.get(x.get("agente"), {})
            filas.append([x.get("eb", ""), "NeoJaus", x.get("operacion", ""), x.get("tipo", ""), (x.get("titulo") or "")[:120],
                          x.get("municipio", ""), x.get("colonia", ""), x.get("precio", ""), a.get("ASESOR", ""), a.get("INMOBILIARIA", ""),
                          a.get("ASOCIACION", ""), a.get("TELEFONO", ""), x.get("liga", ""), x.get("url_fuente", "")])
        try:
            eb_items = requests.get(_URL_INV_SITIO + "data.json", timeout=90).json()
        except Exception:
            eb_items = []
        orig_eb = {}
        _tel_inmob = {}
        for c_, r_ in _captura_eb().items():
            tel_ = re.sub(r"\D", "", r_.get("TELEFONO", ""))[-10:]
            inm_ = r_.get("INMOBILIARIA", "")
            if not tel_ and inm_:
                if inm_ not in _tel_inmob:
                    _tel_inmob[inm_] = re.sub(r"\D", "", _contacto_directorio(inm_).get("telefono", ""))[-10:]
                tel_ = _tel_inmob[inm_]
            orig_eb[c_] = {"ASESOR": r_.get("ASESOR", ""), "INMOBILIARIA": inm_, "TELEFONO": tel_}
        for r in regs_orig:
            if str(r.get("CLAVE", "")).startswith("EB-"):
                orig_eb[r["CLAVE"]] = r
        gemela = {}
        for x in datos:
            for g in x.get("tambien_en") or []:
                cg = str((g or {}).get("clave", "") if isinstance(g, dict) else g).upper()
                if cg.startswith("EB-"):
                    gemela.setdefault(cg, x)
        for x in eb_items:
            c = str(x.get("eb", ""))
            if not c.startswith("EB-"):
                continue
            r = orig_eb.get(c, {})
            gx = gemela.get(c.upper())
            a = conocidos.get(gx.get("agente"), {}) if gx else {}
            asesor = r.get("ASESOR") or a.get("ASESOR", "")
            inmob = r.get("INMOBILIARIA") or a.get("INMOBILIARIA", "")
            tel = r.get("TELEFONO") or a.get("TELEFONO", "")
            filas.append([c, "EasyBroker" + (f" (gemela {gx.get('eb')})" if gx and not r else ""), x.get("operacion", ""), x.get("tipo", ""),
                          (x.get("titulo") or "")[:120], x.get("municipio", ""), x.get("colonia", ""), x.get("precio", ""), asesor, inmob,
                          a.get("ASOCIACION", "") if not r else "", tel, x.get("liga", ""), (gx or {}).get("url_fuente", "")])
        sh_i = _hoja_en_directorio(INV_ORIG_HOJA, INV_ORIG_COLS, filas=len(filas) + 10)
        sh_i.clear()
        if sh_i.row_count < len(filas) + 1:
            sh_i.add_rows(len(filas) + 1 - sh_i.row_count)
        todo = [INV_ORIG_COLS] + filas
        for k in range(0, len(todo), 4000):
            sh_i.update(f"A{k + 1}", todo[k:k + 4000], value_input_option="RAW")
            time.sleep(2)
        con = sum(1 for f in filas if f[8] or f[9])
        print(f"[MAX-ORIG] Inventario con originador: {len(filas)} propiedades, {con} con originador "
              f"({sum(1 for f in filas if f[1] == 'NeoJaus')} NeoJaus, {sum(1 for f in filas if f[1].startswith('EasyBroker'))} EasyBroker, {sum(1 for f in filas if f[1].startswith('EasyBroker') and (f[8] or f[9]))} EB con originador)", flush=True)
    except Exception:
        import traceback
        print(f"[MAX-ORIG] Error en el lote de originadores:\n{traceback.format_exc()}", flush=True)
    finally:
        _LOTE_ORIG["corriendo"] = False


def _loop_lote_originadores():
    time.sleep(120)
    try:
        _hay = _asesores_nj(fresco=True)
        _inv = _hoja_en_directorio(INV_ORIG_HOJA, INV_ORIG_COLS).row_count
    except Exception:
        _hay, _inv = {}, 0
    _lote_originadores()                  # al arrancar: solo consulta asesores nuevos y rearma el inventario
    while True:
        try:
            ahora = hora_gdl()
            if ahora[11:13] == "04" and _LOTE_ORIG["ultimo_dia"] != ahora[:10]:
                _LOTE_ORIG["ultimo_dia"] = ahora[:10]
                _lote_originadores()      # cada madrugada: asesores nuevos + inventario al día
        except Exception as e:
            print(f"[MAX-ORIG] Error en el programador del lote: {e}", flush=True)
        time.sleep(900)


threading.Thread(target=_loop_lote_originadores, daemon=True).start()




# =====================================================================
# VIGILANCIA DE LOS SITIOS (cada 6 horas; aviso por correo si alguno falla)
# =====================================================================
SITIOS_VIGILAR = ["acierta.pro", "inmobiliaria.pro", "losprofesionalesinmobiliarios.com", "inmobiliariogig.com",
                  "gruposancarlos.pro", "bellavittoria.vip", "villadhara.com.mx", "torreeleve.com", "blockiteso.com",
                  "ikono-altadireccion.com", "verifica.casa", "aciertamax.com"]
_SITIOS_FALLA = {}
_SITIOS_CAIDOS = set()


def _revisar_sitios():
    resultados, fallas = [], []
    for dom in SITIOS_VIGILAR:
        for url in (f"https://{dom}/", f"https://www.{dom}/"):
            try:
                r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (vigilancia Acierta Max)"}, allow_redirects=True)
                tit = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
                tit = re.sub(r"\s+", " ", tit.group(1)).strip()[:70] if tit else ""
                ok = r.status_code == 200 and len(r.text) > 500
                resultados.append(f"{url} → {r.status_code} · {r.url} · «{tit}»")
                if not ok:
                    fallas.append(f"{url}: código {r.status_code}")
            except Exception as e:
                resultados.append(f"{url} → ERROR {type(e).__name__}: {str(e)[:90]}")
                fallas.append(f"{url}: {type(e).__name__}")
    for x in resultados:
        print(f"[MAX-SITIOS] {x}", flush=True)
    # Sitios que fallaban y ya abren: se avisa la buena noticia (una vez).
    caidos_ahora = {f_.split(": ")[0] for f_ in fallas if "://www." not in f_}
    recuperados = sorted(u for u in _SITIOS_CAIDOS if u not in caidos_ahora)
    _SITIOS_CAIDOS.clear(); _SITIOS_CAIDOS.update(caidos_ahora)
    if recuperados:
        try:
            _coach_correo([GMAIL_USER, "javiermendosalinas@gmail.com"], "✅ Ya abre: " + ", ".join(u.split("//")[1].strip("/") for u in recuperados),
                          "<p>Estos sitios ya funcionan con su certificado de seguridad:</p><ul>" + "".join(f"<li>{u}</li>" for u in recuperados) + "</ul>")
        except Exception:
            pass
    # solo se avisa de las fallas del dominio principal (sin www), y una vez al día por sitio
    hoy = hora_gdl()[:10]
    nuevas = [f_ for f_ in fallas if "://www." not in f_ and _SITIOS_FALLA.get(f_.split(":")[0] + f_.split(":")[1]) != hoy]
    if nuevas:
        for f_ in nuevas:
            _SITIOS_FALLA[f_.split(":")[0] + f_.split(":")[1]] = hoy
        try:
            _coach_correo([GMAIL_USER, "javiermendosalinas@gmail.com"], "⚠️ Un sitio de Acierta Max no abre",
                          "<p>La vigilancia automática detectó problemas:</p><ul>" + "".join(f"<li>{x}</li>" for x in nuevas) + "</ul>")
        except Exception:
            pass
    return resultados


def _loop_sitios():
    time.sleep(45)
    while True:
        try:
            _revisar_sitios()
        except Exception as e:
            print(f"[MAX-SITIOS] Error: {e}", flush=True)
        # cada hora mientras haya algún sitio caído; si todo está bien, cada 6 horas
        time.sleep(3600 if _SITIOS_CAIDOS else 6 * 3600)


threading.Thread(target=_loop_sitios, daemon=True).start()




# =====================================================================
# MAX, COACH DEL COACH
# =====================================================================
# 1) Entiende las respuestas de los coaches con sus propias palabras (IA) y
#    actualiza el expediente; 2) responde sus preguntas de trabajo con los
#    procesos de Acierta Max. Nunca contesta "no entendí": si duda, pregunta
#    con opciones.
COACH_CONOCIMIENTO = """
ACIERTA MAX · PROCESOS PARA EL COACH (coach = asesor inmobiliario independiente de la red)
- Proceso comercial: 1) llega el cliente (MAX lo atiende 24/7 y lo asigna con folio CRM); 2) contacto humano en la PRIMERA HORA;
  3) precalificación de crédito con Betty; 4) propuesta con IA en el portal acierta.pro/asesor.html; 5) envío y registro;
  6) contactar al ORIGINADOR (asesor que publicó la propiedad) y agendar cita; 7) visita segura (compartir ubicación con MAX);
  8) Acierta Verifica; 9) apartado; 10) cierre con Javier.
- Contactar al cliente (multicanal): llamar primero; si no contesta, mensaje de texto (SMS) + nota de voz por WhatsApp;
  segundo intento por la tarde (17:00–20:00) y tercero al día siguiente a media mañana. Presentarse con nombre, Acierta Max
  y la propiedad que pidió; preguntar para qué la busca (vivir o invertir), presupuesto, forma de pago (contado, Infonavit,
  bancario) y cuándo puede visitar. Nunca presionar; dar información veraz.
- Originador: MAX manda sus datos en el aviso cuando los tiene. Confirmar con él: que sigue disponible, precio vigente,
  comisión compartida (porcentaje y forma de pago), llaves/horarios de visita, documentos al corriente y si hay ofertas.
  Si no hay teléfono: botón WhatsApp de la ficha en NeoJaus, o "Ver datos de contacto" en la Bolsa de EasyBroker. Registrar
  al originador en el portal (Originadores) para que quede guardado.
- Si el originador no responde: a las 2 horas, llamarle; si no contesta, mensaje de texto; al día siguiente, contactar a la
  inmobiliaria (teléfono de oficina) o a otro asesor de la misma inmobiliaria. Mientras tanto, ofrecer al cliente 2 o 3 opciones
  parecidas del inventario para no perderlo. Nunca dar la dirección exacta al cliente antes de confirmar con el originador.
- Oferta / carta oferta: precio ofrecido, forma de pago (contado o crédito y tipo), monto de apartado, plazos (firma de promesa
  y escrituración), condiciones (avalúo, crédito aprobado, entrega), vigencia de la oferta (48–72 h) y datos del comprador.
  Se presenta por escrito al originador/propietario; el apartado se deposita SOLO a cuentas de Acierta Max o de la notaría,
  nunca en efectivo ni a cuentas personales.
- Apartado y promesa: identificación del cliente; contrato de promesa de compraventa registrado ante PROFECO núm. 5294-2022.
- Exclusivas (captación con propietarios): contrato de intermediación registrado ante PROFECO (6466-2022); comisión típica 5%;
  pedir al propietario escritura, predial al corriente, recibos de agua y luz, identificación, acta de matrimonio si aplica,
  constancia de no adeudo de mantenimiento si es condominio. Ofrecer Acierta Verifica y opinión de valor.
- Opinión de valor: comparar con propiedades similares (misma zona, tipo, m² y antigüedad) en el inventario de acierta.pro;
  usar precio por m² de las comparables y ajustar por estado, amenidades y ubicación. MAX puede generarla si se le dan colonia,
  m² de terreno y construcción, recámaras, baños, antigüedad y estado.
- Crédito: todo lo de crédito va con Betty (precalificación, autorización de Buró firmada, documentos). Escriturar con crédito
  ~6 semanas; de contado ~15 días.
- Documentos del comprador: identificación, CURP, constancia fiscal, comprobante de domicilio, acta de nacimiento, acta de
  matrimonio si aplica; si es crédito, los que pida la institución. Renta: identificación, comprobantes de ingresos (3 veces la
  renta), aval o póliza jurídica, referencias.
- Acierta Verifica: revisión física y documental, $45 por m², mínimo $3,500.
- Comisiones: exclusiva Acierta 5% (vendedor 30%, originador 30%, Acierta 30%, IA 10%); compartida 2–2.5% (vendedor 30%,
  Acierta 50%, IA 20%). Bella Vittoria: promoción navideña, calentador solar gratis al apartar antes del 31 de diciembre de 2026.
- Propiedad que ya no está disponible: el coach escribe a MAX «EB-XXXX ya no está disponible» y MAX la quita del inventario
  para todos. Siempre confirmar disponibilidad con el originador antes de agendar la visita.
- Regla de las 20 horas: el coach debe contestarle a MAX en menos de 20 horas. WhatsApp solo permite que MAX le escriba
  con todo el detalle si el coach le escribió en las últimas 24 horas; si no, solo llega un aviso corto (plantilla).
- Confianza con el cliente: comparte el código de ética de Acierta Max (acierta.pro/codigo-etica.html): su información es confidencial,
  solo para atenderlo; nunca se paga en efectivo ni a cuentas personales; contratos registrados ante PROFECO. Es una gran herramienta de cierre.
- Comandos útiles con MAX: "cliente sí/no", "originador sí/no", fecha de la cita, compartir ubicación en la visita,
  "terminé la visita", "concluir" (cerrar el caso). Con varios clientes, se elige con el número de la lista.
"""


_PRACTICA = {}            # tel10 -> último mensaje en modo práctica (se cierra con «fin» o tras 45 min)
_COACH_MEMO = {}          # tel10 -> [(timestamp, "coach"|"max", texto)]
COACH_MEMO_HORAS = 20
COACH_MEMO_MAX = 8        # últimos 8 mensajes (unos 4 intercambios)


def _coach_memo_agregar(phone, quien, texto):
    k = _ultimos10(phone)
    ahora = time.time()
    lst = [x for x in _COACH_MEMO.get(k, []) if ahora - x[0] < COACH_MEMO_HORAS * 3600]
    lst.append((ahora, quien, str(texto or "")[:700]))
    _COACH_MEMO[k] = lst[-COACH_MEMO_MAX:]


def _coach_memo_texto(phone):
    k = _ultimos10(phone)
    ahora = time.time()
    lst = [x for x in _COACH_MEMO.get(k, []) if ahora - x[0] < COACH_MEMO_HORAS * 3600]
    if not lst:
        return ""
    return "Conversación reciente con este coach (de la más antigua a la más nueva):\n" + "\n".join(
        f"- {'Coach' if q == 'coach' else 'MAX'}: {txt}" for _, q, txt in lst) + "\n\n"


def _claude_json(sistema, usuario, max_tokens=500):
    try:
        r = requests.post(ANTHROPIC_API, timeout=40, headers={
            "x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": CLAUDE_MODEL, "max_tokens": max_tokens, "system": sistema,
                  "messages": [{"role": "user", "content": usuario}]})
        if r.status_code != 200:
            print(f"[MAX-COACHIA] Error del modelo: {r.status_code} {r.text[:200]}", flush=True)
            return None
        txt = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()
        txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
        return json.loads(txt)
    except Exception as e:
        print(f"[MAX-COACHIA] Error interpretando: {e}", flush=True)
        return None


def _coach_interpretar(texto, registro):
    """Respuesta libre del coach sobre un expediente -> qué pasó y un consejo breve."""
    sistema = ("Eres MAX, el coach del coach de Acierta Max. Interpretas lo que un asesor inmobiliario (coach) responde sobre "
               "su cliente y le das un consejo práctico y breve. Responde SOLO con un JSON válido, sin texto adicional:\n"
               '{"cliente": "si"|"no"|null, "originador": "si"|"no"|null, "cita": "fecha y hora tal como la dijo"|null, '
               '"no_interesa": true|false, "es_pregunta": true|false, "respuesta": "mensaje para el coach"}\n'
               '"cliente"="si" solo si ya habló o se comunicó con el cliente; "no" si lo intentó y no contestó. Igual para '
               '"originador". "respuesta": máximo 3 líneas, tono cálido y directo, en español de México, con el siguiente paso '
               "concreto (si no contestó: llamar en la tarde, mandar SMS y nota de voz; si falta el originador: contactarlo y qué "
               "confirmar). Si es una pregunta de trabajo, contéstala con estos procesos:\n" + COACH_CONOCIMIENTO)
    usuario = (f"Expediente {registro.get('FOLIO')} · cliente {registro.get('NOMBRE_CLIENTE')} · fase {registro.get('FASE')} · "
               f"propiedades {registro.get('PROPIEDADES', '')[:200]} · ¿cliente contactado? {registro.get('CONTACTO_CLIENTE') or 'pendiente'} · "
               f"¿originador contactado? {registro.get('CONTACTO_ORIGINADOR') or 'pendiente'}.\n\nEl coach escribió: «{texto.strip()[:600]}»")
    return _claude_json(sistema, usuario)


def _coach_asistente(vendedor_phone, texto):
    """Pregunta libre de un coach (sin expediente pendiente): MAX responde como su coach."""
    try:
        clientes = _clientes_abiertos_de(vendedor_phone)
    except Exception:
        clientes = []
    lista = "; ".join(f"{c['folio']} {c['nombre']} ({c['fase']})" for c in clientes[:8]) or "sin clientes abiertos"
    sistema = ("Eres MAX, el coach del coach de Acierta Max: acompañas a asesores inmobiliarios independientes en todo su trabajo "
               "(contactar clientes, originadores, citas, visitas, ofertas, exclusivas, contratos, documentos, crédito, opiniones "
               "de valor). Responde en español de México, cálido y práctico, máximo 8 líneas, con pasos concretos y numerados "
               "cuando ayude. No inventes datos de propiedades ni cifras que no estén aquí; si falta un dato, pídelo. Si piden "
               "una opinión de valor, pide colonia, m² de terreno y construcción, recámaras, baños, antigüedad y estado. Si piden "
               "un contrato, explica cuál aplica y qué documentos reunir, y que Javier lo revisa antes de firmar.\n"
               "MODO PRÁCTICA: si el coach escribe «práctica» o pide practicar, ofrécele escenarios (1. primera llamada con un cliente, "
               "2. cliente con objeción de precio, 3. contactar a un originador, 4. cierre y apartado, 5. captar una exclusiva). Luego "
               "juega el papel del cliente u originador de forma realista, UNA réplica a la vez, esperando su respuesta. Cuando el coach "
               "escriba «fin» o tras 5 o 6 intercambios, da retroalimentación: qué hizo bien, qué mejorar y una frase modelo. "
               "Usa la conversación reciente para seguir el ejercicio.\n"
               "Si el coach pide propiedades o fichas (por operación, tipo, precio, recámaras, colonia o distancia), llena "
               "\"busqueda\" y deja \"respuesta\" vacía; si no, \"busqueda\" es null.\n"
               "Responde SOLO con un JSON válido: {\"respuesta\": \"...\", \"busqueda\": null | {\"operacion\": \"VENTA\"|\"RENTA\"|null, "
               "\"tipo\": \"departamento\"|\"casa\"|\"terreno\"|\"local\"|\"oficina\"|\"bodega\"|null, \"precio_min\": número en pesos|null, "
               "\"precio_max\": número en pesos|null, \"recamaras_min\": número|null, \"colonia\": \"texto\"|null, \"radio_km\": número|null, "
               "\"limite\": número|null}}. Ejemplo: «deptos en venta de 2 a 4 millones, 3 recámaras, 2 km de Providencia» → "
               "operacion VENTA, tipo departamento, precio_min 2000000, precio_max 4000000, recamaras_min 3, colonia Providencia, radio_km 2.\n"
               + COACH_CONOCIMIENTO)
    usuario = (_coach_memo_texto(vendedor_phone) + f"Clientes abiertos del coach: {lista}.\n\nEl coach escribió ahora: «{texto.strip()[:1200]}»\n"
               "Usa la conversación reciente para entender a qué se refiere (por ejemplo, «¿y si es con Infonavit?» continúa el tema anterior).")
    _coach_memo_agregar(vendedor_phone, "coach", texto)
    j = _claude_json(sistema, usuario, max_tokens=700)
    if isinstance(j, dict) and isinstance(j.get("busqueda"), dict):
        try:
            return _coach_enviar_busqueda(vendedor_phone, j["busqueda"])
        except Exception as e:
            print(f"[MAX-COACHIA] Error en búsqueda: {e}", flush=True)
    resp = (j or {}).get("respuesta") if isinstance(j, dict) else None
    if not resp:
        if j is None:   # el modelo no respondió (crédito o falla temporal): decirlo con honestidad
            resp = ("⚠️ Tengo una falla técnica temporal y no puedo pensar bien mi respuesta en este momento. "
                    "Ya avisé a Javier. Intenta de nuevo en unos minutos, por favor 🙏")
            threading.Thread(target=_revisar_api_anthropic, daemon=True).start()
        else:
            resp = ("Aquí estoy para ayudarte 🙌 Dime qué necesitas: contactar a un cliente, hablar con el originador, armar una "
                    "oferta, captar una exclusiva, reunir documentos o una opinión de valor.")
    wati_send_text(vendedor_phone, resp, copiar=False)
    _coach_memo_agregar(vendedor_phone, "max", resp)
    print(f"[MAX-COACHIA] Asistente para {vendedor_phone}: «{texto[:80]}»", flush=True)
    return True




# =====================================================================
# BÚSQUEDA DE FICHAS PARA COACHES ("mándame deptos en venta de 2 a 4 M,
# 3 recámaras, a 2 km de Providencia")
# =====================================================================
def _norm_txt(s):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()).strip()


def _orig_rapido(clave):
    """Originador solo de lo que ya está en memoria (sin consultas lentas)."""
    try:
        clave = clave.upper()
        if clave.startswith("EB-"):
            c = _captura_eb().get(clave)
            if c and c.get("INMOBILIARIA"):
                return f"{c.get('ASESOR') or ''} {c.get('INMOBILIARIA')}".strip()
        url, agente = _nj_mapa().get(clave, ("", ""))
        a = _asesores_nj().get(agente) if agente else None
        if a and (a.get("ASESOR") or a.get("INMOBILIARIA")):
            tel = a.get("TELEFONO") or ""
            return f"{a.get('ASESOR', '')} · {a.get('INMOBILIARIA', '')}" + (f" · {tel}" if tel else "")
    except Exception:
        pass
    return ""


def _coach_buscar(fl):
    """fl: operacion, tipo, precio_min, precio_max, recamaras_min, colonia, radio_km, limite."""
    import math, statistics
    op = _norm_txt(fl.get("operacion"))
    tipo = _norm_txt(fl.get("tipo"))
    pmin = float(fl.get("precio_min") or 0)
    pmax = float(fl.get("precio_max") or 0)
    rmin = int(fl.get("recamaras_min") or 0)
    col = _norm_txt(fl.get("colonia"))
    radio = float(fl.get("radio_km") or (2 if col else 0))
    lim = max(1, min(int(fl.get("limite") or 8), 12))
    centro, nota = None, ""
    if col:
        pts = [(float(p["lat"]), float(p["lon"])) for p in INVENTARIO_ZMG
               if p.get("lat") and p.get("lon") and (col in _norm_txt(p.get("Colonia")) or col in _norm_txt(p.get("Título/Colonia")))]
        if pts:
            centro = (statistics.median(x for x, _ in pts), statistics.median(y for _, y in pts))
        else:
            nota = f"No ubiqué la colonia «{fl.get('colonia')}» en el inventario; busqué por nombre en los anuncios."

    def dist(p):
        la1, lo1 = map(math.radians, centro); la2, lo2 = math.radians(float(p["lat"])), math.radians(float(p["lon"]))
        a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
        return 6371 * 2 * math.asin(math.sqrt(a))

    res = []
    for p in INVENTARIO_ZMG:
        if op and not _norm_txt(p.get("Operación")).startswith(op[:4]):
            continue
        tp = _norm_txt(p.get("Tipo"))
        if tipo and not (tipo[:4] in tp or (tipo.startswith("depa") and "depart" in tp)):
            continue
        pr = p.get("Precio") or 0
        if (pmin and pr < pmin) or (pmax and pr > pmax) or not pr:
            continue
        if rmin and (p.get("Recámaras") or 0) < rmin:
            continue
        d = None
        if centro:
            if not (p.get("lat") and p.get("lon")):
                continue
            d = dist(p)
            if d > radio:
                continue
        elif col and not (col in _norm_txt(p.get("Colonia")) or col in _norm_txt(p.get("Título/Colonia"))):
            continue
        res.append((p, d))
    res.sort(key=lambda x: (-(x[0].get("Score_Comercial") or 0), x[1] if x[1] is not None else 0))
    return res, lim, nota


def _coach_enviar_busqueda(vendedor_phone, fl):
    res, lim, nota = _coach_buscar(fl)
    partes = []
    if fl.get("operacion"): partes.append(str(fl["operacion"]).lower())
    if fl.get("tipo"): partes.append(str(fl["tipo"]).lower())
    if fl.get("precio_min") or fl.get("precio_max"):
        partes.append(f"${int(float(fl.get('precio_min') or 0)):,} a " + (f"${int(float(fl['precio_max'])):,}" if fl.get("precio_max") else "más"))
    if fl.get("recamaras_min"): partes.append(f"{fl['recamaras_min']}+ rec.")
    if fl.get("colonia"): partes.append(f"a {fl.get('radio_km') or 2} km de {fl['colonia']}")
    filtro = " · ".join(partes)
    if not res:
        wati_send_text(vendedor_phone, f"No encontré propiedades con: {filtro}. {nota}\nPrueba ampliando el rango de precio o los kilómetros.", copiar=False)
        return True
    lineas = [f"🔎 Encontré {len(res)} propiedades ({filtro}). Te mando las {min(lim, len(res))} mejores:" + (f"\n_{nota}_" if nota else "")]
    for k, (p, d) in enumerate(res[:lim], start=1):
        clave = p.get("codigo_eb") or ""
        datos = [f"${int(p['Precio']):,}"]
        if p.get("Recámaras"): datos.append(f"{p['Recámaras']} rec.")
        if p.get("m²"):
            try: datos.append(f"{int(float(p['m²']))} m²")
            except Exception: pass
        if d is not None: datos.append(f"{d:.1f} km")
        o = _orig_rapido(clave) if clave else ""
        lineas.append(f"{k}. {(p.get('Título/Colonia') or p.get('Tipo') or '')[:70]}\n   {' · '.join(datos)} · {clave}"
                      + (f"\n   👤 {o}" if o else "") + f"\n   {p.get('Liga') or ''}")
    lineas.append("Si quieres la propuesta en PDF para tu cliente, ármala en acierta.pro/asesor.html con estas claves.")
    wati_send_text(vendedor_phone, "\n".join(lineas)[:4000], copiar=False)
    _coach_memo_agregar(vendedor_phone, "max", f"Le mandé {min(lim, len(res))} fichas ({filtro}): " + ", ".join((p.get("codigo_eb") or "") for p, _ in res[:lim]))
    print(f"[MAX-COACHIA] Búsqueda para {vendedor_phone}: {fl} → {len(res)} resultados", flush=True)
    return True




# =====================================================================
# CURSO COACH ACIERTA (10 lecciones tipo storyboard, una a la vez)
# =====================================================================
# El coach escribe "CURSO" y MAX le manda la Lección 1; con "OK" recibe la
# siguiente. "LECCIÓN 6" va directo a una; "REPETIR" la vuelve a mandar.
# El avance queda en la hoja "Curso Coaches" (sobrevive a reinicios).
CURSO_HOJA = "Curso Coaches"
CURSO_COLS = ["WHATSAPP", "NOMBRE", "LECCION", "FECHA_INICIO", "ULTIMA_LECCION_FECHA"]
_CURSO_CACHE = {}


def _curso_lecciones():
    if "lec" not in _CURSO_CACHE:
        _CURSO_CACHE["lec"] = json.load(open(os.path.join(os.path.dirname(__file__), "recursos", "curso_coach.json"), encoding="utf-8"))
    return _CURSO_CACHE["lec"]


def _curso_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, CURSO_HOJA, CURSO_COLS) if libro else None


def _curso_estado(tel10):
    if tel10 in _CURSO_CACHE:
        return _CURSO_CACHE[tel10]
    try:
        for i, r in enumerate(_curso_hoja().get_all_values()[1:], start=2):
            if r and r[0] == tel10:
                _CURSO_CACHE[tel10] = (int(r[2] or 0), i)
                return _CURSO_CACHE[tel10]
    except Exception as e:
        print(f"[MAX-CURSO] No se pudo leer el avance: {e}", flush=True)
    return (0, None)


def _curso_guardar(tel10, nombre, n):
    leccion, fila = _curso_estado(tel10)
    try:
        sh = _curso_hoja()
        if fila:
            sh.update_cell(fila, 3, n); sh.update_cell(fila, 5, hora_gdl())
        else:
            sh.append_row([tel10, nombre, n, hora_gdl(), hora_gdl()])
            fila = len(sh.get_all_values())
    except Exception as e:
        print(f"[MAX-CURSO] No se pudo guardar el avance: {e}", flush=True)
    _CURSO_CACHE[tel10] = (n, fila)


def _curso_manejar(phone, text, nombre=""):
    """True si el mensaje era del curso y ya se respondió."""
    t = _norm_txt(text).strip(" .!¡¿?👍")
    tel10 = _ultimos10(phone)
    lec = _curso_lecciones()
    total = len(lec)
    destino = None
    if t in ("curso", "empezar curso", "iniciar curso", "curso max", "curso coach", "empezar el curso"):
        destino = 1
    else:
        m = re.match(r"^leccion\s*(\d{1,2})$", t)
        if m and 1 <= int(m.group(1)) <= total:
            destino = int(m.group(1))
        else:
            actual, _ = _curso_estado(tel10)
            if actual and t in ("repetir", "repite", "otra vez"):
                destino = actual
            elif actual and actual < total and t in ("ok", "okay", "oki", "okey", "listo", "lista", "continuar", "continua",
                                                    "siguiente", "sigue", "dale", "ok gracias", "ok listo", "ok siguiente"):
                destino = actual + 1
    if not destino:
        return False
    wati_send_text(phone, lec[destino - 1]["texto"], copiar=False)
    _curso_guardar(tel10, nombre, destino)
    print(f"[MAX-CURSO] {nombre or tel10}: lección {destino} de {total}", flush=True)
    return True




# =====================================================================
# PROPIEDADES NO DISPONIBLES (reportadas por los coaches)
# =====================================================================
# Muchas propiedades se venden o rentan y el originador nunca da de baja su
# anuncio en EasyBroker o NeoJaus. Cuando un coach le dice a MAX "EB-XXXX ya no
# está disponible", la clave se registra en la hoja "No disponibles" y sale de
# inmediato del inventario que MAX ofrece (y de las siguientes cargas).
ND_HOJA = "No disponibles"
ND_COLS = ["CLAVE", "FECHA", "REPORTO", "NOTA"]
_ND = {"t": 0, "s": set()}
_RE_ND = re.compile(r"(?:ya\s+)?no\s+(?:est[aá]\s+|esta\s+)?disponible|ya\s+(?:se\s+)?(?:vendi[oó]|rent[oó])|vendida|rentada|ya\s+no\s+existe|fuera\s+de\s+mercado", re.I)


def _nd_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, ND_HOJA, ND_COLS) if libro else None


def _no_disponibles(fresco=False):
    if not fresco and _ND["s"] and time.time() - _ND["t"] < 900:
        return _ND["s"]
    try:
        sh = _nd_hoja()
        _ND.update(t=time.time(), s={str(r[0]).strip().upper() for r in sh.get_all_values()[1:] if r and r[0]})
    except Exception as e:
        print(f"[MAX-INV] Hoja de no disponibles no accesible: {e}", flush=True)
    return _ND["s"]


def _marcar_no_disponible(claves, quien, nota=""):
    nuevas = [c.upper() for c in claves if c and c.upper() not in _no_disponibles()]
    if not nuevas:
        return []
    try:
        _nd_hoja().append_rows([[c, hora_gdl(), quien, nota[:200]] for c in nuevas])
    except Exception as e:
        print(f"[MAX-INV] No se pudo registrar no disponible: {e}", flush=True)
    _ND["s"].update(nuevas)
    antes = len(INVENTARIO_ZMG)
    INVENTARIO_ZMG[:] = [p for p in INVENTARIO_ZMG if (p.get("codigo_eb") or "").upper() not in _ND["s"]]
    print(f"[MAX-INV] No disponibles: {nuevas} (reportó {quien}); salen {antes - len(INVENTARIO_ZMG)} del inventario", flush=True)
    return nuevas


def _coach_reporta_no_disponible(phone, texto):
    """Si el coach reporta una clave como no disponible, se registra y se le confirma. True si lo atendió."""
    claves = list(dict.fromkeys(re.findall(r"\b(?:EB|NJ)-[A-Z0-9]{3,8}\b", texto.upper())))
    if not claves or not _RE_ND.search(texto):
        return False
    nombre = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == _ultimos10(phone)), _ultimos10(phone))
    nuevas = _marcar_no_disponible(claves, nombre, texto)
    ya = [c for c in claves if c not in nuevas]
    wati_send_text(phone, "✅ Gracias. " + (f"Saqué {', '.join(nuevas)} del inventario: MAX ya no la ofrecerá a ningún cliente." if nuevas else "")
                   + (f" {', '.join(ya)} ya estaba registrada como no disponible." if ya else "")
                   + "\n💡 Si tu cliente buscaba algo así, pídeme opciones parecidas (por ejemplo: «mándame deptos en venta de 3 a 4 millones a 2 km de la misma colonia»).", copiar=False)
    return True




# =====================================================================
# CHECK-IN DE MAX CON LOS COACHES + RETROALIMENTACIÓN PARA JAVIER
# =====================================================================
# Con la variable COACH_CHECKIN=<id> (por ejemplo 2026-10-26), MAX le escribe
# UNA vez a cada coach (no a Javier) para preguntarle cómo va. Durante las
# 72 horas siguientes, todo lo que los coaches le escriban a MAX se guarda en
# la hoja "Retro coaches" y se le reenvía a Javier.
RETRO_HOJA = "Retro coaches"
RETRO_COLS = ["FECHA", "COACH", "WHATSAPP", "MENSAJE"]
_RETRO = {"desde": 0}
_CHECKIN_COMPLETO = set()   # coaches que ya recibieron las preguntas completas del check-in

COACH_CHECKIN_TEXTO = (
    "Hola, {nombre} 👋 Soy MAX, tu coach. Quiero saber cómo vas y escucharte:\n\n"
    "1️⃣ ¿Cómo te ha ido con tus clientes estas semanas? ¿Qué te ha funcionado y qué has aprendido?\n"
    "2️⃣ Sé que a veces cuesta encontrar al *originador* en NeoJaus o EasyBroker. ¿Cómo te ha ido con eso? "
    "Ahora te mando sus datos y un mensaje listo para enviarle; cuéntame si te ha servido.\n"
    "3️⃣ ¿Ya pudiste entrar a acierta.pro (tu portal), inmobiliaria.pro y losprofesionalesinmobiliarios.com? ¿Algo se te complica?\n"
    "4️⃣ Si una propiedad ya no está disponible, escríbeme «EB-XXXX ya no está disponible» y la saco del inventario para todos.\n\n"
    "🎯 *¿Practicamos?* Escribe *PRÁCTICA* y yo hago de cliente o de originador para que ensayes una llamada, una objeción o un cierre, "
    "las veces que quieras, hasta que te sientas con total seguridad.\n\n"
    "Contéstame aquí mismo, con tus palabras (o dictando con el micrófono del teclado). Lo que me cuentes nos ayuda a mejorar a todos. 🙌"
)


def _retro_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, RETRO_HOJA, RETRO_COLS) if libro else None


def _retro_registrar(phone, texto):
    """Durante la ventana del check-in: guarda el mensaje del coach y se lo reenvía a Javier."""
    if not _RETRO["desde"] or time.time() - _RETRO["desde"] > 72 * 3600:
        return
    tel10 = _ultimos10(phone)
    if tel10 == _ultimos10(JAVIER_PHONE):
        return
    nombre = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == tel10), tel10)
    try:
        _retro_hoja().append_row([hora_gdl(), nombre, tel10, texto[:1500]])
    except Exception as e:
        print(f"[MAX-RETRO] No se pudo guardar: {e}", flush=True)
    try:
        notificar_interno(JAVIER_PERSONAL, f"💬 RETRO de {nombre}:\n«{texto[:900]}»",
                          resumen_para_plantilla=f"Retro de {nombre}: {texto[:150]}", template_name="seguimiento_lead")
    except Exception:
        pass


def _checkin_coaches():
    cid = os.environ.get("COACH_CHECKIN", "").strip()
    if not cid:
        return
    time.sleep(100)
    try:
        sh = _retro_hoja()
        filas = sh.get_all_values()
        marca = f"CHECK-IN {cid}"
        enviado = next((r for r in filas[1:] if len(r) > 3 and r[1] == marca), None)
        if enviado:
            try:   # sigue abierta la ventana de 72 h desde el envío
                _RETRO["desde"] = time.mktime(time.strptime(enviado[0][:16], "%Y-%m-%d %H:%M"))
            except Exception:
                _RETRO["desde"] = time.time()
            return
        hora = int(hora_gdl()[11:13])
        if not (9 <= hora < 20):
            print("[MAX-RETRO] Fuera de horario: el check-in espera al siguiente arranque en horario.", flush=True)
            return
        for v in VENDEDORES[1:]:
            txt = COACH_CHECKIN_TEXTO.format(nombre=v["nombre"].split()[0])
            notificar_interno(v["phone"], txt, resumen_para_plantilla=f"{v['nombre'].split()[0]}, soy MAX: ¿cómo vas con tus clientes? Cuéntame tus experiencias y aprendizajes.",
                              template_name="seguimiento_lead")
            time.sleep(3)
        sh.append_row([hora_gdl(), marca, "", "Mensaje de check-in enviado a los coaches"])
        _RETRO["desde"] = time.time()
        print(f"[MAX-RETRO] Check-in {cid} enviado a {len(VENDEDORES) - 1} coaches", flush=True)
    except Exception as e:
        print(f"[MAX-RETRO] Error en el check-in: {e}", flush=True)


threading.Thread(target=_checkin_coaches, daemon=True).start()




# =====================================================================
# SALUD DE LA API DE ANTHROPIC (crédito): aviso inmediato a Javier
# =====================================================================
_API_SALUD = {"ok": True, "ultimo_aviso": 0, "error": ""}


def _revisar_api_anthropic():
    try:
        r = requests.post(ANTHROPIC_API, timeout=30, headers={
            "x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": CLAUDE_MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
        if r.status_code == 200:
            if not _API_SALUD["ok"]:
                print("[MAX-API] La API de Anthropic volvió a funcionar.", flush=True)
                try:
                    notificar_interno(JAVIER_PERSONAL, "✅ La inteligencia de MAX volvió a funcionar. Ya atiende normalmente.",
                                      resumen_para_plantilla="La inteligencia de MAX volvió a funcionar.", template_name="seguimiento_lead")
                except Exception:
                    pass
            _API_SALUD.update(ok=True, error="")
            return True
        txt = r.text[:300]
        _API_SALUD.update(ok=False, error=txt)
        print(f"[MAX-API] Falla de la API: {r.status_code} {txt}", flush=True)
        if time.time() - _API_SALUD["ultimo_aviso"] > 3 * 3600:
            _API_SALUD["ultimo_aviso"] = time.time()
            motivo = "se quedó SIN CRÉDITO" if "credit balance" in txt.lower() else f"está fallando (código {r.status_code})"
            aviso = (f"🚨 URGENTE: la API de Anthropic que usa MAX {motivo}. MAX no puede responder con inteligencia a clientes ni a coaches. "
                     "Recarga crédito en console.anthropic.com → Plans & Billing.")
            try:
                notificar_interno(JAVIER_PERSONAL, aviso, resumen_para_plantilla=aviso[:200], template_name="seguimiento_lead")
            except Exception:
                pass
            try:
                _coach_correo([GMAIL_USER, "javiermendosalinas@gmail.com"], "🚨 MAX sin inteligencia: revisar crédito de Anthropic", f"<p>{aviso}</p><p>Detalle: {txt}</p>")
            except Exception:
                pass
        return False
    except Exception as e:
        print(f"[MAX-API] No se pudo revisar la API: {e}", flush=True)
        return None


def _loop_api_salud():
    time.sleep(30)
    while True:
        _revisar_api_anthropic()
        time.sleep(600)


threading.Thread(target=_loop_api_salud, daemon=True).start()




# =====================================================================
# CAMPAÑA OPEN HOUSE A LA BASE DE CLIENTES DE MAX (plantilla de Marketing)
# =====================================================================
# Plantilla de Marketing aprobada en WATI (OH_PLANTILLA, sin variables, con
# botones "Quiero visitar" y "BAJA"). Rondas: OH_RONDAS. Excluye a quien pidió
# BAJA (hoja Consentimientos), a los coaches y a Javier. Las rondas siguientes
# solo van a quien no respondió. Registro en la hoja "Campaña OH Clientes".
OH_PLANTILLA = os.environ.get("OH_PLANTILLA", "open_house_bella_vittoria")
OH_RONDAS = [r.strip() for r in os.environ.get("OH_RONDAS", "2026-10-26,2026-10-28,2026-10-30").split(",") if r.strip()]
OH_HOJA = "Campaña OH Clientes"
OH_COLS = ["FECHA Y HORA", "RONDA", "WHATSAPP", "ESTADO"]
_OH = {"enviados": set(), "respondio": set(), "plantilla_ok": None, "aviso_plantilla": 0}


def _oh_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, OH_HOJA, OH_COLS) if libro else None


def _oh_registrar_respuesta(phone):
    """Un cliente que recibió la campaña escribió: ya no recibe las siguientes rondas."""
    t10 = _ultimos10(phone)
    if t10 in _OH["enviados"] and t10 not in _OH["respondio"]:
        _OH["respondio"].add(t10)
        try:
            _oh_hoja().append_row([hora_gdl(), "-", t10, "RESPONDIO"])
        except Exception:
            pass


def _oh_destinatarios():
    libro, _ = _sheets_client()
    tels = []
    try:
        for r in libro.worksheet("Bitácora Contactos").get_all_values()[1:]:
            if len(r) > 1 and r[1]:
                t10 = _ultimos10(r[1])
                if len(t10) == 10 and t10 not in tels:
                    tels.append(t10)
    except Exception as e:
        print(f"[MAX-OH] Bitácora no disponible: {e}", flush=True)
    bajas = set()
    try:
        for r in _get_o_crear_hoja(libro, HOJA_CONSENT, COLS_CONSENT).get_all_values()[1:]:
            if len(r) > 2 and r[2] == "BAJA":
                bajas.add(_ultimos10(r[1]))
    except Exception:
        pass
    internos = {_ultimos10(v["phone"]) for v in VENDEDORES} | {_ultimos10(JAVIER_PERSONAL)}
    try:
        internos |= set(_coaches_activos().keys())
    except Exception:
        pass
    return [t for t in tels if t not in bajas and t not in internos]


def _oh_paso():
    ahora = hora_gdl(); hoy, hora = ahora[:10], int(ahora[11:13])
    activas = [i for i, r in enumerate(OH_RONDAS) if r <= hoy]
    if not activas or not (10 <= hora < 19):
        return
    ronda = OH_RONDAS[activas[-1]]
    sh = _oh_hoja()
    log = sh.get_all_values()[1:]
    _OH["enviados"] |= {r[2] for r in log if len(r) > 3 and r[3] == "ENVIADO"}
    _OH["respondio"] |= {r[2] for r in log if len(r) > 3 and r[3] == "RESPONDIO"}
    ya = {r[2] for r in log if len(r) > 3 and r[1] == ronda and r[3] == "ENVIADO"}
    pendientes = [t for t in _oh_destinatarios() if t not in ya and t not in _OH["respondio"]]
    if not pendientes:
        return
    enviados = fallas = 0
    for t10 in pendientes[:150]:          # tandas de 150 cada 10 minutos
        ok = wati_send_template_message("521" + t10, OH_PLANTILLA, [])
        if ok:
            sh.append_row([hora_gdl(), ronda, t10, "ENVIADO"])
        if ok:
            enviados += 1; _OH["enviados"].add(t10); fallas = 0
        else:
            fallas += 1
            if fallas >= 5:   # casi seguro: la plantilla aún no está aprobada
                if time.time() - _OH["aviso_plantilla"] > 6 * 3600:
                    _OH["aviso_plantilla"] = time.time()
                    try:
                        notificar_interno(JAVIER_PERSONAL, f"⚠️ La campaña del Open House no puede enviar la plantilla «{OH_PLANTILLA}». "
                                          "Revisa en WATI que esté aprobada por Meta con ese nombre exacto.",
                                          resumen_para_plantilla=f"Campaña OH: plantilla {OH_PLANTILLA} no disponible", template_name="seguimiento_lead")
                    except Exception:
                        pass
                # se borran los 5 errores para reintentar cuando quede aprobada
                print(f"[MAX-OH] La plantilla {OH_PLANTILLA} falla: pauso y reintento después.", flush=True)
                break
        time.sleep(2.5)
    print(f"[MAX-OH] Ronda {ronda}: {enviados} enviados en esta tanda, {max(0, len(pendientes) - enviados)} pendientes", flush=True)


def _loop_oh():
    time.sleep(150)
    while True:
        try:
            if os.environ.get("OH_ACTIVA", "0") == "1":
                _oh_paso()
        except Exception as e:
            print(f"[MAX-OH] Error: {e}", flush=True)
        time.sleep(600)


threading.Thread(target=_loop_oh, daemon=True).start()




def _oh_armar_lista_whatsapp():
    """Pestaña 'Envío OH Clientes' para enviar desde números personales con Claude en Chrome."""
    if os.environ.get("OH_LISTA", "0") != "1":
        return
    time.sleep(120)
    try:
        libro, _ = _sheets_client()
        filas = libro.worksheet("Bitácora Contactos").get_all_values()
        h = filas[0] if filas else []
        destinos = set(_oh_destinatarios())
        vistos, salida = set(), []
        for r in filas[1:]:
            if len(r) < 2:
                continue
            t10 = _ultimos10(r[1])
            if t10 not in destinos or t10 in vistos:
                continue
            vistos.add(t10)
            d = dict(zip(h, r))
            primer = (d.get("PRIMER MENSAJE") or (r[2] if len(r) > 2 else ""))[:120]
            nombre = (d.get("NOMBRE") or d.get("NOMBRE CLIENTE") or "").strip()
            salida.append([t10, nombre, (r[0] if r else "")[:10], primer, "33 2577 3277" if len(salida) % 2 == 0 else "33 4444 1444", "", "", "", ""])
        cols = ["WHATSAPP", "NOMBRE", "PRIMER CONTACTO", "QUÉ PREGUNTÓ", "ENVIAR DESDE", "RONDA 1 (26-27 OCT)", "RONDA 2 (MIÉ 28)", "RONDA 3 (VIE 30)", "RESPONDIÓ / BAJA"]
        try:
            sh = libro.worksheet("Envío OH Clientes")
            sh.clear()
        except Exception:
            sh = libro.add_worksheet(title="Envío OH Clientes", rows=len(salida) + 10, cols=len(cols))
        sh.update("A1", [cols] + salida)
        print(f"[MAX-OH] Pestaña 'Envío OH Clientes' lista: {len(salida)} clientes (sin bajas ni coaches)", flush=True)
    except Exception as e:
        print(f"[MAX-OH] No se pudo armar la lista: {e}", flush=True)


threading.Thread(target=_oh_armar_lista_whatsapp, daemon=True).start()




def _diag_aciertamax():
    """Revisión puntual de aciertamax.com (sitio de EasyBroker de Acierta) y de una ficha."""
    time.sleep(35)
    for url in ("https://www.aciertamax.com/", "https://aciertamax.com/",
                "https://www.aciertamax.com/property/preventa-eleva-gonzaga-jardines-de-guadalupe-zapopan-guadalajara-jalisco",
                "https://www.aciertamax.com/properties"):
        try:
            t0 = time.time()
            r = requests.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140 Safari/537.36"})
            tit = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
            print(f"[MAX-ACIERTAMAX] {url} → {r.status_code} en {time.time()-t0:.1f}s · final {r.url} · «{(tit.group(1).strip()[:80] if tit else '')}» · {len(r.text)} bytes", flush=True)
        except Exception as e:
            print(f"[MAX-ACIERTAMAX] {url} → ERROR {type(e).__name__}: {str(e)[:120]}", flush=True)


threading.Thread(target=_diag_aciertamax, daemon=True).start()


def _diag_dns_sitios():
    """Revisión de DNS (vía Google DNS) de los sitios sin certificado: A, AAAA, CNAME, CAA."""
    time.sleep(40)
    for dom in ("villadhara.com.mx", "www.villadhara.com.mx", "losprofesionalesinmobiliarios.com", "www.losprofesionalesinmobiliarios.com", "ikono-altadireccion.com"):
        for tipo in ("A", "AAAA", "CNAME", "CAA", "NS"):
            try:
                j = requests.get("https://dns.google/resolve", params={"name": dom, "type": tipo}, timeout=15).json()
                resp = [a.get("data") for a in j.get("Answer", [])]
                print(f"[MAX-DNS] {dom} {tipo}: {resp or '—'} (status {j.get('Status')})", flush=True)
            except Exception as e:
                print(f"[MAX-DNS] {dom} {tipo}: error {e}", flush=True)


threading.Thread(target=_diag_dns_sitios, daemon=True).start()




# =====================================================================
# PREFERENCIAS DE ATENCIÓN DE LOS COACHES Y REPARTO AUTOMÁTICO
# =====================================================================
# Cada coach define una vez (en acierta.pro/coach-preferencias.html con su liga
# personal): días y horario, operaciones y montos que atiende, y su zona dibujada
# en el mapa. Con "disponible"/"no disponible" enciende o apaga la entrega al
# momento. Un cliente se reparte por turnos entre los coaches que cumplen TODO
# (disponible, en horario, monto y zona); si nadie cumple, es de Javier.
PREFS_HOJA = "Preferencias coaches"
PREFS_COLS = ["WHATSAPP", "NOMBRE", "DISPONIBLE", "DIAS", "HORA_INI", "HORA_FIN", "ATIENDE_VENTA", "VENTA_MIN", "VENTA_MAX",
              "ATIENDE_RENTA", "RENTA_MIN", "RENTA_MAX", "ZONAS", "ACTUALIZADO"]
_PREFS = {"t": 0, "m": {}}
DIAS_SEMANA = ["lun", "mar", "mie", "jue", "vie", "sab", "dom"]


def _prefs_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, PREFS_HOJA, PREFS_COLS) if libro else None


def _prefs_todas(fresco=False):
    if not fresco and _PREFS["m"] and time.time() - _PREFS["t"] < 120:
        return _PREFS["m"]
    m = {}
    try:
        for i, r in enumerate(_prefs_hoja().get_all_values()[1:], start=2):
            if r and r[0]:
                d = dict(zip(PREFS_COLS, r + [""] * (len(PREFS_COLS) - len(r))))
                d["_fila"] = i
                m[_ultimos10(r[0])] = d
        _PREFS.update(t=time.time(), m=m)
    except Exception as e:
        print(f"[MAX-PREFS] No se pudieron leer las preferencias: {e}", flush=True)
    return _PREFS["m"]


def _prefs_guardar(tel10, nombre, cambios):
    sh = _prefs_hoja()
    actual = _prefs_todas(fresco=True).get(tel10)
    fila = [actual.get(c, "") if actual else "" for c in PREFS_COLS]
    fila[0], fila[1] = tel10, nombre
    for k, v in cambios.items():
        fila[PREFS_COLS.index(k)] = v
    fila[PREFS_COLS.index("ACTUALIZADO")] = hora_gdl()
    if actual:
        sh.update(f"A{actual['_fila']}", [fila])
    else:
        if not fila[PREFS_COLS.index("DISPONIBLE")]:
            fila[PREFS_COLS.index("DISPONIBLE")] = "Sí"
        sh.append_row(fila)
    _PREFS["t"] = 0


def _coach_token_prefs(tel10):
    return hmac.new(_asesor_llave(), ("coachprefs:" + tel10).encode(), hashlib.sha256).hexdigest()[:20]


def _coach_liga_prefs(tel10):
    return f"https://acierta.pro/coach-preferencias.html?w={tel10}&t={_coach_token_prefs(tel10)}"


def _coaches_red():
    """{tel10: nombre} de todos los coaches (sin Javier)."""
    red = {_ultimos10(v["phone"]): v["nombre"] for v in VENDEDORES[1:]}
    try:
        red.update({k: v["nombre"] for k, v in _coaches_activos().items()})
    except Exception:
        pass
    red.pop(_ultimos10(JAVIER_PHONE), None)
    for t in _TEL_TERRITORIALES:      # las coaches con plaza propia (Tepic) no entran al reparto de la ZMG
        red.pop(t, None)
    return red


def _num(x):
    try:
        return float(str(x).replace(",", "").replace("$", "").strip() or 0)
    except Exception:
        return 0.0


def _en_horario(p):
    if (p.get("DISPONIBLE") or "").strip().lower().startswith("no"):
        return False
    dias = [d.strip() for d in (p.get("DIAS") or "").split(",") if d.strip()]
    if not dias:
        return False
    ahora = hora_gdl()
    try:
        import datetime as _dt
        dia = DIAS_SEMANA[_dt.date(int(ahora[:4]), int(ahora[5:7]), int(ahora[8:10])).weekday()]
    except Exception:
        return False
    if dia not in dias:
        return False
    hm = int(ahora[11:13]) * 60 + int(ahora[14:16])
    def mins(s, defecto):
        try:
            h, mm = (s or defecto).split(":"); return int(h) * 60 + int(mm)
        except Exception:
            return None
    ini, fin = mins(p.get("HORA_INI"), "09:00"), mins(p.get("HORA_FIN"), "19:00")
    return ini is not None and fin is not None and ini <= hm < fin


def _punto_en_poligono(lat, lon, poli):
    dentro, j = False, len(poli) - 1
    for i in range(len(poli)):
        yi, xi = poli[i][0], poli[i][1]; yj, xj = poli[j][0], poli[j][1]
        if ((xi > lon) != (xj > lon)) and (lat < (yj - yi) * (lon - xi) / ((xj - xi) or 1e-12) + yi):
            dentro = not dentro
        j = i
    return dentro


def _cumple(p, ctx):
    """¿El coach con preferencias p puede atender este cliente ahora?"""
    if not _en_horario(p):
        return False
    op = (ctx.get("operacion") or "").upper()
    precio = ctx.get("precio") or 0
    if op.startswith("RENTA"):
        if not (p.get("ATIENDE_RENTA") or "").lower().startswith("s"):
            return False
        lo, hi = _num(p.get("RENTA_MIN")), _num(p.get("RENTA_MAX"))
    else:
        if not (p.get("ATIENDE_VENTA") or "").lower().startswith("s"):
            return False
        lo, hi = _num(p.get("VENTA_MIN")), _num(p.get("VENTA_MAX"))
    if precio and ((lo and precio < lo) or (hi and precio > hi)):
        return False
    lat, lon = ctx.get("lat"), ctx.get("lon")
    if lat and lon:
        try:
            zonas = json.loads(p.get("ZONAS") or "[]")
        except Exception:
            zonas = []
        if not zonas or not any(_punto_en_poligono(float(lat), float(lon), z) for z in zonas if len(z) >= 3):
            return False
    return True


def _contexto_de_propiedades(propiedades):
    """Toma la primera propiedad con datos para decidir monto, operación y ubicación."""
    for pr in propiedades or []:
        c = (pr.get("codigo_eb") or "").upper()
        p = next((x for x in INVENTARIO_ZMG if (x.get("codigo_eb") or "").upper() == c), None) if c else None
        if p:
            return {"operacion": p.get("Operación", ""), "precio": p.get("Precio") or 0, "lat": p.get("lat"), "lon": p.get("lon"), "clave": c,
                    "municipio": p.get("Municipio", "")}
        if pr.get("precio") or pr.get("operacion"):
            return {"operacion": pr.get("operacion", ""), "precio": pr.get("precio") or 0, "lat": pr.get("lat"), "lon": pr.get("lon"), "clave": c,
                    "municipio": pr.get("municipio", "")}
    return {}


# Reglas de Javier (25-nov-2026): en la ZMG, venta de más de $3.5 M o renta de más de $30 mil
# al mes son SIEMPRE de Javier (JMS). Lo que ningún coach cubre (horario, zona o montos) también
# es de Javier, marcado como prioridad baja. Horario de JMS para agendar con los originadores.
JMS_VENTA_MIN = float(os.environ.get("JMS_VENTA_MIN", "3500000"))
JMS_RENTA_MIN = float(os.environ.get("JMS_RENTA_MIN", "30000"))
JMS_HORARIO = os.environ.get("JMS_HORARIO", "de 8:00 a 12:00 y de 17:00 a 20:00")
MUNICIPIOS_ZMG = ("guadalajara", "zapopan", "tlaquepaque", "tonala", "tlajomulco", "el salto", "juanacatlan",
                  "ixtlahuacan", "zapotlanejo", "acatlan")


def _alto_valor_zmg(ctx):
    if not ctx:
        return False
    precio = _num(ctx.get("precio"))
    if not precio:
        return False
    muni = _norm_txt(ctx.get("municipio") or "")
    if muni and not any(m in muni for m in MUNICIPIOS_ZMG):
        return False
    if (ctx.get("operacion") or "").upper().startswith("RENTA"):
        return precio > JMS_RENTA_MIN
    return precio > JMS_VENTA_MIN


def _horario_coach_texto(vendedor):
    """Ventana para agendar que se le da al originador (variable 4 de la plantilla)."""
    tel10 = _ultimos10((vendedor or {}).get("phone", ""))
    if not vendedor or tel10 == _ultimos10(JAVIER_PHONE):
        return f"Para agendar la visita, Javier Mendoza tiene disponible {JMS_HORARIO}. ¿Qué día y hora te acomoda dentro de esa ventana?"
    p = _prefs_todas().get(tel10) or {}
    if p.get("HORA_INI") and p.get("HORA_FIN"):
        dias = (p.get("DIAS") or "").replace(",", ", ")
        return (f"Para agendar la visita, {(vendedor.get('nombre') or 'nuestro coach').split()[0]} tiene disponible de {p['HORA_INI']} a {p['HORA_FIN']}"
                + (f" ({dias})" if dias else "") + ". ¿Qué día y hora te acomoda dentro de esa ventana?")
    return "Para agendar la visita, ¿qué días y horarios tienes para mostrarla esta semana?"


def _vendedor_por_preferencias(ctx):
    """Coach elegible por turnos, o Javier si nadie cumple."""
    javier = VENDEDORES[0]
    if _alto_valor_zmg(ctx):
        print(f"[MAX-REPARTO] {ctx.get('clave') or ''} {ctx.get('operacion')} ${ctx.get('precio')}: alto valor ZMG → Javier", flush=True)
        return dict(javier, motivo="alto_valor")
    prefs = _prefs_todas()
    red = _coaches_red()
    elegibles = [t for t in red if t in prefs and _cumple(prefs[t], ctx)]
    if not elegibles:
        print(f"[MAX-REPARTO] Nadie cumple {ctx}: el cliente es de Javier (prioridad baja)", flush=True)
        return dict(javier, motivo="baja")
    ultimo = ""
    try:
        valores = _crm_sheet().get_all_values()
        iv = CRM_COLUMNAS.index("VENDEDOR")
        nombres_eleg = {red[t] for t in elegibles}
        for fila in reversed(valores[1:]):
            if iv < len(fila) and fila[iv].strip() in nombres_eleg:
                ultimo = fila[iv].strip(); break
    except Exception:
        pass
    orden = sorted(elegibles, key=lambda t: red[t])
    nombres = [red[t] for t in orden]
    sig = orden[(nombres.index(ultimo) + 1) % len(orden)] if ultimo in nombres else orden[0]
    v = next((x for x in VENDEDORES if _ultimos10(x["phone"]) == sig), None) or {"nombre": red[sig], "phone": "521" + sig}
    print(f"[MAX-REPARTO] {ctx.get('clave') or ''} {ctx.get('operacion')} ${ctx.get('precio')}: {len(elegibles)} elegibles → {v['nombre']}", flush=True)
    return v


def _coach_cambia_disponibilidad(phone, texto):
    t = _norm_txt(texto).strip(" .!¡¿?")
    if t in ("tablero", "mi tablero", "como voy"):
        tel10 = _ultimos10(phone)
        nombre = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == tel10), None) or _coaches_red().get(tel10, "")
        mes, m = _tablero_equipo()
        wati_send_text(phone, _texto_tablero(_tablero_de(nombre, mes, m)) + f"\n\nTu tablero gráfico: {_liga_tablero_coach(tel10)}", copiar=False)
        return True
    if t not in ("disponible", "no disponible", "ya estoy disponible", "estoy disponible", "no estoy disponible", "preferencias", "mis preferencias"):
        return False
    tel10 = _ultimos10(phone)
    nombre = _coaches_red().get(tel10) or next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == tel10), tel10)
    if t.startswith("preferencias") or t == "mis preferencias":
        wati_send_text(phone, f"📋 PREFERENCIAS DE ATENCIÓN · Aquí puedes revisarlas o cambiarlas: {_coach_liga_prefs(tel10)}", copiar=False)
        return True
    disp = "No" if t.startswith("no") else "Sí"
    _prefs_guardar(tel10, nombre, {"DISPONIBLE": disp})
    p = _prefs_todas(fresco=True).get(tel10, {})
    faltan = not (p.get("DIAS") and (p.get("ATIENDE_VENTA") or p.get("ATIENDE_RENTA")))
    wati_send_text(phone, ("✅ Listo, estás DISPONIBLE: te llegarán clientes dentro de tu horario, montos y zona." if disp == "Sí"
                           else "⏸️ Listo, quedaste NO DISPONIBLE: no te llegarán clientes hasta que me escribas «disponible».")
                   + (f"\n\nOjo: aún no tienes tus preferencias completas, y sin ellas no te puedo asignar clientes. Llénalas aquí: {_coach_liga_prefs(tel10)}" if faltan and disp == "Sí" else ""),
                   copiar=False)
    print(f"[MAX-PREFS] {nombre}: {disp}", flush=True)
    return True


def _enviar_liga_prefs_coaches():
    """Una sola vez (COACH_PREFS_ENVIO=<id>): manda la liga de preferencias a los coaches que no las tienen."""
    cid = os.environ.get("COACH_PREFS_ENVIO", "").strip()
    if not cid:
        return
    time.sleep(130)
    try:
        sh = _prefs_hoja()
        if any(len(r) > 1 and r[0] == f"ENVIO-{cid}" for r in sh.get_all_values()):
            return
        prefs = _prefs_todas(fresco=True)
        enviados = 0
        for tel10, nombre in _coaches_red().items():
            if tel10 in prefs and prefs[tel10].get("DIAS"):
                continue
            txt = (("⏰ RECORDATORIO · Todavía no tenemos tu horario y tu zona, y ya están llegando clientes.\n"
                    if "record" in cid.lower() else "") +
                   f"📋 PREFERENCIAS DE ATENCIÓN · Hola, {nombre.split()[0]} 👋 A partir de ahora tú decides qué clientes atiendes. "
                   "En un minuto, indica tus días y horario, los montos de venta y renta que atiendes, y dibuja tu zona en el mapa:\n"
                   f"{_coach_liga_prefs(tel10)}\n\n"
                   "Te llegará UN solo mensaje por cliente, solo de los que cumplan lo que elijas. "
                   "En cualquier momento escríbeme «disponible» o «no disponible», o «preferencias» para cambiarlas.")
            notificar_interno("521" + tel10, txt, resumen_para_plantilla=f"{nombre.split()[0]}: elige tu horario, montos y zona para recibir clientes: {_coach_liga_prefs(tel10)}",
                              template_name="seguimiento_lead")
            enviados += 1
            time.sleep(3)
        sh.append_row([f"ENVIO-{cid}", "Envío de la liga de preferencias", "", "", "", "", "", "", "", "", "", "", "", hora_gdl()])
        print(f"[MAX-PREFS] Liga de preferencias enviada a {enviados} coaches", flush=True)
    except Exception as e:
        print(f"[MAX-PREFS] Error enviando la liga: {e}", flush=True)


threading.Thread(target=_enviar_liga_prefs_coaches, daemon=True).start()


@app.route("/api/coach/prefs", methods=["GET", "POST", "OPTIONS"])
def api_coach_prefs():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    d = (_asesor_json(200_000) or {}) if request.method == "POST" else request.args
    tel10 = _ultimos10(str(d.get("w") or ""))
    if len(tel10) != 10 or not hmac.compare_digest(str(d.get("t") or ""), _coach_token_prefs(tel10)):
        return _camino_resp({"ok": False, "error": "Liga no válida. Pídele a MAX tu liga escribiendo «preferencias»."}, 403)
    nombre = _coaches_red().get(tel10) or next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == tel10), "")
    if request.method == "GET":
        p = _prefs_todas(fresco=True).get(tel10, {})
        return _camino_resp({"ok": True, "nombre": nombre, "prefs": {k: v for k, v in p.items() if not k.startswith("_")}})
    dias = [x for x in (d.get("dias") or []) if x in DIAS_SEMANA]
    zonas = d.get("zonas") or []
    try:
        zonas = [[[round(float(a), 6), round(float(b), 6)] for a, b in z] for z in zonas if isinstance(z, list) and len(z) >= 3][:10]
    except Exception:
        return _camino_resp({"ok": False, "error": "La zona dibujada no es válida."}, 400)
    if not dias or not (d.get("atiende_venta") or d.get("atiende_renta")) or not zonas:
        return _camino_resp({"ok": False, "error": "Elige al menos un día, una operación (venta o renta) y dibuja tu zona."}, 400)
    _prefs_guardar(tel10, nombre, {
        "DIAS": ",".join(dias), "HORA_INI": str(d.get("hora_ini") or "09:00")[:5], "HORA_FIN": str(d.get("hora_fin") or "19:00")[:5],
        "ATIENDE_VENTA": "Sí" if d.get("atiende_venta") else "No", "VENTA_MIN": str(int(_num(d.get("venta_min")))), "VENTA_MAX": str(int(_num(d.get("venta_max")))),
        "ATIENDE_RENTA": "Sí" if d.get("atiende_renta") else "No", "RENTA_MIN": str(int(_num(d.get("renta_min")))), "RENTA_MAX": str(int(_num(d.get("renta_max")))),
        "ZONAS": json.dumps(zonas)})
    print(f"[MAX-PREFS] Preferencias guardadas: {nombre} ({tel10}), {len(zonas)} zonas", flush=True)
    try:
        wati_send_text("521" + tel10, "✅ Guardé tus preferencias de atención. Te llegarán solo los clientes que cumplan lo que elegiste. "
                       "Escríbeme «no disponible» cuando no quieras recibir, y «disponible» para volver.", copiar=False)
    except Exception:
        pass
    return _camino_resp({"ok": True})




def _tablero_resumen():
    """Conteos del embudo por vendedor y por mes (sin datos personales), para el tablero de indicadores."""
    if os.environ.get("TABLERO_LOG", "0") != "1":
        return
    time.sleep(60)
    try:
        filas = _crm_sheet().get_all_values()
        h = filas[0]; idx = {c: h.index(c) for c in h}
        g = lambda r, c: (r[idx[c]].strip() if c in idx and idx[c] < len(r) else "")
        si = lambda v: v.lower().startswith("s")
        res, claves = {}, {}
        for r in filas[1:]:
            if not g(r, "FOLIO"):
                continue
            vend = g(r, "VENDEDOR") or "Sin asignar"
            mes = (g(r, "CREADO") or "")[:7] or "sin-fecha"
            k = (vend, mes)
            d = res.setdefault(k, {"clientes": 0, "contactados": 0, "con_originador": 0, "citas": 0, "visitas": 0, "operaciones": 0, "concluidos": 0})
            d["clientes"] += 1
            d["contactados"] += si(g(r, "CONTACTO_CLIENTE"))
            d["con_originador"] += si(g(r, "CONTACTO_ORIGINADOR"))
            d["citas"] += bool(g(r, "FECHA_HORA_CITA"))
            d["visitas"] += bool(g(r, "VISITA_RESULTADO"))
            d["operaciones"] += bool(g(r, "OPERACION"))
            d["concluidos"] += si(g(r, "CONCLUIDO"))
            for c in re.findall(r"(?:EB|NJ)-[A-Z0-9]{3,8}", g(r, "PROPIEDADES").upper()):
                claves[c] = claves.get(c, 0) + 1
        filas_out = [dict(vendedor=k[0], mes=k[1], **v) for k, v in sorted(res.items())]
        print("[MAX-TABLERO] EMBUDO " + json.dumps(filas_out, ensure_ascii=False), flush=True)
        top = sorted(claves.items(), key=lambda x: -x[1])[:25]
        print("[MAX-TABLERO] CLAVES " + json.dumps(top), flush=True)
    except Exception as e:
        print(f"[MAX-TABLERO] Error: {e}", flush=True)


threading.Thread(target=_tablero_resumen, daemon=True).start()




# =====================================================================
# TABLERO DIARIO DE CADA COACH (mes en curso, contra el promedio del equipo)
# =====================================================================
# Métricas del mes: recibidos, llamados (contacto con el cliente), en seguimiento
# (abiertos y ya contactados), citas, visitas y cierres (hoja "Operaciones cerradas").
# Cada mañana, lunes a sábado a las 8:30, MAX manda a cada coach su resumen y la
# liga a su tablero gráfico; a Javier, el resumen del equipo.
OPS_HOJA = "Operaciones cerradas"
OPS_COLS = ["FECHA", "MES", "VENDEDOR", "PROPIEDAD", "TIPO", "VALOR", "INGRESO_ACIERTA", "PARTE_VENDEDOR"]


def _tablero_equipo(mes=None):
    """{nombre: métricas} del mes para todos los vendedores con clientes o en la red."""
    mes = mes or hora_gdl()[:7]
    filas = _crm_sheet().get_all_values()
    h = filas[0]; ix = {c: h.index(c) for c in h}
    g = lambda r, c: (r[ix[c]].strip() if c in ix and ix[c] < len(r) else "")
    si = lambda v: v.lower().startswith("s")
    nombres = {v["nombre"] for v in VENDEDORES}
    try:
        nombres |= {v["nombre"] for v in _coaches_activos().values()}
    except Exception:
        pass
    alias = {"Javier": "Javier Mendoza"}
    m = {n: {"recibidos": 0, "llamados": 0, "seguimiento": 0, "citas": 0, "visitas": 0, "cierres": 0, "ingreso": 0} for n in nombres}
    for r in filas[1:]:
        if not g(r, "FOLIO") or not g(r, "CREADO").startswith(mes):
            continue
        n = alias.get(g(r, "VENDEDOR"), g(r, "VENDEDOR")) or "Sin asignar"
        d = m.setdefault(n, {"recibidos": 0, "llamados": 0, "seguimiento": 0, "citas": 0, "visitas": 0, "cierres": 0, "ingreso": 0})
        d["recibidos"] += 1
        contacto = si(g(r, "CONTACTO_CLIENTE"))
        d["llamados"] += contacto
        d["seguimiento"] += (contacto and not si(g(r, "CONCLUIDO")))
        d["citas"] += bool(g(r, "FECHA_HORA_CITA"))
        d["visitas"] += bool(g(r, "VISITA_RESULTADO"))
    try:
        libro, _ = _sheets_client()
        for r in _get_o_crear_hoja(libro, OPS_HOJA, OPS_COLS).get_all_values()[1:]:
            if len(r) > 6 and r[1] == mes:
                n = alias.get(r[2], r[2])
                d = m.setdefault(n, {"recibidos": 0, "llamados": 0, "seguimiento": 0, "citas": 0, "visitas": 0, "cierres": 0, "ingreso": 0})
                d["cierres"] += 1
                try:
                    d["ingreso"] += float(str(r[6]).replace(",", "").replace("$", "") or 0)
                except Exception:
                    pass
    except Exception as e:
        print(f"[MAX-TABLERO] Operaciones cerradas no disponibles: {e}", flush=True)
    m.pop("Sin asignar", None)
    return mes, m


def _tablero_de(nombre, mes, m):
    """Métricas del coach + promedio del equipo + lugar (1 = mejor) por métrica."""
    yo = m.get(nombre, {k: 0 for k in ("recibidos", "llamados", "seguimiento", "citas", "visitas", "cierres", "ingreso")})
    metr = ["recibidos", "llamados", "seguimiento", "citas", "visitas", "cierres"]
    n = max(1, len(m))
    prom = {k: round(sum(v[k] for v in m.values()) / n, 1) for k in metr}
    lugar = {k: 1 + sum(1 for v in m.values() if v[k] > yo[k]) for k in metr}
    tasa = round(100 * yo["llamados"] / yo["recibidos"]) if yo["recibidos"] else 0
    tasa_eq = round(100 * sum(v["llamados"] for v in m.values()) / max(1, sum(v["recibidos"] for v in m.values())))
    return {"nombre": nombre, "mes": mes, "yo": yo, "promedio": prom, "lugar": lugar, "equipo": n, "tasa_llamado": tasa, "tasa_llamado_equipo": tasa_eq}


def _liga_tablero_coach(tel10):
    return f"https://acierta.pro/coach-tablero.html?w={tel10}&t={_coach_token_prefs(tel10)}"


@app.route("/api/coach/tablero", methods=["GET", "OPTIONS"])
def api_coach_tablero():
    if request.method == "OPTIONS":
        return _camino_resp({}, 204)
    tel10 = _ultimos10(str(request.args.get("w") or ""))
    if len(tel10) != 10 or not hmac.compare_digest(str(request.args.get("t") or ""), _coach_token_prefs(tel10)):
        return _camino_resp({"ok": False, "error": "Liga no válida. Pídele a MAX tu tablero escribiendo «tablero»."}, 403)
    nombre = next((v["nombre"] for v in VENDEDORES if _ultimos10(v["phone"]) == tel10), None) or _coaches_red().get(tel10, "")
    mes, m = _tablero_equipo()
    return _camino_resp({"ok": True, **_tablero_de(nombre, mes, m)})


def _texto_tablero(t):
    y, p, l = t["yo"], t["promedio"], t["lugar"]
    return (f"📊 TABLERO DIARIO · {t['nombre'].split()[0]}, así vas en el mes:\n"
            f"• Clientes recibidos: {y['recibidos']} (equipo: {p['recibidos']})\n"
            f"• Llamados: {y['llamados']} · {t['tasa_llamado']}% (equipo: {t['tasa_llamado_equipo']}%)\n"
            f"• En seguimiento: {y['seguimiento']} · Citas: {y['citas']} · Visitas: {y['visitas']}\n"
            f"• Cierres: {y['cierres']}\n"
            f"Tu lugar en llamados: {l['llamados']} de {t['equipo']}.\n"
            "Recuerda: llamar en la primera hora es lo que más cierra. Cuéntame con tus palabras cómo va cada cliente.")


def _enviar_tableros_diarios():
    mes, m = _tablero_equipo()
    red = {_ultimos10(v["phone"]): v["nombre"] for v in VENDEDORES[1:]}
    try:
        red.update({k: v["nombre"] for k, v in _coaches_activos().items()})
    except Exception:
        pass
    red.pop(_ultimos10(JAVIER_PHONE), None)
    for tel10, nombre in red.items():
        t = _tablero_de(nombre, mes, m)
        txt = _texto_tablero(t) + f"\n\nTu tablero gráfico: {_liga_tablero_coach(tel10)}"
        notificar_interno("521" + tel10, txt, resumen_para_plantilla=f"Tablero diario {nombre.split()[0]}: {t['yo']['recibidos']} recibidos, {t['yo']['llamados']} llamados, {t['yo']['cierres']} cierres. {_liga_tablero_coach(tel10)}",
                          template_name="seguimiento_lead")
        time.sleep(2)
    lineas = [f"📊 TABLERO DEL EQUIPO · {mes}"]
    for n, v in sorted(m.items(), key=lambda x: -x[1]["recibidos"]):
        tasa = round(100 * v["llamados"] / v["recibidos"]) if v["recibidos"] else 0
        lineas.append(f"• {n}: {v['recibidos']} recibidos · {v['llamados']} llamados ({tasa}%) · {v['citas']} citas · {v['cierres']} cierres")
    notificar_interno(JAVIER_PERSONAL, "\n".join(lineas), resumen_para_plantilla=f"Tablero del equipo {mes}", template_name="seguimiento_lead")
    print(f"[MAX-TABLERO] Tableros diarios enviados ({len(red)} coaches + Javier)", flush=True)


def _loop_tableros():
    enviado = ""
    while True:
        try:
            ahora = hora_gdl(); hoy = ahora[:10]
            import datetime as _dt
            dow = _dt.date(int(hoy[:4]), int(hoy[5:7]), int(hoy[8:10])).weekday()   # 0 = lunes
            if (os.environ.get("TABLERO_DIARIO", "1") == "1" and dow <= 5 and ahora[11:16] >= "08:30"
                    and ahora[11:13] < "11" and enviado != hoy):
                enviado = hoy
                _enviar_tableros_diarios()
        except Exception as e:
            print(f"[MAX-TABLERO] Error en el envío diario: {e}", flush=True)
        time.sleep(300)


threading.Thread(target=_loop_tableros, daemon=True).start()




# =====================================================================
# CARTA PROPUESTA AUTOMÁTICA (cliente que llega con una ficha)
# =====================================================================
# Cuando un cliente nuevo le escribe a MAX por una propiedad, MAX le arma en
# segundo plano una carta propuesta en PDF con esa propiedad y hasta 7
# alternativas parecidas (misma operación y tipo, recámaras iguales o una más,
# precio ±15%, con foto, a menos de 5 km), con la nota de confirmar
# disponibilidad. Va directo al cliente, con copia al coach asignado y a Javier.
def _grupo_tipo(t):
    t = _norm_txt(t)
    for k, g in (("depart", "depto"), ("loft", "depto"), ("casa", "casa"), ("terreno", "terreno"), ("local", "local"),
                 ("oficina", "oficina"), ("bodega", "bodega"), ("nave", "bodega")):
        if k in t:
            return g
    return t or "otro"


def _km(la1, lo1, la2, lo2):
    import math
    p = math.pi / 180
    a = math.sin((la2 - la1) * p / 2) ** 2 + math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def _alternativas_similares(base, n=7):
    try:
        lat0, lon0 = float(base["lat"]), float(base["lon"]); precio = float(base["precio"])
    except Exception:
        return []
    op = (base.get("operacion") or "").upper()[:5]
    g = _grupo_tipo(base.get("tipo"))
    rec = base.get("recamaras") or 0
    cands, vistos = [], set()
    for p in INVENTARIO_ZMG:
        c = (p.get("codigo_eb") or "").upper()
        if not c or c == base["eb"] or not p.get("Foto") or not p.get("lat") or not p.get("lon"):
            continue
        if (p.get("Operación") or "").upper()[:5] != op or _grupo_tipo(p.get("Tipo")) != g:
            continue
        pr = p.get("Precio") or 0
        if not (0.85 * precio <= pr <= 1.15 * precio):
            continue
        r = p.get("Recámaras") or 0
        if rec and not (rec <= r <= rec + 1):
            continue
        try:
            d = _km(lat0, lon0, float(p["lat"]), float(p["lon"]))
        except Exception:
            continue
        if d > 5:
            continue
        huella = (round(pr, -3), round(float(p.get("m²") or 0)), (p.get("Colonia") or "").lower())
        if huella in vistos:          # la misma propiedad publicada por dos asesores
            continue
        vistos.add(huella)
        cands.append((d, -(p.get("Score_Comercial") or 0), c, p))
    cands.sort(key=lambda x: (x[0] > 3, x[0], x[1]))     # primero las de menos de 3 km
    out = []
    for d, _, c, p in cands[:n]:
        b = _prop_de_inventario(c, p.get("Operación", ""))
        if not b:
            continue
        dif = round(100 * ((p.get("Precio") or 0) - precio) / precio)
        b["resumen"] = ""
        b["ventajas"] = [("A unos pasos de la propiedad que te interesó" if d < 0.15 else f"A {d:.1f} km de la propiedad que te interesó"),
                         ("Mismo precio" if dif == 0 else f"{abs(dif)}% {'menos' if dif < 0 else 'más'} que la que te interesó")]
        out.append(b)
    return out


def _propuesta_automatica(phone, nombre, propiedades, vendedor, folio):
    if os.environ.get("PROPUESTA_AUTO", "1") != "1":
        return
    try:
        base = None
        for pr in propiedades or []:
            b = _prop_de_inventario(pr.get("codigo_eb"), "")
            if b and b.get("lat") and b.get("lon") and b.get("precio"):
                base = b; break
        if not base:
            return
        alts = _alternativas_similares(base)
        if len(alts) < 2:
            print(f"[MAX-AUTOPROP] {base['eb']}: solo {len(alts)} alternativas a 5 km; no se envía carta", flush=True)
            return
        base["resumen"] = ""; base["ventajas"] = ["La propiedad que te interesó"]
        import propuesta as _propmod
        primer = (nombre or "").split()[0] if nombre and not nombre.lower().startswith(("cliente", "sin nombre")) else ""
        tel_coach = _formato_tel_humano(_ultimos10(vendedor.get("phone", ""))) if vendedor else ""
        datos = {"cliente": {"nombre": nombre if primer else "", "folio": folio or ""},
                 "coach": {"nombre": (vendedor or {}).get("nombre", "Acierta Max"), "telefono": tel_coach,
                           "cargo": "Director General" if (vendedor or {}).get("nombre", "").startswith("Javier") else "Coach inmobiliario"},
                 "trato": "tu", "genero": "", "inversion": False, "vio_en_sitio": True,
                 "criterios": (f"Opciones parecidas a {base['eb']}: {base.get('tipo') or 'misma tipología'}"
                               + (f", {base['recamaras']} recámaras o más" if base.get("recamaras") else "")
                               + f", precio de ±15% sobre ${float(base['precio']):,.0f} y a menos de 5 km."),
                 "nota": ("Estas opciones están sujetas a confirmar su disponibilidad y precio vigente con el propietario o su asesor. "
                          "Tu coach de Acierta Max te ayuda a confirmarlo y a agendar tus visitas."),
                 "propiedades": [base] + alts}
        pdf = _propmod.generar_pdf(datos, detalle_fn=_detalle_con_respaldo)
        archivo = f"Propuesta_Acierta_Max_{primer or 'opciones'}.pdf"
        pid = hashlib.sha256(os.urandom(24)).hexdigest()[:28]
        _PROPUESTAS_PDF[pid] = (pdf, archivo, time.time())
        _propuesta_guardar(pid, archivo, datos)
        liga = f"https://aciertamax-webhook.onrender.com/api/asesor/pdf/{pid}"
        caption = (f"{'Hola ' + primer + ', a' if primer else 'A'}demás de la propiedad que te interesó, te preparé "
                   f"{len(alts)} opciones parecidas muy cerca, con fotos, mapa y comparativo. 🏡\n"
                   "Están sujetas a confirmar disponibilidad. ¿Cuál te gustaría visitar? Tu coach te contactará para agendar.")
        ok = wati_send_file(phone, pdf, archivo, caption)
        if not ok:
            ok = wati_send_text(phone, caption + f"\n\nAquí está tu propuesta: {liga}")
        claves = ", ".join(p["eb"] for p in [base] + alts)
        if vendedor and _ultimos10(vendedor.get("phone", "")) != _ultimos10(JAVIER_PHONE):
            wati_send_file(vendedor["phone"], pdf, archivo, f"Copia de la carta automática que MAX le envió a {nombre or 'tu cliente'} ({folio}): {claves}")
        notificar_interno(JAVIER_PHONE, f"📄 CARTA AUTOMÁTICA — {folio}\nCliente: {nombre} ({_ultimos10(phone)})\nCoach: {(vendedor or {}).get('nombre', '')}\n"
                                        f"Propiedades: {claves}\nEntregada: {'✅' if ok else '❌'}\nPDF: {liga}",
                          resumen_para_plantilla=f"Carta automática para {nombre}: {liga}")
        print(f"[MAX-AUTOPROP] Carta para {_ultimos10(phone)} con {base['eb']} + {len(alts)} alternativas · entregada={ok}", flush=True)
    except Exception as e:
        print(f"[MAX-AUTOPROP] Error: {e}", flush=True)




# =====================================================================
# ETAPA 1 · CONSULTA AUTOMÁTICA AL ORIGINADOR
# =====================================================================
# Al llegar un cliente nuevo por una propiedad con originador conocido, MAX le
# escribe (plantilla "consulta_disponibilidad", Utility) en nombre del coach:
# disponibilidad, comisión, condiciones y horarios para mostrarla. Su respuesta
# se interpreta y queda en la hoja "Consultas originador"; el coach y Javier
# reciben el resumen. Si ya no está disponible, sale del inventario y el cliente
# recibe el aviso con sus alternativas. MAX nunca negocia la comisión.
CONS_HOJA = "Consultas originador"
CONS_COLS = ["FECHA", "FOLIO", "CLAVE", "ORIGINADOR", "TEL_ORIGINADOR", "CLIENTE", "TEL_CLIENTE", "COACH", "TEL_COACH",
             "ESTADO", "DISPONIBLE", "COMISION", "CONDICIONES", "HORARIOS", "ULTIMA"]
_CONS = {"t": 0, "m": {}}


def _cons_hoja():
    libro, _ = _sheets_client()
    return _get_o_crear_hoja(libro, CONS_HOJA, CONS_COLS) if libro else None


def _cons_activas(fresco=False):
    """{tel10 originador: fila dict} de consultas abiertas en los últimos 10 días."""
    if not fresco and time.time() - _CONS["t"] < 60:
        return _CONS["m"]
    m = {}
    try:
        filas = _cons_hoja().get_all_values()
        lim = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 10 * 86400))
        for i, r in enumerate(filas[1:], start=2):
            d = dict(zip(CONS_COLS, r + [""] * (len(CONS_COLS) - len(r)))); d["_fila"] = i
            if d["TEL_ORIGINADOR"] and d["FECHA"][:10] >= lim and d["ESTADO"] in ("ENVIADA", "EN CURSO"):
                m[_ultimos10(d["TEL_ORIGINADOR"])] = d
        _CONS.update(t=time.time(), m=m)
    except Exception as e:
        print(f"[MAX-ORIGCONS] No se pudieron leer las consultas: {e}", flush=True)
    return _CONS["m"]


def _consultar_originador(phone_cliente, nombre_cliente, propiedades, vendedor, folio):
    if os.environ.get("CONSULTA_ORIGINADOR", "1") != "1":
        return
    time.sleep(20)
    try:
        for pr in (propiedades or [])[:1]:
            clave = (pr.get("codigo_eb") or "").upper()
            if not clave:
                continue
            o = _originador_auto(clave) or {}
            tel = re.sub(r"\D", "", o.get("telefono") or "")[-10:]
            if len(tel) != 10 or tel in {_ultimos10(v["phone"]) for v in VENDEDORES}:
                print(f"[MAX-ORIGCONS] {clave}: sin teléfono de originador; el coach lo contacta", flush=True)
                continue
            if tel in _cons_activas(fresco=True):
                print(f"[MAX-ORIGCONS] {clave}: ya hay una consulta abierta con {tel}", flush=True)
                continue
            asesor = (o.get("asesor") or "").strip()
            saludo = asesor.split()[0] if asesor and not any(w in asesor.lower() for w in ("inmobiliaria", "grupo", "real estate", "bienes")) else "colega"
            base = _prop_de_inventario(clave, "") or {}
            desc = f"{clave}" + (f" ({(base.get('titulo') or '')[:60]})" if base.get("titulo") else "")
            coach = (vendedor or {}).get("nombre", "Javier Mendoza")
            # 30-nov-2026 (Javier): para ser más ágiles, el originador le responde DIRECTO al coach que tomó al cliente.
            _tel_c = _ultimos10((vendedor or {}).get("phone", "") or JAVIER_PHONE)
            _tel_c_fmt = f"{_tel_c[:2]} {_tel_c[2:6]} {_tel_c[6:]}" if len(_tel_c) == 10 else _tel_c
            _var4 = (_horario_coach_texto(vendedor) + f" Por favor envíale la disponibilidad y condiciones de venta directo a "
                     f"{coach.split()[0]} a su WhatsApp {_tel_c_fmt}. ¡Gracias!")
            ok = wati_send_template_message("521" + tel, os.environ.get("PLANTILLA_ORIGINADOR", "consulta_disponibilidad"),
                                            [saludo, coach, desc, _var4])
            _cons_hoja().append_row([hora_gdl(), folio or "", clave, f"{asesor} · {o.get('inmobiliaria', '')}".strip(" ·"), tel,
                                     nombre_cliente or "", _ultimos10(phone_cliente), coach, _ultimos10((vendedor or {}).get("phone", "")),
                                     "ENVIADA" if ok else "ERROR PLANTILLA", "", "", "", "", hora_gdl()])
            _CONS["t"] = 0
            if ok:
                aviso = (f"📨 CONSULTA AL ORIGINADOR — {folio}\nMAX le escribió a {asesor or 'el originador'} ({o.get('inmobiliaria', '')}) "
                         f"por {clave}: disponibilidad, comisión, condiciones y horarios, y le pedí que te responda DIRECTO a ti "
                         f"({coach.split()[0]}, {_tel_c_fmt}).\nSu WhatsApp: {tel[:2]} {tel[2:6]} {tel[6:]} — si no te escribe pronto, "
                         f"márcale tú. Si me contesta a mí, te reenvío lo que diga.")
                if vendedor and _ultimos10(vendedor.get("phone", "")) != _ultimos10(JAVIER_PHONE):
                    wati_send_text(vendedor["phone"], aviso)
                notificar_interno(JAVIER_PHONE, aviso, resumen_para_plantilla=f"Consulta al originador de {clave} ({folio})")
            else:
                print(f"[MAX-ORIGCONS] La plantilla consulta_disponibilidad no salió (¿aún no aprobada?) para {clave}", flush=True)
            print(f"[MAX-ORIGCONS] {clave} → {tel} ({asesor}) · enviada={ok}", flush=True)
    except Exception as e:
        print(f"[MAX-ORIGCONS] Error: {e}", flush=True)


def _originador_responde(phone, texto):
    """Si quien escribe es un originador con consulta abierta, se atiende aquí. True si lo atendió."""
    tel10 = _ultimos10(phone)
    c = _cons_activas().get(tel10)
    if not c or not (texto or "").strip():
        return False
    sistema = ("Eres MAX, asistente de Acierta Max. Un asesor inmobiliario (el originador de una propiedad) responde a nuestra "
               "consulta. Extrae lo que dijo. Responde SOLO con JSON válido: {\"disponible\": \"si\"|\"no\"|null, "
               "\"comision\": \"texto\"|null, \"condiciones\": \"texto\"|null, \"horarios\": \"texto\"|null, "
               "\"respuesta\": \"mensaje breve, cordial y profesional para el originador, en español de México\"}. "
               "En \"respuesta\": agradece; si falta algún dato (disponibilidad, comisión, condiciones u horarios), pídelo en una sola "
               "pregunta; si ya están todos, di que el coach lo contactará para confirmar la cita. NUNCA negocies ni aceptes la comisión: "
               "solo tomas nota. Si dice que no está disponible, agradece y despídete.")
    previo = f"Datos ya registrados: disponible={c['DISPONIBLE'] or '?'}, comisión={c['COMISION'] or '?'}, condiciones={c['CONDICIONES'] or '?'}, horarios={c['HORARIOS'] or '?'}."
    j = _claude_json(sistema, f"Propiedad {c['CLAVE']}. {previo}\nEl originador escribió: «{texto.strip()[:1200]}»", max_tokens=400) or {}
    cambios = {}
    for k, col in (("disponible", "DISPONIBLE"), ("comision", "COMISION"), ("condiciones", "CONDICIONES"), ("horarios", "HORARIOS")):
        v = j.get(k)
        if v not in (None, "", "null"):
            cambios[col] = "Sí" if (k == "disponible" and str(v).lower().startswith("s")) else ("No" if k == "disponible" else str(v)[:300])
    completo = all((cambios.get(k) or c.get(k)) for k in ("DISPONIBLE", "COMISION", "HORARIOS"))
    estado = "NO DISPONIBLE" if cambios.get("DISPONIBLE") == "No" else ("RESPONDIDA" if completo else "EN CURSO")
    try:
        sh = _cons_hoja(); fila = c["_fila"]
        for col, v in list(cambios.items()) + [("ESTADO", estado), ("ULTIMA", hora_gdl())]:
            sh.update_cell(fila, CONS_COLS.index(col) + 1, v)
        _CONS["t"] = 0
    except Exception as e:
        print(f"[MAX-ORIGCONS] No se pudo actualizar la consulta: {e}", flush=True)
    if j.get("respuesta"):
        wati_send_text(phone, j["respuesta"])
    d = {k: (cambios.get(k) or c.get(k) or "—") for k in ("DISPONIBLE", "COMISION", "CONDICIONES", "HORARIOS")}
    resumen = (f"🏠 RESPUESTA DEL ORIGINADOR — {c['FOLIO']} · {c['CLAVE']}\n{c['ORIGINADOR']} ({tel10}) escribió: «{texto.strip()[:300]}»\n\n"
               f"• Disponible: {d['DISPONIBLE']}\n• Comisión compartida: {d['COMISION']}\n• Condiciones: {d['CONDICIONES']}\n• Horarios: {d['HORARIOS']}\n"
               f"Cliente: {c['CLIENTE']} ({c['TEL_CLIENTE']})")
    if c.get("TEL_COACH") and c["TEL_COACH"] != _ultimos10(JAVIER_PHONE):
        wati_send_text("521" + c["TEL_COACH"], resumen + "\n\n👉 Confirma la cita con el cliente y el originador.")
    notificar_interno(JAVIER_PHONE, resumen, resumen_para_plantilla=f"Originador de {c['CLAVE']}: disponible {d['DISPONIBLE']}")
    if estado == "NO DISPONIBLE":
        try:
            _marcar_no_disponible([c["CLAVE"]], f"originador {c['ORIGINADOR']}", texto)
            if c.get("TEL_CLIENTE"):
                wati_send_text("521" + c["TEL_CLIENTE"], f"Te aviso que la propiedad {c['CLAVE']} ya no está disponible 🙏 "
                               "Las demás opciones de tu propuesta siguen en pie: dime cuál te gustaría visitar y lo coordinamos.")
        except Exception:
            pass
    print(f"[MAX-ORIGCONS] Respuesta de {tel10} por {c['CLAVE']}: {estado} {cambios}", flush=True)
    return True


def _autoprueba_originador():
    time.sleep(60)
    for c in ("NJ-14A0A", "NJ-F09D"):
        try:
            print(f"[MAX-ORIG] Autoprueba {c}: {_originador_auto(c)}", flush=True)
        except Exception as e:
            print(f"[MAX-ORIG] Autoprueba {c} falló: {e}", flush=True)
threading.Thread(target=_autoprueba_originador, daemon=True).start()


# PLATICA CON MAX (voz y chat) y corrección de la memoria — ver platica.py (19-nov-2026)
try:
    import platica as _platica
    _platica.registrar(app, globals())
except Exception as _e_platica:
    print(f"[MAX-PLATICA] No se pudo cargar el módulo: {_e_platica}", flush=True)

# AGENDA COMPARTIDA BellaVittoria + DÚO 24 (mismo asesor de guardia) — ver agenda_visitas.py (27-nov-2026)
try:
    import agenda_visitas as _agenda_visitas
    _agenda_visitas.registrar(globals())
except Exception as _e_agenda:
    print(f"[MAX-AGENDA] No se pudo cargar el módulo: {_e_agenda}", flush=True)

# BIENVENIDA a coaches con territorio propio (dic-2026: Rocío Ivonne Rivera, Tepic). Se manda UNA vez:
# primero la versión corta (plantilla, porque aún no hay conversación abierta) y, cuando responde, la completa.
MANUAL_COACH_URL = "https://acierta.pro/manual-coach.html"
ALTA_COACH_URL = "https://acierta.pro/coach-alta.html"


def _texto_bienvenida_coach(v):
    nom = v["nombre"].split()[0]
    terr = v.get("territorio") or ""
    return (f"🎉 ¡Bienvenida a la red, {nom}! Soy MAX, el asistente con inteligencia artificial de Acierta Max. "
            f"Desde hoy eres Coach Acierta en {terr}, Nayarit, y atiendes todo {terr}.\n\n"
            "Así vamos a trabajar:\n"
            f"• Todo cliente que busque en {terr} te llega directo a ti, a cualquier hora, con el aviso «NUEVO CLIENTE ASIGNADO»: "
            "datos del cliente, lo que busca, la conversación y su carpeta. Javier recibe copia para estar informado.\n"
            "• Yo atiendo primero al cliente, le mando opciones y te lo entrego calificado. Tú lo contactas pronto (en horario hábil, en menos de una hora) "
            "y lo acompañas a la visita y al cierre.\n"
            "• Si la propiedad es de otra inmobiliaria, le escribo al originador y le pido que te responda directo a ti.\n"
            "• Nuestro estándar: promedio mínimo de 4.5 de 5 estrellas en la calificación de tus clientes.\n\n"
            f"📘 Tu manual de operación: {MANUAL_COACH_URL}\n"
            f"📝 Tu alta como Coach Acierta (datos, convenio y contraseña, unos 10 minutos): {ALTA_COACH_URL}\n\n"
            "Cuando quieras, escríbeme «curso» para empezar tu capacitación o pregúntame lo que necesites. ¡Qué gusto tenerte en el equipo! 🙌")


def _bienvenida_completa(phone):
    """True si este mensaje de la coach se respondió con la bienvenida completa (solo la primera vez)."""
    try:
        if memoria_leer(phone).get("BIENVENIDA_COMPLETA"):
            return False
        v = next((x for x in VENDEDORES if _ultimos10(x["phone"]) == _ultimos10(phone)), None)
        if not v:
            return False
        memoria_guardar(phone, BIENVENIDA_COMPLETA=hora_gdl())
        wati_send_text(phone, _texto_bienvenida_coach(v))
        return True
    except Exception as e:
        print(f"[MAX-BIENVENIDA] {e}", flush=True)
        return False


def _bienvenida_coaches_territorio():
    time.sleep(90)
    for terr, v in COACHES_TERRITORIO.items():
        tel = "521" + _ultimos10(v["phone"])
        try:
            if memoria_leer(tel).get("BIENVENIDA_COACH"):
                continue
            nom = v["nombre"].split()[0]
            ok = notificar_interno(
                tel, _texto_bienvenida_coach(v),
                resumen_para_plantilla=(f"{nom}, soy MAX de Acierta Max 👋 ¡Bienvenida a la red como Coach Acierta en {terr}, Nayarit! "
                                        f"Tu manual de operación: {MANUAL_COACH_URL} · Tu alta: {ALTA_COACH_URL} · "
                                        "Respóndeme este mensaje y te explico cómo te van a llegar tus clientes."),
                template_name="seguimiento_lead")
            if ok:
                memoria_guardar(tel, BIENVENIDA_COACH=hora_gdl())
            notificar_interno(JAVIER_PHONE, f"{'✅' if ok else '⚠️'} Bienvenida de MAX a {v['nombre']} (Coach Acierta en {terr}): "
                              f"{'enviada' if ok else 'NO salió'}. Manual: {MANUAL_COACH_URL}",
                              resumen_para_plantilla=f"Bienvenida a {v['nombre']} ({terr}): {'enviada' if ok else 'no salió'}")
            print(f"[MAX-BIENVENIDA] {v['nombre']} ({terr}) enviada={ok}", flush=True)
        except Exception as e:
            print(f"[MAX-BIENVENIDA] {v['nombre']}: {e}", flush=True)


if os.environ.get("BIENVENIDA_COACHES", "1") != "0":
    threading.Thread(target=_bienvenida_coaches_territorio, daemon=True).start()

# REPARTO TIPO UBER entre coaches (Ubaldo → Leticia → Gloria → Paola → Javier, 30 min cada uno) — cascada_coaches.py
try:
    import cascada_coaches as _cascada
    _cascada.registrar(globals())
except Exception as _e_cascada:
    print(f"[MAX-CASCADA] No se pudo cargar el módulo: {_e_cascada}", flush=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

