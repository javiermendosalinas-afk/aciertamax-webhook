"""Reparto de clientes «tipo Uber» entre los coaches (pedido por Javier, 30-nov-2026).

De 9:00 a 18:00 (todos los días), cada cliente nuevo se le OFRECE a un coach: tiene
CASCADA_MIN minutos (30) para contestar «SÍ». Si lo toma, es suyo: le llegan los datos
del cliente y del originador, y MAX le escribe al originador. Si contesta «NO» o no
contesta a tiempo, pasa al siguiente: Ubaldo → Leticia → Gloria → Paola → Javier.
El coach que va primero ROTA de un cliente al siguiente, para que el reparto sea parejo.

Fuera de 9:00-18:00 el cliente es de Javier y al cliente se le avisa que un coach lo
atiende en horario hábil. Los de alto valor en la ZMG (venta > $3.5 M o renta > $30 mil)
siguen yendo directo a Javier: esos no entran a la cascada (lo decide app.py).

Se conecta desde app.py con  cascada_coaches.registrar(globals()).
"""
import datetime as dt
import json
import os
import re
import threading
import time
import unicodedata

G = {}
HOJA = "Cascada coaches"
COLS = ["FOLIO", "TEL_CLIENTE", "NOMBRE", "DATOS", "ORDEN", "IDX", "COACH_TEL", "VENCE_TS", "ESTATUS",
        "INICIO", "FIN", "HISTORIAL"]
ESPERA_MIN = int(os.environ.get("CASCADA_MIN", "30"))
H_INI = os.environ.get("CASCADA_HORA_INI", "09:00")
H_FIN = os.environ.get("CASCADA_HORA_FIN", "18:00")
ORDEN_NOMBRES = [x.strip() for x in os.environ.get("CASCADA_ORDEN", "Ubaldo,Leticia,Gloria,Paola").split(",") if x.strip()]
_LOCK = threading.RLock()
SI = re.compile(r"^(si|sí|sii+|va|vale|ok|okey|lo tomo|yo lo tomo|lo atiendo|yo lo atiendo|acepto|claro|sale|me lo quedo|yo)\b")
NO = re.compile(r"^(no|paso|no puedo|ahorita no|no gracias)\b")


def registrar(g):
    G.update(g)
    threading.Thread(target=_loop, daemon=True).start()
    print(f"[MAX-CASCADA] Reparto tipo Uber listo ({ESPERA_MIN} min por coach, {H_INI}-{H_FIN}, orden {ORDEN_NOMBRES})", flush=True)


def _norm(s):
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn").strip()


def _ahora():
    return dt.datetime.utcnow() - dt.timedelta(hours=6)       # Guadalajara


def _mins(hhmm):
    h, m = (hhmm.split(":") + ["0"])[:2]
    return int(h) * 60 + int(m)


def en_horario():
    a = _ahora()
    return _mins(H_INI) <= a.hour * 60 + a.minute < _mins(H_FIN)


def _coaches():
    """Coaches de la cascada, en el orden base (Ubaldo, Leticia, Gloria, Paola)."""
    out = []
    for nom in ORDEN_NOMBRES:
        v = next((v for v in G["VENDEDORES"][1:] if _norm(v["nombre"]).startswith(_norm(nom))), None)
        if v:
            out.append({"nombre": v["nombre"], "phone": v["phone"]})
    return out


def _hoja():
    libro, _ = G["_sheets_client"]()
    return G["_get_o_crear_hoja"](libro, HOJA, COLS)


def _filas():
    out = []
    for i, r in enumerate(_hoja().get_all_values()[1:], start=2):
        if r and r[0]:
            d = dict(zip(COLS, r + [""] * (len(COLS) - len(r))))
            d["_fila"] = i
            out.append(d)
    return out


def _upd(fila, **campos):
    sh = _hoja()
    for k, v in campos.items():
        sh.update_cell(fila, COLS.index(k) + 1, str(v))


def _primer_nombre(n):
    return (n or "Cliente").strip().split()[0].title()


def _resumen_cliente(d):
    props = d.get("propiedades") or []
    if props:
        que = "; ".join(f"{p.get('titulo') or 'propiedad'} ({p.get('codigo_eb', '')})" for p in props[:3])
    else:
        que = d.get("busca") or (d.get("perfil_web") or {}).get("resumen", "") or "ver chat"
    op = d.get("operacion") or ""
    return f"{_primer_nombre(d.get('nombre'))}{(' · ' + op) if op else ''} · {que[:220]}"


# --------------------------------------------------------------- inicio
def iniciar(folio, tel_cliente, nombre, propiedades, operacion="", carpeta_url="", busca="", perfil_web=None):
    coaches = _coaches()
    if not coaches:
        return False
    with _LOCK:
        try:
            filas = _filas()
            if any(f["FOLIO"] == folio for f in filas):
                return True
            inicio = len(filas) % len(coaches)                 # rota quién va primero
            orden = coaches[inicio:] + coaches[:inicio]
            datos = {"nombre": nombre, "tel": tel_cliente, "propiedades": propiedades, "operacion": operacion,
                     "carpeta_url": carpeta_url, "busca": busca, "perfil_web": perfil_web}
            _hoja().append_row([folio, G["_ultimos10"](tel_cliente), nombre[:80], json.dumps(datos, ensure_ascii=False)[:45000],
                                json.dumps(orden, ensure_ascii=False), "0", "", "", "OFRECIDO", G["hora_gdl"](), "", ""])
            fila = next(f for f in _filas() if f["FOLIO"] == folio)
        except Exception as e:
            print(f"[MAX-CASCADA] No se pudo iniciar {folio}: {e}", flush=True)
            return False
        _ofrecer(fila)
    return True


def _ofrecer(fila):
    orden = json.loads(fila["ORDEN"])
    idx = int(fila["IDX"] or 0)
    c = orden[idx]
    d = json.loads(fila["DATOS"])
    resumen = _resumen_cliente(d)
    txt = (f"🚕 CLIENTE DISPONIBLE — {fila['FOLIO']}\n\n"
           f"{resumen}\n\n"
           f"¿Lo atiendes tú, {_primer_nombre(c['nombre'])}? Responde *SÍ* en los próximos {ESPERA_MIN} minutos y es tuyo: "
           f"te mando sus datos, los del originador y yo le escribo al originador.\n"
           f"Si no puedes, responde *NO* y pasa al siguiente coach.")
    vence = time.time() + ESPERA_MIN * 60
    _upd(fila["_fila"], COACH_TEL=G["_ultimos10"](c["phone"]), VENCE_TS=f"{vence:.0f}",
         HISTORIAL=(fila.get("HISTORIAL") or "") + f"{G['hora_gdl']()[11:16]} ofrecido a {c['nombre']}; ")
    G["notificar_interno"](c["phone"], txt,
                           resumen_para_plantilla=f"CLIENTE DISPONIBLE {fila['FOLIO']}: {resumen[:200]}. ¿Lo atiendes? Responde SÍ en {ESPERA_MIN} min o NO.",
                           template_name="seguimiento_lead")
    print(f"[MAX-CASCADA] {fila['FOLIO']} ofrecido a {c['nombre']} ({idx + 1}/{len(orden)})", flush=True)


# --------------------------------------------------------------- respuestas
def respuesta_coach(phone, text):
    """True si el mensaje del coach era su respuesta a una oferta abierta."""
    t = _norm(text).strip(" .!¡¿?👍✅")
    es_si, es_no = bool(SI.match(t)) and len(t) <= 40, bool(NO.match(t)) and len(t) <= 40
    if not (es_si or es_no):
        return False
    t10 = G["_ultimos10"](phone)
    with _LOCK:
        try:
            abiertas = [f for f in _filas() if f["ESTATUS"] == "OFRECIDO" and f["COACH_TEL"] == t10]
        except Exception as e:
            print(f"[MAX-CASCADA] No se pudo leer la cascada: {e}", flush=True)
            return False
        if not abiertas:
            return False
        fila = abiertas[-1]
        if es_si:
            _asignar(fila, phone)
        else:
            G["wati_send_text"](phone, f"Entendido 👍 {fila['FOLIO']} pasa al siguiente coach.", copiar=False)
            _siguiente(fila, "dijo que no")
    return True


def _asignar(fila, phone):
    orden = json.loads(fila["ORDEN"])
    c = orden[int(fila["IDX"] or 0)]
    d = json.loads(fila["DATOS"])
    _upd(fila["_fila"], ESTATUS="TOMADO", FIN=G["hora_gdl"](),
         HISTORIAL=(fila.get("HISTORIAL") or "") + f"{G['hora_gdl']()[11:16]} lo tomó {c['nombre']}; ")
    _entregar(fila["FOLIO"], d, c, "")
    mins = ""
    try:
        mins = f" en {max(1, round((time.time() - (float(fila['VENCE_TS']) - ESPERA_MIN * 60)) / 60))} min"
    except Exception:
        pass
    G["notificar_interno"](G["JAVIER_PHONE"], f"✅ {c['nombre']} tomó a {d.get('nombre')} ({fila['FOLIO']}){mins}.",
                           resumen_para_plantilla=f"{c['nombre']} tomó a {d.get('nombre')} ({fila['FOLIO']}){mins}.")
    print(f"[MAX-CASCADA] {fila['FOLIO']} TOMADO por {c['nombre']}", flush=True)


def _siguiente(fila, motivo):
    orden = json.loads(fila["ORDEN"])
    idx = int(fila["IDX"] or 0)
    anterior = orden[idx]
    hist = (fila.get("HISTORIAL") or "") + f"{G['hora_gdl']()[11:16]} {anterior['nombre']} {motivo}; "
    if motivo == "no contestó a tiempo":
        try:
            G["wati_send_text"](anterior["phone"], f"⏱ No alcanzaste a contestar: {fila['FOLIO']} pasó al siguiente coach.", copiar=False)
        except Exception:
            pass
    if idx + 1 < len(orden) and en_horario():
        _upd(fila["_fila"], IDX=idx + 1, HISTORIAL=hist)
        fila = dict(fila, IDX=str(idx + 1), HISTORIAL=hist)
        _ofrecer(fila)
        return
    d = json.loads(fila["DATOS"])
    _upd(fila["_fila"], ESTATUS="JAVIER", FIN=G["hora_gdl"](), COACH_TEL=G["_ultimos10"](G["JAVIER_PHONE"]), HISTORIAL=hist + "a Javier; ")
    etiqueta = ("🔵 NINGÚN COACH LO TOMÓ (" + " → ".join(o["nombre"].split()[0] for o in orden[:idx + 1]) +
                "): queda contigo, JMS.\n")
    _entregar(fila["FOLIO"], d, G["VENDEDORES"][0], etiqueta)
    print(f"[MAX-CASCADA] {fila['FOLIO']} nadie lo tomó: a Javier", flush=True)


def _entregar(folio, d, coach, etiqueta):
    """Deja al coach como dueño del cliente y le manda el aviso completo (con originador)."""
    tel = d.get("tel") or ""
    try:
        G["memoria_guardar"](tel, VENDEDOR_ASIGNADO=coach["nombre"], VENDEDOR_ASIGNADO_PHONE=coach["phone"])
    except Exception:
        pass
    try:
        sh = G["_crm_sheet"]()
        cel = sh.find(folio, in_column=1)
        if cel:
            cols = G["CRM_COLUMNAS"]
            sh.update_cell(cel.row, cols.index("VENDEDOR") + 1, coach["nombre"])
            sh.update_cell(cel.row, cols.index("VENDEDOR_PHONE") + 1, coach["phone"])
    except Exception as e:
        print(f"[MAX-CASCADA] No se pudo actualizar el CRM de {folio}: {e}", flush=True)
    G["crm_notificar_vendedor"](folio, tel, d.get("nombre") or "Cliente", d.get("propiedades") or [], coach,
                                carpeta_url=d.get("carpeta_url") or "", busca=d.get("busca") or "",
                                perfil_web=d.get("perfil_web"), etiqueta=etiqueta)


# --------------------------------------------------------------- vencimientos
def _loop():
    time.sleep(120)
    while True:
        try:
            ahora = time.time()
            with _LOCK:
                for f in _filas():
                    if f["ESTATUS"] == "OFRECIDO" and f["VENCE_TS"] and float(f["VENCE_TS"]) < ahora:
                        _siguiente(f, "no contestó a tiempo")
        except Exception as e:
            print(f"[MAX-CASCADA] Error revisando vencimientos: {e}", flush=True)
        time.sleep(60)
