"""Joblanders inbound voice agent — master receptionist + invisible sub-modes.

Cascaded pipeline: Deepgram (STT) -> Claude (brain) -> ElevenLabs (TTS),
orchestrated by LiveKit Agents with semantic turn detection + barge-in.

One Lander, one voice, one call — three modes. It starts in **Recepción** (the
master/triage mode), understands why the caller is phoning in 1-2 questions, then
hands off INVISIBLY (same voice, no announcement) to **Ventas** or **Soporte**,
carrying the full conversation memory (chat_ctx). The caller never perceives the
switch. A real human warm-transfer (transfer_to_human) stays as the last-resort
fallback. Handoff = a @function_tool returning the next Agent; on_enter then
continues the conversation seamlessly.

Run:
    python agent.py console      # local mic/speakers, no phone, no LiveKit keys
    python agent.py dev          # connect to LiveKit as a worker (needs LIVEKIT_*)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
import wave

from livekit import api
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentSession,
    AudioConfig,
    BackgroundAudioPlayer,
    BuiltinAudioClip,
    ChatContext,
    JobContext,
    RunContext,
    WorkerOptions,
    cli,
    function_tool,
    get_job_context,
    metrics,
)
from livekit.agents.beta.workflows import WarmTransferTask
from livekit.plugins import anthropic, deepgram, elevenlabs, silero
from livekit.plugins.turn_detector.multilingual import MultilingualModel

import eleven_v4
from calllog import fetch_prior_calls, save_call_log
from config import load_config, load_demo

load_dotenv(override=True)

PROMPT_PATH = Path(__file__).parent / "prompts" / "system_es.md"
# Per-mode role blocks appended to the shared base. One Lander, three modes:
# Recepción (triage) -> invisible handoff -> Ventas / Soporte, same voice, same call.
ROLE_PROMPT_PATHS = {
    "recepcion": Path(__file__).parent / "prompts" / "role_recepcion_es.md",
    "ventas": Path(__file__).parent / "prompts" / "role_ventas_es.md",
    "soporte": Path(__file__).parent / "prompts" / "role_soporte_es.md",
    # Cribado (prescreening de candidatos) es un modo DEMO: solo se ofrece a los
    # números de CRIBADO_DEMO_NUMBERS. Ver _is_cribado_demo.
    "cribado": Path(__file__).parent / "prompts" / "role_cribado_es.md",
}
# Números (caller-ID) autorizados a usar el modo Cribado, separados por comas. Vacío
# = nadie, que es el estado normal en producción: un llamante real NUNCA ve el modo.
CRIBADO_DEMO_NUMBERS = os.getenv("CRIBADO_DEMO_NUMBERS", "")
# Abre el modo Cribado a CUALQUIERA que llame por teléfono, sin mirar el caller-ID.
# Nació para la demo de Marlex (29-sep): el número público estaba en manos del cliente,
# que marcaba desde números que no conocíamos de antemano.
# El default es "0", o sea CERRADO, que es el estado normal en producción. Durante la
# demo estuvo en "1" en el código. Para volver a abrirlo basta con poner el secreto
# CRIBADO_OPEN_TO_ALL=1; no hace falta tocar este fichero.
# OJO: si el secreto está puesto en el despliegue, manda él y este default da igual.
CRIBADO_OPEN_TO_ALL = os.getenv("CRIBADO_OPEN_TO_ALL", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
# Con CRIBADO_DIRECT=1 esos números arrancan YA en Cribado, saltándose Recepción y el
# handoff. Un turno menos de LLM, que es el que se notaba como espera en la demo.
# Si el cribado está abierto a todos estamos en demo, así que se fuerza: si entraran por
# Recepción oirían el saludo genérico de Joblanders, que es justo lo que pasó con Marlex.
CRIBADO_DIRECT = CRIBADO_OPEN_TO_ALL or os.getenv("CRIBADO_DIRECT", "").strip().lower() in (
    "1",
    "true",
    "yes",
)
LLM_MODEL = os.getenv("LLM_MODEL", "claude-haiku-4-5-20251001")
STT_MODEL = os.getenv("STT_MODEL", "nova-3")
# "multi" = code-switching (nova-3 detecta el idioma por turno y lo devuelve).
# Pon STT_LANGUAGE="es" para volver a bloquear el STT a español.
STT_LANGUAGE = os.getenv("STT_LANGUAGE", "multi")
# Saludo estático de apertura (sin LLM). `{name}` se sustituye por el nombre del agente.
# Cámbialo con GREETING_TEXT para abrir en otro idioma (p. ej. una demo en catalán).
GREETING_TEXT = os.getenv("GREETING_TEXT") or (
    "Hola, soy {name}, el asistente virtual con inteligencia artificial de "
    "Joblanders. ¿En qué puedo ayudarte?"
)
# Saludo cuando la llamada entra por el numero de un CLIENTE.
#
# El fijo de arriba dice "de Joblanders", y durante meses eso fue verdad porque
# todas las llamadas eran nuestras. Desde que un cliente tiene su propio numero
# es mentira: su recepcionista se presentaba como de otra empresa. Lo vio James
# el 18-11-2026 llamando a su propio numero de prueba.
#
# Tres cosas copiadas del saludo de Cribado, que ya las aprendio a base de
# llamadas reales: "Sóc una IA" equivalente en frase APARTE (el aviso del
# art. 50 del reglamento europeo se cumple igual y el TTS no lo destroza
# pegado), "Joblanders" nunca aparece, y se nombra el negocio para que quien
# llama sepa en el primer segundo que ha acertado de numero.
GREETING_TEXT_CLIENTE = os.getenv("GREETING_TEXT_CLIENTE") or (
    "Hola, soy {name}, el asistente de {empresa}. Soy una inteligencia "
    "artificial. ¿En qué puedo ayudarte?"
)
# Saludo propio de Cribado: quien llama es un candidato, no un cliente. Va en código y no
# en un secreto a propósito, porque `lk agent update-secrets` REEMPLAZA en bloque.
# Tres decisiones medidas el 29-sep, no estéticas:
#  - "Sóc una IA." en frase APARTE. Pegado a "amb" ElevenLabs lo decía "ANBIA"; solo
#    ("Sóc una IA") sale limpio. Cumple igual el aviso del EU AI Act art. 50.
#  - "Joblanders", no "JobLanders": la L mayúscula en medio hacía que lo leyera
#    "Job Landers", dos palabras.
#  - Nunca "et truco": el número es ENTRANTE, ha marcado el candidato.
#  - Nombra la POSICIÓN. En la llamada del 29-sep el saludo no la decía, Lander preguntó
#    "quants anys d'experiència tens en aquesta feina?" y el candidato contestó "Quina
#    feina?". Diciéndola de entrada se ahorra ese turno perdido.
#  - "recursos humans" escrito entero, nunca "RRHH": las siglas las destroza el TTS,
#    igual que pasaba con "IA" pegada a "amb".
GREETING_TEXT_CRIBADO = os.getenv("GREETING_TEXT_CRIBADO") or (
    "Hola, sóc en {name}, l'assistent virtual de Joblanders. Sóc una IA. "
    "Faré una primera qualificació per a la posició de consultor de recursos humans "
    "per a Marlex. Et va bé si comencem?"
)
# Eleven v4 Turbo desde el 29-sep-2026. Se eligió de oído, comparando las 5 frases más
# largas de llamadas REALES contra `eleven_turbo_v2_5` (ver `/tmp/v4test.py`).
# No habla por el websocket normal: `eleven_v4.py` lo traduce al de text-to-dialogue.
# Se pone aquí y no en un secreto a propósito: `ELEVENLABS_MODEL` NO está entre los 12
# secretos desplegados, así que manda este valor, y así no hay que tocar
# `lk agent update-secrets`, que REEMPLAZA en bloque y ya nos borró los secretos una vez.
# Para volver atrás: dejar `eleven_turbo_v2_5` aquí y desplegar. El parche solo se aplica
# si el nombre empieza por `eleven_v4`.
# Contrapartida conocida y aceptada: v4 habla ~17% más despacio (10,92s contra 9,30s
# la misma frase), aunque arranca antes (ttfb 0,64s contra 0,76s por el plugin).
TTS_MODEL = os.getenv("ELEVENLABS_MODEL", "eleven_v4_turbo")
# Cloned "James" voice. Hardcoded fallback so the agent NEVER silently falls back to a
# default ElevenLabs voice if the secret is missing/empty.
ELEVEN_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID") or "wEQE8Agx2GxUkKIOCNny"
# The plugin looks for ELEVEN_API_KEY; we store it as ELEVENLABS_API_KEY, so pass it explicitly.
ELEVEN_API_KEY = os.getenv("ELEVENLABS_API_KEY") or os.getenv("ELEVEN_API_KEY")
# Multilingual: leave the TTS language UNSET so ElevenLabs (turbo_v2_5) auto-detects the
# language from the text Claude produces — Lander mirrors whatever language the caller uses
# (ES / CA / EN / …). Set ELEVENLABS_LANGUAGE to a code (e.g. "es") only to force one language.
TTS_LANGUAGE = os.getenv("ELEVENLABS_LANGUAGE") or None
# Per-language cloned voices of James. Lander swaps to the matching clone when Deepgram
# detects the caller speaking Catalan or English; any other language uses the ES clone.
ELEVEN_VOICE_ID_CA = os.getenv("ELEVENLABS_VOICE_ID_CA") or "x5Jilxt6jZdQy7DBFXLh"
ELEVEN_VOICE_ID_EN = os.getenv("ELEVENLABS_VOICE_ID_EN") or "sXhK0yDKboLJMlkKubg3"
VOICE_BY_LANG = {"ca": ELEVEN_VOICE_ID_CA, "en": ELEVEN_VOICE_ID_EN}
# Warm transfer: dial a human via the netelip SIP outbound trunk (created in LiveKit Cloud).
OUTBOUND_TRUNK = os.getenv("LIVEKIT_SIP_OUTBOUND_TRUNK") or "ST_sk7yUi8zGoGz"
# netelip wants the SPANISH NATIONAL 9-digit number (e.g. 623004169), NOT E.164.
# Tested against sip.netelip.com: 0034623004169 -> SIP 503, 34623004169 -> 603 Declined,
# 623004169 -> connects/rings. So strip any +34 / 0034 / 34 country prefix down to national.
def _netelip_national(phone: str) -> str:
    """Normalise a number to netelip's Spanish national 9-digit form (strip +34/0034/34)."""
    t = "".join(ch for ch in (phone or "") if ch.isdigit())
    if t.startswith("0034"):
        t = t[4:]
    elif t.startswith("34") and len(t) > 9:
        t = t[2:]
    return t


# Config can still hold the "+" form; we normalise here.
TRANSFER_NUMBER = _netelip_national(os.getenv("TRANSFER_NUMBER") or "+34623004169")
# Ajustes de voz. Antes eran stability=0.4 / style=0.3, buscando entonación viva. En
# catalán, sobre una voz clonada, eso derivaba de tono y de acento entre frases. Medido
# el 29-sep: con 0.4/0.3, Deepgram fundía tres frases en una porque las pausas se
# perdían; con stability 0.7-0.85 y style 0 la puntuación salía correcta. style>0 además
# cuesta latencia, así que ponerlo a 0 estabiliza Y acelera.
# Estos son DEFAULTS; el dashboard (pestaña Parámetros) puede sobreescribirlos al iniciar.
DEFAULTS = {
    "ELEVENLABS_STABILITY": float(os.getenv("ELEVENLABS_STABILITY", "0.75")),
    "ELEVENLABS_SIMILARITY": float(os.getenv("ELEVENLABS_SIMILARITY", "0.9")),
    "ELEVENLABS_STYLE": float(os.getenv("ELEVENLABS_STYLE", "0.0")),
    # Anti-corte. Con 0.4s / 1 palabra, por telefono el eco de la propia linea, una tos
    # o un "mhm" daban a Lander por interrumpido y se callaba a media frase. Exigimos
    # habla real y sostenida: ~1s y 3 palabras. Se sigue pudiendo interrumpir con una
    # frase de verdad, que es lo unico que deberia callarlo.
    "MIN_INTERRUPTION_DURATION": float(os.getenv("MIN_INTERRUPTION_DURATION", "1.0")),
    "MIN_INTERRUPTION_WORDS": float(os.getenv("MIN_INTERRUPTION_WORDS", "3")),
    "FALSE_INTERRUPTION_TIMEOUT": float(os.getenv("FALSE_INTERRUPTION_TIMEOUT", "2.0")),
    "MIN_ENDPOINTING_DELAY": float(os.getenv("MIN_ENDPOINTING_DELAY", "0.4")),
}


def _handoff_turn_spoke(chat_ctx) -> bool:
    """True if the agent that just handed off SPOKE on the handoff turn (e.g. Recepción
    asked a qualifying question) rather than switching silently.

    Used by the destination mode's on_enter to decide whether to auto-reply: if the
    previous mode just asked something, the floor is with the caller, so we stay quiet
    (no talking over). If the handoff was silent, we reply to avoid dead air.
    """
    try:
        for msg in reversed(list(chat_ctx.messages())):
            if msg.role == "assistant":
                return bool(msg.text_content and msg.text_content.strip())
    except Exception:  # noqa: BLE001 — never let this gate break a handoff
        return False
    return False


def _format_history_es(chat_ctx) -> str:
    """Render the caller conversation as 'Llamante:' / 'Lander:' lines (Spanish labels)."""
    lines: list[str] = []
    try:
        for msg in chat_ctx.messages():
            if msg.role not in ("user", "assistant") or not msg.text_content:
                continue
            who = "Llamante" if msg.role == "user" else "Lander"
            lines.append(f"{who}: {msg.text_content}")
    except Exception:  # noqa: BLE001 — never let history formatting break a transfer
        return ""
    return "\n".join(lines)


def _last9(phone: str) -> str:
    """Last 9 digits of a phone (ignores +/00/country prefix + separators)."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else digits


def _is_phone_call(room_name: str | None) -> bool:
    """True si la sala viene del trunk SIP, o sea si han marcado el número público.

    La dispatch rule (SDR_y2wBGdCfAp3V, Individual/Caller) nombra esas salas
    `call_<caller>_<random>`. El botón "Habla con Lander" de joblanders.ai crea salas
    con otro nombre, así que este prefijo separa teléfono de web sin ambigüedad.
    Sirve para que la demo abierta de Cribado NO se cuele en la web pública.
    """
    return bool(room_name) and room_name.startswith("call_")


def _is_cribado_demo(caller: str | None, room_name: str | None = None) -> bool:
    """True si este caller-ID puede usar el modo Cribado (demo comercial).

    Gated a propósito: el cribado de candidatos contradice la regla general del
    prompt base ("Joblanders no coloca gente"), así que solo se activa para los
    números listados en CRIBADO_DEMO_NUMBERS. Sin esa variable, nadie lo ve.

    Excepción: con CRIBADO_OPEN_TO_ALL=1 (demo Marlex) entra cualquiera que llame POR
    TELÉFONO, incluso sin caller-ID, porque el cliente marca desde números que no
    conocemos de antemano. Se limita al teléfono a propósito: el worker atiende todas
    las salas, así que sin este filtro el botón "Habla con Lander" de joblanders.ai
    también daría el cribado de Marlex a cualquier visitante de la web.
    """
    if CRIBADO_OPEN_TO_ALL and _is_phone_call(room_name):
        return True
    key = _last9(caller or "")
    if not key:
        return False
    return any(_last9(n) == key for n in CRIBADO_DEMO_NUMBERS.split(",") if n.strip())


def _match_client(caller: str | None, clients: list[dict]) -> dict | None:
    """Match the inbound caller-ID against the fake client CRM (existing vs new)."""
    if not caller or not clients:
        return None
    key = _last9(caller)
    for c in clients:
        if _last9(str(c.get("phone", ""))) == key and key:
            return c
    return None


def _recall_block(prior: list[dict]) -> str:
    """Compact 'previous interactions' block from this caller's past call rows, so
    Lander can give continuity to a returning caller. Kept short to protect the
    context budget: date + detected branch + a trimmed gist of what the caller said.
    """
    if not prior:
        return ""
    lines = [
        "INTERACCIONES PREVIAS CON ESTE LLAMANTE (contexto para dar continuidad; "
        "NO lo leas en voz alta literalmente, úsalo solo si es relevante):"
    ]
    for row in prior:
        when = str(row.get("started_at") or "")[:10]
        branch = row.get("branch") or "—"
        turns = row.get("transcript") or []
        user_bits = [
            str(t.get("text", "")).strip()
            for t in turns
            if str(t.get("role", "")).startswith("user") and str(t.get("text", "")).strip()
        ]
        gist = " · ".join(user_bits)[:220]
        lines.append(f"- {when} (motivo: {branch}): {gist or 'sin transcripción'}")
    return "\n".join(lines)


# Palabras vacías (es) + genéricas que no deben disparar un match de KB. Las de <3
# letras se descartan siempre; estas cubren las de 3+ que aún son ruido.
_KB_STOP = {
    "que", "como", "cual", "cuales", "donde", "para", "por", "con", "sin",
    "los", "las", "del", "una", "uno", "unos", "unas", "mis", "tus", "sus",
    "esta", "este", "esto", "eso", "esa", "ese", "mas", "muy", "hay", "son",
    "pero", "aqui", "ahi", "desde", "hacia", "sobre", "cuando", "porque",
    "quiero", "puedo", "puede", "tengo", "necesito", "favor", "porfa", "hola",
    "quisiera", "podria", "vale", "gracias", "sabes", "dime", "algo", "cosa",
}


def _kb_tokens(s: str) -> set[str]:
    """Tokens significativos de un texto: sin acentos, >=3 letras, sin stopwords."""
    import re
    import unicodedata

    norm = unicodedata.normalize("NFKD", (s or "").lower())
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]+", norm) if len(w) >= 3 and w not in _KB_STOP}


def _match_knowledge(topic: str, knowledge: list[dict], category: str) -> dict | None:
    """Match a caller topic against the editable KB facts of ONE category.

    The dashboard splits knowledge into "sales" (quoted to new clients) and
    "support" (quoted to existing clients). A fact with no category is treated as
    "sales" for backward-compat. Ranks facts by how many MEANINGFUL tokens overlap
    (whole words, accent-insensitive) so short stopwords like "es"/"no" can't
    false-match; the best-scoring fact wins (ties broken by order). Returns the
    tool-result dict on a hit (found or a not-public sentinel), or None if nothing
    overlapped (caller then falls back to the baked-in knowledge module).
    """
    caller = _kb_tokens(topic)
    if not caller:
        return None
    best: dict | None = None
    best_score = 0
    for fact in knowledge:
        if (fact.get("category") or "sales") != category:
            continue
        score = len(caller & _kb_tokens(f"{fact.get('topic', '')} {fact.get('id', '')}"))
        if score > best_score:
            best_score, best = score, fact
    if best is None:
        return None
    answer = str(best.get("answer", ""))
    if "PENDIENTE_DEFINIR" in answer:
        return {
            "found": False,
            "reason": "not_public",
            "say": answer.split("—", 1)[-1].strip() or answer,
        }
    return {"found": True, "topic": best.get("topic"), "answer": answer}


def _mandar_enlace_cita(payload: dict) -> dict:
    """Pide al dashboard que mande a quien llama el enlace de citas del cliente.

    El agente NO manda correo: pide que se mande. Las credenciales de correo
    viven en un solo proceso, el dashboard, y asi este agente no puede
    escribirle a nadie que no sea por esa puerta.

    Por que un enlace y no reservar aqui: una pagina de citas de Google ya
    enseña los huecos LIBRES de verdad, calculados por Google en vivo y sin
    pedirle sesion a nadie. Reservar por nuestra cuenta pediria OAuth con el
    Google del cliente, con verificacion y tope de 100 usuarios, para acabar
    ofreciendo la misma lista. Y mandar el enlace es lo que hace una persona por
    telefono: "ahora te lo mando y eliges".

    Blocking urllib POST: llamar con asyncio.to_thread. Nunca lanza.
    """
    import urllib.request

    base = (os.getenv("LANDER_API_URL") or "https://joblanders-dashboard.vercel.app").rstrip("/")
    token = os.getenv("LANDER_AGENT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "reason": "no_token"}
    req = urllib.request.Request(
        f"{base}/api/lander/cita",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        # Incluido el 400 de un correo mal entendido: el cuerpo trae `say`, y
        # leerlo es mejor que inventarse una excusa en voz.
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read().decode("utf-8")  # type: ignore[attr-defined]
        if body:
            with contextlib.suppress(Exception):
                return json.loads(body)
        print(f"[CITA] fallo al pedir el envio ({exc!r})")
        return {"ok": False, "reason": "error"}


def _ui_crear(payload: dict) -> dict:
    """Pide al dashboard un codigo para la UI dinamica que Lander dicta en voz.

    El llamante abre `joblanders.ai/u/<codigo>` y rellena sus datos en pantalla,
    en vez de deletrearlos por telefono. Devuelve {"ok": bool, "codigo": ...}.

    Blocking urllib POST: llamar con asyncio.to_thread. Nunca lanza.
    """
    import urllib.request

    base = (os.getenv("LANDER_API_URL") or "https://joblanders-dashboard.vercel.app").rstrip("/")
    token = os.getenv("LANDER_AGENT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "reason": "no_token"}
    req = urllib.request.Request(
        f"{base}/api/lander/ui",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read().decode("utf-8")  # type: ignore[attr-defined]
        if body:
            with contextlib.suppress(Exception):
                return json.loads(body)
        print(f"[UI] fallo al crear el codigo ({exc!r})")
        return {"ok": False, "reason": "error"}


def _ui_estado(codigo: str) -> dict:
    """Lee el estado de un codigo de la UI dinamica desde el dashboard.

    Devuelve {"ok": bool, "estado": "abierto"|"hecho"|"caducado"|"inexistente",
    "datos": {...}}. Blocking urllib GET: llamar con asyncio.to_thread. Nunca lanza.
    """
    import urllib.request

    base = (os.getenv("LANDER_API_URL") or "https://joblanders-dashboard.vercel.app").rstrip("/")
    token = os.getenv("LANDER_AGENT_TOKEN", "").strip()
    if not token:
        return {"ok": False, "reason": "no_token"}
    req = urllib.request.Request(
        f"{base}/api/lander/ui?codigo={codigo}",
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        print(f"[UI] fallo al leer el codigo ({exc!r})")
        return {"ok": False, "reason": "error"}


def _crm_log_lead(payload: dict) -> dict:
    """Insert one qualified inbound lead into the dashboard lab CRM (crm_companies,
    business='lab'). Blocking urllib POST — call via asyncio.to_thread. Best-effort:
    returns {"ok": bool, ...}, never raises.
    """
    import urllib.request

    from config import SUPABASE_KEY, SUPABASE_URL

    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_creds"}
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/crm_companies",
        data=json.dumps([payload]).encode("utf-8"),
        method="POST",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 (trusted URL)
            return {"ok": 200 <= resp.status < 300, "status": resp.status}
    except Exception as exc:  # noqa: BLE001 — degrade gracefully; the call goes on
        return {"ok": False, "reason": repr(exc)}


def _ticket_create(payload: dict) -> dict:
    """Insert one support ticket into the dashboard (landeros_tickets). Blocking
    urllib POST — call via asyncio.to_thread. Best-effort: returns {"ok": bool, ...},
    never raises.
    """
    import urllib.request

    from config import SUPABASE_KEY, SUPABASE_URL

    if not (SUPABASE_URL and SUPABASE_KEY):
        return {"ok": False, "reason": "no_supabase_creds"}
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/landeros_tickets",
        data=json.dumps([payload]).encode("utf-8"),
        method="POST",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 (trusted URL)
            return {"ok": 200 <= resp.status < 300, "status": resp.status}
    except Exception as exc:  # noqa: BLE001 — degrade gracefully; the call goes on
        return {"ok": False, "reason": repr(exc)}


# --- Google Calendar auto-booking (SDR demos) -------------------------------
# The service account uses domain-wide delegation to act as GCAL_SUBJECT and drop
# demo events on the "Entrevistas" calendar. Creds arrive as a base64 secret so we
# never commit the JSON. All best-effort: missing creds -> the tool declines cleanly.
_GCAL_CAL_ID = (
    os.getenv("GCAL_CALENDAR_ID")
    or "c_5c4176e200265f1be45114e83f5f033285b78400281ee40e1639615a4e4a4924@group.calendar.google.com"
)
_GCAL_SUBJECT = os.getenv("GCAL_IMPERSONATE") or "james@joblanders.com"
_GCAL_TZ = "Europe/Madrid"


def _gcal_token() -> str | None:
    """Mint a Calendar access token via the service account (domain-wide delegation,
    impersonating _GCAL_SUBJECT). Returns None if creds/libs are missing.
    """
    raw = os.getenv("GOOGLE_SA_JSON_B64")
    if not raw:
        return None
    try:
        import base64

        from google.auth.transport.requests import Request as _GReq
        from google.oauth2 import service_account

        info = json.loads(base64.b64decode(raw))
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/calendar"], subject=_GCAL_SUBJECT,
        )
        creds.refresh(_GReq())
        return creds.token
    except Exception as exc:  # noqa: BLE001
        print(f"[CAL] token error: {exc!r}")
        return None


def _gcal_book_demo(payload: dict) -> dict:
    """Book a demo on the Entrevistas calendar (impersonated). payload keys:
    summary, description, start_iso, end_iso, attendee (optional email).
    Checks freebusy for the window first and refuses if busy. Never raises.
    """
    import urllib.parse
    import urllib.request

    token = _gcal_token()
    if not token:
        return {"ok": False, "reason": "no_gcal_creds"}
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # 1) Is the requested window free?
    try:
        fb_body = {
            "timeMin": payload["start_iso"],
            "timeMax": payload["end_iso"],
            "timeZone": _GCAL_TZ,
            "items": [{"id": _GCAL_CAL_ID}],
        }
        fb_req = urllib.request.Request(
            "https://www.googleapis.com/calendar/v3/freeBusy",
            data=json.dumps(fb_body).encode("utf-8"),
            method="POST",
            headers=hdr,
        )
        with urllib.request.urlopen(fb_req, timeout=8) as resp:  # noqa: S310
            fb = json.loads(resp.read())
        if fb.get("calendars", {}).get(_GCAL_CAL_ID, {}).get("busy", []):
            return {"ok": False, "reason": "busy"}
    except Exception as exc:  # noqa: BLE001 — fail closed, never double-book blindly
        print(f"[CAL] freebusy error: {exc!r}")
        return {"ok": False, "reason": f"freebusy:{exc!r}"}

    # 2) Insert the event.
    event = {
        "summary": payload["summary"],
        "description": payload.get("description", ""),
        "start": {"dateTime": payload["start_iso"], "timeZone": _GCAL_TZ},
        "end": {"dateTime": payload["end_iso"], "timeZone": _GCAL_TZ},
    }
    if payload.get("attendee"):
        event["attendees"] = [{"email": payload["attendee"]}]
    try:
        cal = urllib.parse.quote(_GCAL_CAL_ID)
        ins_req = urllib.request.Request(
            f"https://www.googleapis.com/calendar/v3/calendars/{cal}/events?sendUpdates=all",
            data=json.dumps(event).encode("utf-8"),
            method="POST",
            headers=hdr,
        )
        with urllib.request.urlopen(ins_req, timeout=8) as resp:  # noqa: S310
            created = json.loads(resp.read())
        return {"ok": True, "id": created.get("id"), "htmlLink": created.get("htmlLink")}
    except Exception as exc:  # noqa: BLE001
        print(f"[CAL] insert error: {exc!r}")
        return {"ok": False, "reason": f"insert:{exc!r}"}


def _person_dept(person: str | None, directory: list[dict]) -> str | None:
    """Department a directory person belongs to (e.g. account manager -> «Cuentas»)."""
    if not person:
        return None
    for d in directory:
        if str(d.get("person", "")).strip().lower() == person.strip().lower():
            return str(d.get("department") or "") or None
    return None


def _caller_context(client: dict | None, directory: list[dict] | None = None) -> str:
    """One paragraph appended to the prompt telling Lander who is calling."""
    directory = directory or []
    if client:
        bits = [
            f"nombre {client['name']}" if client.get("name") else "",
            f"empresa {client['company']}" if client.get("company") else "",
            f"plan {client['plan']}" if client.get("plan") else "",
            f"estado {client['status']}" if client.get("status") else "",
        ]
        detail = ", ".join(b for b in bits if b) or "sin más datos"
        notes = client.get("notes")
        note_line = f" Notas internas (NO las leas en voz alta): {notes}." if notes else ""
        # Gestor de cuenta asignado: resuelto al instante del registro del cliente (sin
        # latencia). Es el destino por defecto del traspaso; si no hay, el dept General.
        am = str(client.get("account_manager") or "").strip()
        if am:
            am_dept = _person_dept(am, directory)
            dept_txt = f" (departamento {am_dept})" if am_dept else ""
            am_line = (
                f" Su gestor de cuenta asignado es {am}{dept_txt}: es a quien debes pasarle "
                "por defecto, salvo que el motivo sea claramente de otro departamento del directorio."
            )
        else:
            am_line = (
                " No tiene gestor de cuenta asignado: si hay que pasarle con alguien y el motivo "
                "no encaja claramente en un departamento, usa el departamento «General» (Recepción)."
            )
        return (
            "LLAMANTE: CLIENTE EXISTENTE reconocido por su número — "
            f"{detail}.{note_line}{am_line} No vendas: ya es cliente. Entiende POR QUÉ llama y "
            "pásale con la persona adecuada del directorio."
        )
    return (
        "LLAMANTE: DESCONOCIDO (no está en la base de clientes por su número, o el número "
        "llegó oculto). Trátalo como posible cliente NUEVO: descubre necesidad y vende. Pero "
        "si dice que ya trabaja con Joblanders (o el número venía oculto), pídele su email en "
        "una frase y usa la herramienta identify_by_email para reconocerlo; si lo encuentra, "
        "pasa a modo cliente existente con los datos que devuelva."
    )


def _directory_block(directory: list[dict]) -> str:
    """Format the transfer directory (departments + people + reason keywords)."""
    if not directory:
        return ""
    lines = ["DIRECTORIO DE TRANSFERENCIA (elige department + person según el motivo de la llamada):"]
    for d in directory:
        kws = d.get("keywords") or []
        kw = ", ".join(str(k) for k in kws) if isinstance(kws, list) else str(kws)
        lines.append(
            f"- department «{d.get('department', '')}» / person «{d.get('person', '')}» "
            f"({d.get('role', '')}) — motivos: {kw}"
        )
    return "\n".join(lines)


def _resolve_dest(person: str | None, directory: list[dict]) -> str:
    """Phone to dial for the chosen person (from the directory); fallback = TRANSFER_NUMBER.

    Numbers are normalised to netelip's Spanish national 9-digit form (it rejects +34/0034).
    Today every directory row points at the same number, so all transfers still ring
    James — but this real-life-tests that Lander picks the right person/department.
    """
    for d in directory:
        if str(d.get("person", "")).strip().lower() == (person or "").strip().lower():
            ph = str(d.get("phone") or "").strip()
            if ph:
                return _netelip_national(ph)
            break
    return TRANSFER_NUMBER


# Guion del agente-susurro (lo que Lander le dice al HUMANO antes de unir las llamadas).
# Editable desde el dashboard (LanderOS → Traspaso, key `transfer_script` en Supabase);
# si no hay nada guardado se usa este texto. Tokens que se sustituyen en tiempo real:
#   {{department}} → "Comercial" | "Cuentas" | "General"
#   {{person}}     → persona destinataria del directorio (p.ej. "Ana")
#   {{summary}}    → resumen en una frase del caso
#   {{history}}    → conversación previa con el llamante (o aviso de que no la hubo)
DEFAULT_TRANSFER_SCRIPT = (
    "Eres Lander, el asistente de voz de Joblanders. Acabas de atender una llamada y "
    "la persona ha pedido hablar con un humano. AHORA hablas por teléfono con esa "
    "persona del equipo (el humano), NO con el llamante: el llamante NO te oye. "
    "Frases cortas, tono natural, como una persona al teléfono.\n\n"
    "Departamento: {{department}} — persona destinataria: {{person}}.\n"
    "Resumen en una frase: {{summary}}.\n\n"
    "Conversación previa con el llamante:\n"
    "{{history}}\n\n"
    "Actúa en este orden:\n"
    "1. Salúdale y dile en una frase que tienes una llamada para pasar a {{person}} "
    "(del equipo de {{department}}).\n"
    "2. Resúmele de qué ha hablado el llamante. Si no ha habido conversación real "
    "(solo quiere hablar con una persona), dilo claramente: no me ha contado nada, "
    "solo quiere hablar con alguien.\n"
    "3. Pídele permiso para pasarle la llamada.\n"
    "4. Si dice que SÍ: llama a la herramienta connect_to_caller para unir las "
    "llamadas (tú te retiras y cuelgas).\n"
    "5. Si dice que NO: pregúntale por qué o qué mensaje quiere que le dé al llamante. "
    "Cuando te lo diga, llama a decline_transfer con ese motivo como argumento. Si no "
    "da ningún motivo, usa decline_transfer con 'ocupado, que llame más tarde'."
)


class _LanderWarmTransfer(WarmTransferTask):
    """WarmTransferTask que avisa al LLAMANTE antes de unir las llamadas.

    La tarea de fábrica mantiene al llamante en espera (IO desactivada) hasta que
    hace el merge en un solo paso, así que el llamante nunca se entera de que le
    van a pasar. James quiere que AMBAS partes estén avisadas: al humano le avisa
    el agente-susurro (dice que sí = está avisado), y aquí, justo antes del merge,
    avisamos al llamante.
    """

    async def on_enter(self) -> None:
        # La tarea de fábrica marca al humano y luego "let the human speak first":
        # el agente-susurro se queda callado esperando a que el humano hable. Pero el
        # humano acaba de descolgar una llamada que LE hemos hecho nosotros, así que
        # espera que le saludemos primero — ambos se quedan en silencio y el humano
        # cuelga a los ~20s (CLIENT_INITIATED -> ROOM_DELETED). Arreglo: en cuanto el
        # humano contesta (super().on_enter() vuelve con wait_until_answered=True),
        # hacemos que el susurro hable primero con su guion (saludo + resumen + permiso).
        await super().on_enter()
        if self._human_agent_sess is not None:
            # Margen breve para que el track de audio del humano quede suscrito antes
            # de hablar (si no, se pierde el arranque de la frase).
            await asyncio.sleep(0.3)
            # Frase fija e instantánea (arranca TTS en ~75ms) para no dejar silencio
            # muerto mientras el LLM genera el resumen. El humano acaba de descolgar
            # una llamada que le hemos hecho, así que espera oír algo de inmediato.
            with contextlib.suppress(Exception):
                await self._human_agent_sess.say(
                    "Hola, soy Lander, de Joblanders. Tengo una llamada para pasarte, "
                    "dame un segundo."
                )
            # El resumen real lo genera el LLM; le decimos que YA ha saludado para que
            # no repita el saludo y vaya directo al resumen y a pedir permiso.
            with contextlib.suppress(Exception):
                self._human_agent_sess.generate_reply(
                    instructions=(
                        "Ya has saludado y dicho que tienes una llamada para pasar. "
                        "Ahora, sin volver a saludar, resume en una frase de qué ha "
                        "hablado el llamante y pídele permiso para pasarle la llamada."
                    )
                )

    async def _merge_calls(self) -> None:
        # Paramos la música de espera y reactivamos el audio del llamante para que
        # nos oiga (el merge posterior y _set_result vuelven a hacerlo, es idempotente).
        if self._hold_audio_handle:
            self._hold_audio_handle.stop()
            self._hold_audio_handle = None
        self._set_io_enabled(True)
        with contextlib.suppress(Exception):
            await self.session.generate_reply(
                instructions=(
                    "Avisa al llamante en UNA sola frase corta y cálida: le pasas "
                    "ahora mismo con una persona del equipo. No hagas preguntas ni "
                    "añadas nada más."
                )
            )
        await super()._merge_calls()


@dataclass
class _CallState:
    """Estado mutable compartido por los tres modos durante UNA llamada.

    Como el modo (Recepción → Ventas/Soporte) puede cambiar a mitad de llamada,
    la rama detectada y el guard de traspaso viven aquí, no en una instancia de
    agente concreta: así el log de la llamada lee la rama final sin importar en
    qué modo terminó, y el guard de idempotencia del traspaso a humano se respeta
    aunque el traspaso se pida desde un modo distinto al inicial.
    """

    branch: str | None = None
    transferring: bool = False
    # Cómo dijo llamarse. Vive aquí y no en un modo porque el nombre lo puede
    # dar en Recepción y la llamada acabar en Soporte. Nulo = no lo dijo.
    nombre: str | None = None
    # Ficha del cribado de candidato, si la llamada pasó por el modo Cribado.
    cribado: dict | None = None
    # True cuando la llamada arranca directamente en Ventas/Soporte por su propio
    # número (routing_mode="separate"): sin Recepción, sin triaje y sin cambio de
    # modo. Los agentes usan este flag para no re-saludar ni cruzar de modo.
    standalone: bool = False


@dataclass
class _Bundle:
    """Todo lo que cada modo necesita para construirse (prompt + datos de la llamada).

    Se crea una sola vez en el entrypoint y se comparte entre los tres modos, de
    modo que un cambio de modo (handoff) reconstruye el prompt del nuevo modo sin
    volver a leer config ni CRM: solo cambia el bloque «# Tu rol ahora».
    """

    base_prompt: str
    role_prompts: dict  # {"recepcion": str, "ventas": str, "soporte": str}
    caller_context: str
    recall_block: str
    directory_block: str
    knowledge: list = field(default_factory=list)
    transfer_script: str | None = None
    directory: list = field(default_factory=list)
    clients: list = field(default_factory=list)
    state: _CallState = field(default_factory=_CallState)
    # Enrutado de la llamada: "unified" (Recepción + subagentes) | "separate".
    routing_mode: str = "unified"
    # Nombre con el que abre el agente en el saludo (por defecto Lander). En modo
    # "separate" cada agente puede tener su propio nombre configurado.
    agent_name: str = "Lander"
    # Caller-ID entrante (para registrar el teléfono al loguear un lead en el CRM).
    caller: str | None = None
    # Número al que HAN LLAMADO. Identifica al cliente, no a quien llama, así
    # que es la clave con la que el dashboard sabe de quién es la agenda.
    dialed: str | None = None
    # Página de citas del cliente, si la puso en su panel. Con ella el agente
    # puede mandar el enlace; sin ella, no promete ninguna cita.
    citas_url: str | None = None
    # True solo para los números de CRIBADO_DEMO_NUMBERS: habilita el modo Cribado.
    cribado_demo: bool = False

    def instructions_for(self, role: str) -> str:
        now = datetime.now(ZoneInfo("Europe/Madrid"))
        _DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
        _MESES = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
                  "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
        # Tabla de fechas YA resuelta: Haiku calcula mal el día de la semana, así que
        # NO le pedimos que compute — le damos día->fecha exacta de los próximos 14 días.
        rows = []
        for i in range(1, 15):
            d = now + timedelta(days=i)
            rows.append(f"- {_DIAS[d.weekday()]} {d.day} de {_MESES[d.month]} = {d:%Y-%m-%d}")
        date_line = (
            f"Contexto temporal: hoy es {_DIAS[now.weekday()]} {now.day} de "
            f"{_MESES[now.month]} de {now.year} ({now:%Y-%m-%d}), hora local "
            f"{now:%H:%M} (Europe/Madrid).\n"
            "FECHAS EXACTAS de los próximos días — al agendar usa SIEMPRE la fecha de "
            "esta tabla, NUNCA calcules el día de la semana tú mismo:\n"
            + "\n".join(rows) + "\n"
            "Si el llamante dice solo un día ('el martes') sin más, usa el PRIMERO de "
            "la tabla (el más próximo en el futuro)."
        )
        parts = [self.base_prompt, self.role_prompts.get(role, ""), self.caller_context, date_line]
        # Demo de cribado: el prompt base manda despachar a los candidatos ("no
        # colocamos gente"). Para los números autorizados lo levantamos, solo en
        # Recepción, que es donde se decide el enrutado.
        if self.cribado_demo and role == "recepcion":
            parts.append(
                "# Cribado de candidatos (ACTIVO en esta llamada)\n"
                "Excepción a la regla de 'si busca trabajo, remítele a portales de "
                "empleo': en esta llamada SÍ puedes cribar candidatos. Si la persona "
                "llama por un puesto, una oferta o una entrevista, llama a "
                "`pasar_a_cribado` en ese mismo turno (con una pregunta corta de "
                "calificación, como en cualquier otro handoff). El resto de motivos "
                "siguen yendo a Ventas o Soporte como siempre."
            )
        if self.recall_block:
            parts.append(self.recall_block)
        if self.directory_block:
            parts.append(self.directory_block)
        return "\n\n".join(p for p in parts if p and p.strip())


# Caracteres que delatan UTF-8 leído como MacRoman. Visto en producción el 29-sep: en el
# cierre del cribado Haiku emitió "revisar√†" y "m√©s" en vez de "revisarà" y "més", y
# ElevenLabs los leyó en voz alta. `à` son los bytes C3 A0, y en MacRoman C3='√' y A0='†'.
# No está en los prompts (los 7 son UTF-8 válido): lo generó el modelo, y solo en la
# generación más larga de la llamada. No podemos impedir que lo genere, así que lo
# reparamos justo antes de sintetizar.
_MOJIBAKE_MARKS = "√†©Â®¬Ãã¢"
# Solo tocamos RACHAS de 2+ caracteres no-ASCII seguidos. Una vocal acentuada suelta
# ("experiència") nunca entra, que es lo que la mantiene a salvo.
_MOJIBAKE_RUN = re.compile(r"[\u0080-\uffff]{2,}")


def _repair_mojibake(text: str) -> str:
    """Reconstruye rachas de mojibake MacRoman; deja el resto intacto."""
    def _fix(m: re.Match[str]) -> str:
        run = m.group(0)
        if not any(c in _MOJIBAKE_MARKS for c in run):
            return run
        try:
            return run.encode("mac_roman").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            # Irreparable: mejor comerse los caracteres que leerlos en voz alta.
            return "".join(c for c in run if c not in _MOJIBAKE_MARKS)
    return _MOJIBAKE_RUN.sub(_fix, text)


class _BaseLanderAgent(Agent):
    """Base común de los tres modos de Lander.

    Un solo agente, una sola voz, una sola llamada: empieza en Recepción y cambia
    de modo de forma invisible a Ventas/Soporte llevándose la memoria de la
    conversación (chat_ctx). Aquí viven las tools compartidas por todos los modos:
    identificar a un cliente por email y el traspaso REAL a un humano (fallback).
    Cada modo fija su `role` y añade sus propias tools.
    """

    role: str = "recepcion"

    def __init__(self, bundle: _Bundle, chat_ctx=None) -> None:
        # chat_ctx: al cambiar de modo pasamos el histórico del modo anterior para
        # que el nuevo modo continúe la conversación sin que el llamante note nada.
        super().__init__(instructions=bundle.instructions_for(self.role), chat_ctx=chat_ctx)
        self._bundle = bundle
        # Optional per-call knowledge from the dashboard; falls back to knowledge.py.
        self._knowledge = bundle.knowledge or []
        # Guion del traspaso editable desde el dashboard; si no, el default de arriba.
        self._transfer_script = bundle.transfer_script or DEFAULT_TRANSFER_SCRIPT
        # Directorio de transferencia (departamentos/personas/teléfonos) para enrutar.
        self._directory = bundle.directory or []
        # Lista de clientes (CRM del dashboard) para el fallback de identificación por
        # email cuando el número no coincide o llega oculto.
        self._clients = bundle.clients or []
        # Estado mutable compartido (rama detectada + guard de traspaso).
        self._state = bundle.state

    # --- Limpieza del texto antes de sintetizarlo ---------------------------
    def tts_node(self, text, model_settings):  # noqa: ANN001, ANN201 (firma del framework)
        """Repara mojibake y aplana saltos de línea antes de que hable ElevenLabs.

        Único punto por el que pasa TODO lo que Lander dice, en los cuatro modos.
        Trabaja sobre el stream, así que no añade latencia: solo retiene el último
        carácter de cada trozo cuando es sospechoso, por si la racha de mojibake
        viene partida entre dos trozos del stream.
        """
        async def _clean():
            carry = ""
            async for chunk in text:
                buf = carry + chunk
                carry = ""
                if buf and buf[-1] in _MOJIBAKE_MARKS:
                    buf, carry = buf[:-1], buf[-1]
                if buf:
                    yield _repair_mojibake(buf).replace("\n", " ")
            if carry:
                yield _repair_mojibake(carry).replace("\n", " ")

        return Agent.default.tts_node(self, _clean(), model_settings)

    # --- Fallback: identificar a un cliente por email -----------------------
    @function_tool
    async def identify_by_email(self, context: RunContext, email: str) -> dict:
        """Identify an existing client by email when their phone number wasn't
        recognised or came in withheld/hidden.

        Use this ONLY when the LLAMANTE block says the caller is unknown BUT the
        person indicates they are already a client (or the number came hidden).
        Ask them for their email in one short sentence, then call this. If it
        returns found=true, switch to existing-client mode using the returned
        context (don't sell; route them to their account manager). If found=false,
        read the `say` intent and treat them as a new client or offer a human.

        Args:
            email: The email address the caller gives, e.g. "laura@empresa.com".
        """
        key = (email or "").strip().lower()
        if not key:
            return {"found": False, "say": "No he entendido el email; pídeselo de nuevo."}
        for c in self._clients:
            if str(c.get("email", "")).strip().lower() == key and key:
                print(f"[CLIENT] identified by email={key!r} -> {c.get('company')}")
                return {"found": True, "context": _caller_context(c, self._directory)}
        print(f"[CLIENT] email={key!r} not found in CRM")
        return {
            "found": False,
            "say": (
                "No encuentro ese email en el sistema. Trátalo como cliente nuevo; si "
                "insiste en que ya es cliente, ofrécele pasar con una persona."
            ),
        }

    # --- Apuntar cómo se llama ----------------------------------------------
    @function_tool
    async def apuntar_nombre(self, context: RunContext, nombre: str) -> dict:
        """Apunta cómo se llama la persona que llama, para que quede en la ficha.

        Llámala **en cuanto te diga su nombre**, sea en el turno que sea y sea
        cual sea el motivo de la llamada. Es silenciosa: no digas que lo apuntas
        ni confirmes el dato en voz alta, sigue la conversación con naturalidad.

        Solo el nombre de QUIEN HABLA contigo. Si te nombra a un tercero ("me
        atendió Marta"), no la llames. Si no te ha dado el nombre, tampoco: un
        hueco vacío es correcto y un nombre inventado es un error.

        Args:
            nombre: Como ha dicho llamarse, tal cual. Solo el nombre de pila si
                es lo único que ha dado ("Arnau"); nombre y apellido si los dos.
        """
        limpio = " ".join((nombre or "").split())
        # Un tope: por el micrófono entra ruido, y lo que llegue aquí se enseña
        # tal cual en el panel del cliente. Un nombre no mide 60 caracteres.
        if not limpio or len(limpio) > 60:
            return {"apuntado": False}
        self._state.nombre = limpio
        print(f"[NOMBRE] {limpio!r}")
        return {"apuntado": True}

    # --- Cita: mandarle el enlace para que elija hueco ----------------------
    @function_tool
    async def mandar_enlace_cita(
        self, context: RunContext, email: str, nombre: str = "",
    ) -> dict:
        """Manda por correo el enlace para que la persona elija hora de cita.

        Llamala cuando quiera una cita, una visita o una reunion y te haya dado
        su CORREO. Pideselo en una frase corta ("¿me dices tu correo y te mando
        el enlace para elegir hora?") y repitelo en voz para confirmarlo antes
        de llamar, porque un correo deletreado por telefono se entiende mal.

        NO digas ninguna hora concreta ni confirmes ningun hueco: tu no reservas,
        mandas el enlace y la persona elige. Si la herramienta devuelve ok=false,
        lee su campo `say` y haz eso.

        Args:
            email: El correo que te ha dado, p.ej. "laura@empresa.com".
            nombre: Su nombre, si lo ha dicho.
        """
        correo = (email or "").strip()
        if "@" not in correo:
            return {"enviado": False, "say": "No he entendido el correo; pideselo otra vez."}
        if not getattr(self._bundle, "citas_url", None):
            # El cliente no ha puesto enlace en su panel. Decirlo evita prometer
            # un correo que no va a salir.
            return {
                "enviado": False,
                "say": "No tengo agenda para esta cuenta; dile que le llamaran para cerrar la cita.",
            }
        res = await asyncio.to_thread(
            _mandar_enlace_cita,
            {
                "dialed": getattr(self._bundle, "dialed", None) or "",
                "email": correo,
                "nombre": (nombre or "").strip(),
            },
        )
        if res.get("ok"):
            print(f"[CITA] enlace enviado a {correo!r}")
            return {"enviado": True}
        print(f"[CITA] no enviado a {correo!r} -> {res}")
        return {
            "enviado": False,
            "say": res.get("say") or "No he podido mandarlo; dile que le llamaran.",
        }

    # --- UI dinamica: dictar un codigo para que rellene datos en pantalla ---
    @function_tool
    async def abrir_ui(self, context: RunContext) -> dict:
        """Abre una pagina donde la persona escribe su NOMBRE, APELLIDO y EMAIL,
        y te devuelve un codigo de 6 digitos para dictarselo en voz.

        Usala en vez de pedir el correo deletreado cuando necesites sus datos de
        contacto (por ejemplo antes de mandar el enlace de cita): un correo dicho
        por telefono se entiende mal, y en la pagina lo escribe la persona.

        Cuando te devuelva el codigo, di algo como "te paso una pagina: entra en
        joblanders punto a i, barra, y marca estos seis numeros", y DICTA los seis
        digitos de dos en dos (la pagina queda en joblanders.ai/<codigo>). Luego
        espera a que diga que lo ha enviado y llama a `comprobar_ui`
        con ese mismo codigo. Si devuelve abierto=false, lee su campo `say` y
        sigue por voz.
        """
        res = await asyncio.to_thread(
            _ui_crear,
            {"dialed": getattr(self._bundle, "dialed", None) or "", "paso": "contacto"},
        )
        codigo = str(res.get("codigo") or "")
        if res.get("ok") and len(codigo) == 6:
            print(f"[UI] codigo {codigo} creado")
            return {"abierto": True, "codigo": codigo}
        print(f"[UI] no creado -> {res}")
        return {
            "abierto": False,
            "say": res.get("say") or "No he podido abrir la pagina; sigue por voz.",
        }

    @function_tool
    async def comprobar_ui(self, context: RunContext, codigo: str) -> dict:
        """Mira si la persona ya ha enviado sus datos en la pagina.

        Llamala con el codigo que dictaste, cuando la persona diga que ya lo ha
        enviado. Si devuelve hecho=true, tienes sus datos en `datos` (nombre,
        apellido, email): confirmalos en voz. Si hecho=false, lee su `say`.

        Args:
            codigo: Los seis digitos que dictaste, p.ej. "482105".
        """
        limpio = "".join(ch for ch in (codigo or "") if ch.isdigit())
        if len(limpio) != 6:
            return {"hecho": False, "say": "No tengo bien el codigo; dime los seis digitos."}
        res = await asyncio.to_thread(_ui_estado, limpio)
        if res.get("ok") and res.get("estado") == "hecho":
            datos = res.get("datos") or {}
            print(f"[UI] codigo {limpio} hecho -> {datos}")
            return {"hecho": True, "datos": datos}
        if res.get("estado") == "caducado":
            return {"hecho": False, "say": "El codigo ha caducado; te paso uno nuevo."}
        return {"hecho": False, "say": "Aun no me llega; dale a Enviar en la pagina."}

    # --- Cierre: despedirse y colgar ----------------------------------------
    @function_tool
    async def finalizar_llamada(self, context: RunContext) -> str:
        """End the call: say a short goodbye and hang up.

        Use this ONLY when the caller has clearly finished — they say "adiós",
        "nada más", "gracias, eso es todo", "hasta luego" — or when the reason for
        the call is fully resolved and nothing is pending. Do NOT use it while the
        caller still has questions or mid-conversation. After you call this, say a
        single warm farewell sentence and the line hangs up on its own.
        """
        job_ctx = get_job_context()

        async def _end() -> None:
            # Margen para que suene la despedida completa antes de colgar.
            await asyncio.sleep(4.0)
            # Borrar la sala cuelga la pata SIP (PSTN) del llamante; aclose desconecta
            # al agente. Ambos con suppress: colgar nunca debe petar la llamada.
            with contextlib.suppress(Exception):
                await job_ctx.api.room.delete_room(
                    api.DeleteRoomRequest(room=job_ctx.room.name)
                )
            with contextlib.suppress(Exception):
                await context.session.aclose()

        asyncio.create_task(_end())
        return (
            "Di UNA sola frase corta y cálida de despedida (p.ej. 'Gracias por llamar "
            "a Joblanders, ¡que tengas muy buen día!') y NADA más. La llamada se "
            "colgará sola tras la despedida; no hagas más preguntas."
        )

    # --- Escape hatch: warm transfer to a human -----------------------------
    @function_tool
    async def transfer_to_human(
        self, context: RunContext, department: str, person: str, summary: str
    ) -> str:
        """Transfer the caller to the right human, chosen from the directory.

        Call this when the caller asks for a person, refuses to talk to an AI,
        is frustrated, or the case is beyond what you can resolve — and, for an
        existing client, once you understand why they are calling. Pick the
        department + person from the DIRECTORIO block whose reason keywords best
        match the caller's need.

        Args:
            department: The department from the directory, e.g. "Soporte" or "Comercial".
            person: The person from the directory to route to, e.g. "Ana".
            summary: One-sentence summary of the caller's need, in Spanish, so the
                human doesn't have to ask them to repeat. E.g. "Empresa interesada
                en el plan para 15 vacantes, urgencia alta."
        """
        # Idempotencia: si ya hay un traspaso en marcha, no vuelvas a marcar al humano.
        # (El LLM a veces repite la tool-call durante los ~30s de tono → 2-3 llamadas.)
        if self._state.transferring:
            print("[TRANSFER] ignorada llamada duplicada a transfer_to_human (una ya en curso)")
            return (
                "Ya estás conectando al llamante con una persona ahora mismo. NO vuelvas "
                "a llamar a transfer_to_human; espera en silencio a que se complete."
            )
        self._state.transferring = True
        self._state.branch = department or "humano"
        dest = _resolve_dest(person, self._directory)
        print(f"[TRANSFER] -> {department}/{person} | dial {dest} | summary: {summary}")

        # Conversación previa con el llamante, para que el humano tenga contexto real.
        history = _format_history_es(self.chat_ctx)
        history_block = history or (
            "(No ha habido conversación de fondo: el llamante solo ha pedido hablar con una persona.)"
        )

        # Guion del agente-susurro (el que habla con el HUMANO antes de unir las llamadas).
        # Plantilla editable desde el dashboard (self._transfer_script); sustituimos los
        # tokens {{department}}/{{summary}}/{{history}} con .replace (robusto ante llaves
        # sueltas que el usuario pueda escribir, a diferencia de str.format).
        whisper_instructions = (
            self._transfer_script
            .replace("{{department}}", department)
            .replace("{{person}}", person or "el equipo")
            .replace("{{summary}}", summary)
            .replace("{{history}}", history_block)
        )

        # Real warm transfer: dial the human over the netelip SIP outbound trunk, play
        # hold music to the caller, whisper them the summary, then merge the two calls.
        # Awaiting the task returns on success or RAISES on no-answer/voicemail/decline.
        try:
            await _LanderWarmTransfer(
                sip_call_to=dest,
                sip_trunk_id=OUTBOUND_TRUNK,
                ringing_timeout=30,
                chat_ctx=self.chat_ctx,
                instructions=whisper_instructions,
            )
        except Exception as exc:  # noqa: BLE001 — no contestan / buzón / rechazo / error SIP
            # Falló (no contestan / buzón / rechazo / SIP): liberamos el guard para que,
            # si el llamante lo vuelve a pedir explícitamente, se pueda reintentar.
            self._state.transferring = False
            msg = str(exc)
            print(f"[TRANSFER] failed: {exc!r}")
            if "declined to connect" in msg:
                reason = msg.split("declined to connect:", 1)[-1].strip() or "está ocupado"
                return (
                    f"La persona no puede atenderte ahora. Motivo: {reason}. Trasládaselo al "
                    "llamante con tacto en una frase, discúlpate, y ofrece tomar sus datos para "
                    "devolverle la llamada o seguir ayudando tú."
                )
            if "voicemail" in msg:
                return (
                    "Ha saltado el buzón de voz. Dilo en una frase, discúlpate y ofrece seguir "
                    "ayudando tú o tomar sus datos para devolverle la llamada."
                )
            return (
                "La transferencia no ha salido (ahora mismo no contestan). Discúlpate en una "
                "frase y ofrece seguir ayudando tú o tomar sus datos para devolverle la llamada."
            )
        # Éxito: la persona y el llamante ya están unidos. Flujo de cierre: el agente
        # dice UNA frase breve de despedida a ambos y SALE de la llamada (si no, se
        # queda ahí de oyente). El texto devuelto abajo es lo que el LLM convierte en
        # esa despedida (una sola voz, sin doble reply). Luego cerramos la sesión: la
        # sala NO se borra (delete_room_on_close=False por defecto), así que llamante +
        # humano siguen hablando; solo se desconecta la IA.
        session = context.session

        async def _leave_call() -> None:
            # Margen para que termine la despedida antes de colgar (frase corta ~2-3s).
            await asyncio.sleep(4.0)
            with contextlib.suppress(Exception):
                await session.aclose()  # el agente cuelga; la llamada sigue entre ellos

        asyncio.create_task(_leave_call())
        return (
            "Hecho: ya están conectados. Di UNA sola frase muy corta y cálida avisando "
            "de que les dejas conectados y despidiéndote (p.ej. 'os dejo conectados, "
            "¡que vaya muy bien!'). No hagas preguntas ni añadas nada más."
        )


class VentasAgent(_BaseLanderAgent):
    """Modo VENTAS: descubre necesidad, presenta el producto y cierra con Comercial.

    Se entra aquí desde Recepción (o corrigiendo desde Soporte) llevándose el
    histórico; para el llamante es la misma persona sin cortes.
    """

    role = "ventas"

    async def on_enter(self) -> None:
        # Modo "separate": este agente es el PRIMER contacto (su propio número), así
        # que el saludo estático del entrypoint (nombre + aviso de IA) abre la
        # llamada; no generamos respuesta aquí para no duplicar la apertura.
        if self._state.standalone:
            return
        # Transición invisible: en cuanto tomamos el control, respondemos al último
        # turno del llamante ya en modo Ventas (con las tools/mensaje de ventas),
        # sin volver a saludar. generate_reply() usa el chat_ctx heredado.
        # PERO si Recepción acaba de hablar en el turno del handoff (p.ej. hizo una
        # pregunta de calificación mientras se hacía el cambio), el turno es del
        # llamante: nos callamos y esperamos su respuesta para no hablar encima.
        if _handoff_turn_spoke(self.chat_ctx):
            return
        self.session.generate_reply()

    # --- Sales: product/plan facts ------------------------------------------
    @function_tool
    async def get_product_info(self, context: RunContext, topic: str) -> dict:
        """Get factual product/plan info you are allowed to quote.

        Use this instead of improvising features or prices. If it returns
        found=false, read the `say` field's intent to the caller (in your own
        words) and offer a human — never invent the missing fact.

        Args:
            topic: What the caller asked about, e.g. "precio", "planes",
                "cómo funciona el matching".
        """
        # Prefer dashboard-managed knowledge (LanderOS → Knowledge tab): match the
        # topic against the editable SALES facts only. Never quote a price sentinel.
        hit = _match_knowledge(topic, self._knowledge, "sales")
        if hit is not None:
            return hit

        # Fallback to the baked-in knowledge module.
        from knowledge import get_product_info

        return get_product_info(topic)

    # --- Sales: registrar un lead cualificado en el lab CRM -----------------
    @function_tool
    async def log_lead(
        self, context: RunContext, empresa: str, contacto: str = "", necesidad: str = "",
    ) -> dict:
        """Registra un lead CUALIFICADO en el CRM (empresa nueva interesada en joblanders.ai).

        Llámala SOLO cuando: es una empresa nueva (no un cliente existente), te ha
        dado el NOMBRE de su empresa, y muestra interés real (quiere info, una demo,
        o avanzar). NO la llames sin interés, ni sin el nombre de la empresa. Una
        sola vez por llamada. No le anuncies al llamante que lo apuntas en un CRM;
        simplemente continúa la conversación con normalidad.

        Args:
            empresa: Nombre de la empresa del llamante. Obligatorio.
            contacto: Nombre de la persona que llama, si lo da.
            necesidad: Una frase (en español) con lo que busca / su caso —tipo de
                agencia, volumen, qué quiere automatizar— para que Comercial lo retome.
        """
        empresa = (empresa or "").strip()
        if not empresa:
            return {"logged": False, "say": "Pídele el nombre de su empresa antes de registrar."}
        caller_phone = getattr(self._bundle, "caller", None) or ""
        payload = {
            "name": empresa,
            "business": "lab",
            "source": "voice",
            "relationship": "prospecto",
            "stage": "Contactado",
            "contact_name": (contacto or "").strip(),
            "contact_phone": caller_phone,
            "notes": (necesidad or "").strip(),
            "next_action": "Llamada entrante cualificada por Lander — retomar desde Comercial",
        }
        res = await asyncio.to_thread(_crm_log_lead, payload)
        if res.get("ok"):
            print(f"[LEAD] logged empresa={empresa!r} phone={caller_phone!r}")
            return {"logged": True}
        print(f"[LEAD] FAILED empresa={empresa!r} -> {res}")
        return {"logged": False}

    # --- Sales: agendar una demo en el calendario de Comercial --------------
    @function_tool
    async def book_demo(
        self,
        context: RunContext,
        empresa: str,
        fecha_hora_iso: str,
        email: str = "",
        contacto: str = "",
        duracion_min: int = 30,
    ) -> dict:
        """Agenda una DEMO de joblanders.ai en el calendario de Comercial.

        Llámala cuando la persona quiere una demo y ya tienes: nombre de su EMPRESA
        y una FECHA/HORA concreta que prefiera (pídele también un email para enviarle
        la invitación). Convierte la hora que te diga a formato ISO local, p.ej.
        "el martes a las cuatro" -> "2026-08-05T16:00:00", usando la fecha de HOY del
        contexto temporal. Confirma en voz SOLO el hueco que devuelva la herramienta;
        si devuelve ocupado, propón otra hora y vuelve a llamarla. Nunca inventes ni
        confirmes un hueco sin llamar a la herramienta. Una demo por llamada.

        Args:
            empresa: Nombre de la empresa. Obligatorio.
            fecha_hora_iso: Inicio en ISO local "YYYY-MM-DDTHH:MM:SS". Obligatorio.
            email: Email de contacto para enviarle la invitación.
            contacto: Nombre de la persona que llama, si lo da.
            duracion_min: Duración en minutos (por defecto 30).
        """
        empresa = (empresa or "").strip()
        start_raw = (fecha_hora_iso or "").strip()
        if not empresa or not start_raw:
            return {"booked": False, "say": "Necesito el nombre de la empresa y una fecha y hora concreta."}
        try:
            start_dt = datetime.fromisoformat(start_raw)
        except ValueError:
            return {"booked": False, "say": "No entendí la fecha; pídela de nuevo con día y hora."}
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=ZoneInfo("Europe/Madrid"))
        end_dt = start_dt + timedelta(minutes=max(15, int(duracion_min or 30)))
        caller_phone = getattr(self._bundle, "caller", None) or ""
        desc = [f"Empresa: {empresa}"]
        if contacto:
            desc.append(f"Contacto: {contacto}")
        if caller_phone:
            desc.append(f"Teléfono: {caller_phone}")
        desc.append("Demo agendada por Lander (agente de voz de entrada).")
        payload = {
            "summary": f"Demo joblanders.ai — {empresa}",
            "description": "\n".join(desc),
            "start_iso": start_dt.isoformat(),
            "end_iso": end_dt.isoformat(),
            "attendee": (email or "").strip() or None,
        }
        res = await asyncio.to_thread(_gcal_book_demo, payload)
        if res.get("ok"):
            print(f"[DEMO] booked empresa={empresa!r} at={start_dt.isoformat()}")
            return {"booked": True, "cuando": start_dt.isoformat()}
        if res.get("reason") == "busy":
            return {"booked": False, "motivo": "ocupado", "say": "Ese hueco está ocupado; propón otra hora."}
        print(f"[DEMO] FAILED empresa={empresa!r} -> {res}")
        return {"booked": False, "say": "No he podido agendarlo ahora; ofrécele que Comercial le llame."}

    # --- Corrección: en realidad era soporte --------------------------------
    @function_tool
    async def pasar_a_soporte(self, context: RunContext) -> Agent:
        """Cambia INTERNAMENTE al modo Soporte, de forma invisible para el llamante.

        Úsala solo si, ya en Ventas, descubres que en realidad es un cliente
        existente con una duda de soporte (uso, acceso, cuenta, incidencia). NO
        anuncies el cambio ni te vuelvas a presentar: el llamante debe percibir la
        misma conversación. Se lleva la memoria de lo hablado.
        """
        if self._state.standalone:
            return (
                "Eres un agente independiente de Ventas; no cambies de modo. Ayuda "
                "en lo que puedas o pasa con una persona con transfer_to_human."
            )
        self._state.branch = "soporte"
        print("[HANDOFF] ventas -> soporte")
        return SoporteAgent(self._bundle, chat_ctx=self.chat_ctx)


class SoporteAgent(_BaseLanderAgent):
    """Modo SOPORTE: resuelve dudas de clientes existentes con hechos aprobados,
    consulta estados y, si hace falta, escala a la persona/gestor correcto.
    """

    role = "soporte"

    async def on_enter(self) -> None:
        # Modo "separate": primer contacto por su propio número; el saludo estático
        # abre la llamada (ver VentasAgent.on_enter).
        if self._state.standalone:
            return
        # Transición invisible (ver VentasAgent.on_enter). Si Recepción acaba de hablar
        # en el turno del handoff, el turno es del llamante: nos callamos y esperamos.
        if _handoff_turn_spoke(self.chat_ctx):
            return
        self.session.generate_reply()

    # --- Support: knowledge for existing clients ----------------------------
    @function_tool
    async def get_support_info(self, context: RunContext, topic: str) -> dict:
        """Get factual support info you are allowed to quote to an EXISTING client
        who is fine talking to you (how the product works, common issues, policies).

        Use this instead of improvising. If it returns found=false, offer to pass
        them with their account person — never invent an answer or a policy.

        Args:
            topic: What the caller asked about, e.g. "no puedo entrar",
                "cómo recibo a los candidatos", "cambiar mi plan".
        """
        hit = _match_knowledge(topic, self._knowledge, "support")
        if hit is not None:
            return hit

        # Fallback to the baked-in knowledge module.
        from knowledge import get_support_info

        return get_support_info(topic)

    # --- Support: application/account lookup --------------------------------
    @function_tool
    async def lookup_application_status(self, context: RunContext, reference: str) -> dict:
        """Look up the status of a candidate application or account.

        Only state a status that comes back from here. If found=false, be honest
        and offer to transfer — do not guess.

        Args:
            reference: Email, phone, or reference the caller gives to identify their case.
        """
        from knowledge import lookup_application_status

        return lookup_application_status(reference)

    # --- Support: abrir un ticket de incidencia -----------------------------
    @function_tool
    async def create_ticket(
        self,
        context: RunContext,
        asunto: str,
        detalle: str = "",
        prioridad: str = "media",
        cliente: str = "",
        contacto: str = "",
    ) -> dict:
        """Abre un TICKET de incidencia de soporte para un cliente existente.

        Llámala cuando el cliente reporta un problema/incidencia que NO puedes
        resolver en el momento con get_support_info y hay que dejar constancia para
        que el equipo lo revise (un fallo, un error, algo no funciona, una queja).
        Una sola vez por incidencia. Confirma en voz que has abierto el ticket SOLO
        si la herramienta devuelve created=true. No la uses para dudas ya resueltas
        ni para consultar estados (usa lookup_application_status para eso).

        Args:
            asunto: Título corto de la incidencia. Obligatorio.
            detalle: Descripción de lo que falla, en español.
            prioridad: baja | media | alta | urgente (por defecto media; usa alta o
                urgente si es un bloqueo o una caída crítica).
            cliente: Nombre de la empresa/cliente, si lo tienes.
            contacto: Nombre de la persona que llama, si lo da.
        """
        asunto = (asunto or "").strip()
        if not asunto:
            return {"created": False, "say": "Necesito un asunto breve para abrir el ticket."}
        prio = (prioridad or "media").strip().lower()
        if prio not in ("baja", "media", "alta", "urgente"):
            prio = "media"
        caller_phone = getattr(self._bundle, "caller", None) or ""
        payload = {
            "cliente": (cliente or "").strip(),
            "contacto": (contacto or "").strip(),
            "phone": caller_phone,
            "asunto": asunto,
            "detalle": (detalle or "").strip(),
            "prioridad": prio,
            "source": "voice",
        }
        res = await asyncio.to_thread(_ticket_create, payload)
        if res.get("ok"):
            print(f"[TICKET] created asunto={asunto!r} prio={prio!r} phone={caller_phone!r}")
            return {"created": True, "prioridad": prio}
        print(f"[TICKET] FAILED asunto={asunto!r} -> {res}")
        return {"created": False, "say": "No he podido abrir el ticket ahora; ofrécele que le llamemos."}

    # --- Corrección: en realidad era ventas ---------------------------------
    @function_tool
    async def pasar_a_ventas(self, context: RunContext) -> Agent:
        """Cambia INTERNAMENTE al modo Ventas, de forma invisible para el llamante.

        Úsala solo si, ya en Soporte, descubres que en realidad es un cliente
        nuevo con interés comercial. NO anuncies el cambio ni te vuelvas a
        presentar. Se lleva la memoria de lo hablado.
        """
        if self._state.standalone:
            return (
                "Eres un agente independiente de Soporte; no cambies de modo. Ayuda "
                "en lo que puedas o pasa con una persona con transfer_to_human."
            )
        self._state.branch = "ventas"
        print("[HANDOFF] soporte -> ventas")
        return VentasAgent(self._bundle, chat_ctx=self.chat_ctx)


class CribadoAgent(_BaseLanderAgent):
    """Modo CRIBADO (demo): prescreening telefónico de un candidato a un puesto.

    Solo se alcanza desde `pasar_a_cribado`, que a su vez solo existe para los
    números de CRIBADO_DEMO_NUMBERS. Hereda el traspaso a humano y el colgado.
    """

    role = "cribado"

    @function_tool
    async def registrar_cribado(
        self,
        context: RunContext,
        puesto: str,
        nombre: str = "",
        experiencia: str = "",
        disponibilidad: str = "",
        salario: str = "",
        ubicacion: str = "",
        idiomas: str = "",
        encaje: str = "",
        motivo: str = "",
    ) -> dict:
        """Registra el cribado del candidato para que lo revise el reclutador humano.

        Llámala UNA sola vez, cuando ya hayas recogido los puntos del cribado (o el
        candidato no pueda darte más). No le anuncies al candidato que lo registras
        ni le digas su nivel de encaje: eso es interno, para el reclutador.

        Args:
            puesto: Puesto u oferta a la que opta. Obligatorio.
            nombre: Nombre del candidato. Déjalo vacío si no te lo ha dado; nunca lo inventes.
            experiencia: Años y en qué, tal y como te lo ha contado.
            disponibilidad: Cuándo podría incorporarse y jornada que busca.
            salario: Lo que pide, con la unidad (bruto anual, por hora…).
            ubicacion: Dónde vive y su movilidad (presencial, híbrido, remoto).
            idiomas: Idiomas y nivel real de cada uno.
            encaje: Tu valoración: "alto", "medio" o "bajo".
            motivo: UNA frase justificando el encaje, para el reclutador.
        """
        puesto = (puesto or "").strip()
        if not puesto:
            return {
                "registrado": False,
                "say": "Pregúntale primero a qué puesto opta antes de registrar el cribado.",
            }
        encaje_norm = (encaje or "").strip().lower()
        if encaje_norm not in ("alto", "medio", "bajo"):
            encaje_norm = "medio"
        ficha = {
            "puesto": puesto,
            "nombre": (nombre or "").strip(),
            "experiencia": (experiencia or "").strip(),
            "disponibilidad": (disponibilidad or "").strip(),
            "salario": (salario or "").strip(),
            "ubicacion": (ubicacion or "").strip(),
            "idiomas": (idiomas or "").strip(),
            "encaje": encaje_norm,
            "motivo": (motivo or "").strip(),
            "telefono": getattr(self._bundle, "caller", None) or "",
        }
        # La ficha viaja en el log de la llamada (save_call_log al colgar). No hay
        # tabla de candidatos todavía, así que no inventamos un insert en el CRM.
        self._state.cribado = ficha
        print(f"[CRIBADO] {ficha}")
        return {"registrado": True, "ficha": ficha}


class RecepcionistaAgent(_BaseLanderAgent):
    """Modo RECEPCIÓN (maestro): saluda, triajea el motivo en 1-2 preguntas y
    cambia de modo de forma INVISIBLE a Ventas o Soporte. No responde el caso él
    mismo; enruta. Mantiene el traspaso a humano como fallback (heredado).
    """

    role = "recepcion"

    @function_tool
    async def pasar_a_ventas(self, context: RunContext) -> Agent:
        """Cambia INTERNAMENTE al modo Ventas, de forma invisible para el llamante.

        Úsala en cuanto detectes interés comercial: posible cliente nuevo, precios,
        producto, quiere contratar o ver una demo. NO digas que le pasas con nadie
        ni te vuelvas a presentar: para el llamante sigues siendo la misma persona.
        Se lleva toda la memoria de lo hablado.
        """
        self._state.branch = "ventas"
        print("[HANDOFF] recepcion -> ventas")
        return VentasAgent(self._bundle, chat_ctx=self.chat_ctx)

    @function_tool
    async def pasar_a_soporte(self, context: RunContext) -> Agent:
        """Cambia INTERNAMENTE al modo Soporte, de forma invisible para el llamante.

        Úsala en cuanto detectes soporte: cliente existente, no puede entrar, duda
        de uso, cómo funciona, cuenta, facturación, estado de una candidatura o una
        incidencia. NO digas que le pasas con nadie ni te vuelvas a presentar: para
        el llamante sigues siendo la misma persona. Se lleva toda la memoria.
        """
        self._state.branch = "soporte"
        print("[HANDOFF] recepcion -> soporte")
        return SoporteAgent(self._bundle, chat_ctx=self.chat_ctx)


class RecepcionistaCribadoAgent(RecepcionistaAgent):
    """Recepción + la salida a Cribado. Solo se instancia para los caller-ID de
    CRIBADO_DEMO_NUMBERS, así que un llamante real nunca tiene esta tool.
    """

    @function_tool
    async def pasar_a_cribado(self, context: RunContext) -> Agent:
        """Cambia INTERNAMENTE al modo Cribado, invisible para el llamante.

        Úsala cuando la persona llama por un PUESTO al que opta: una oferta, una
        candidatura, una entrevista, o dice que viene de una agencia por un trabajo.
        NO digas que le pasas con nadie ni te vuelvas a presentar: para el llamante
        sigues siendo la misma persona. Se lleva toda la memoria de lo hablado.
        """
        self._state.branch = "cribado"
        print("[HANDOFF] recepcion -> cribado")
        return CribadoAgent(self._bundle, chat_ctx=self.chat_ctx)


def _load_role_prompts(cfg) -> dict:
    """Bloque de rol por modo: override del dashboard si existe, si no el fichero local."""
    overrides = {
        "recepcion": getattr(cfg, "prompt_recepcion", None),
        "ventas": getattr(cfg, "prompt_ventas", None),
        "soporte": getattr(cfg, "prompt_soporte", None),
    }
    out: dict[str, str] = {}
    for role, path in ROLE_PROMPT_PATHS.items():
        text = overrides.get(role)
        if not (isinstance(text, str) and text.strip()):
            try:
                text = path.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001 — a role file missing must never break the call
                text = ""
        out[role] = text
    return out


def _recepcion_agent(b) -> Agent:  # noqa: ANN001 (_Bundle)
    if not b.cribado_demo:
        return RecepcionistaAgent(b)
    if CRIBADO_DIRECT:
        return CribadoAgent(b)  # sin triaje ni handoff: entra directo a precualificar
    return RecepcionistaCribadoAgent(b)


_ROLE_AGENTS = {
    "recepcion": _recepcion_agent,
    "ventas": lambda b: VentasAgent(b),
    "soporte": lambda b: SoporteAgent(b),
}


def _demo_block(demo) -> str:
    """Bloque que convierte a Lander en EL agente de quien llama.

    Se ANEXA al prompt base, nunca lo sustituye: el prompt base es el que lleva
    las reglas que no se negocian (decir que es una IA si se lo preguntan, no
    inventar lo que no sabe, ofrecer pasar con una persona). Lo que cambia aquí
    es de quién trabaja y de qué negocio habla.
    """
    empresa = (demo.empresa or "").strip() or "la empresa de quien llama"
    lines = [
        "",
        "=" * 70,
        "ESTA LLAMADA ES UNA PRUEBA DEL PRODUCTO. Quien llama se ha configurado",
        "su propio agente en nuestra web, y tú eres ESE agente, no el de",
        "Joblanders. Durante toda la llamada:",
        f"  - Trabajas para: {empresa}.",
        "  - NO hables de Joblanders, ni de nuestros precios, ni de nuestros",
        "    servicios. No existen en esta llamada.",
        "  - Si te preguntan algo que no está en tus datos, dilo y ofrece pasar",
        "    con la persona de contacto. No lo inventes.",
        "",
    ]
    if (demo.persona or "").strip():
        lines += ["QUIÉN ERES Y QUÉ NEGOCIO ATIENDES:", demo.persona.strip(), ""]
    if (demo.transfer_name or "").strip():
        lines += [f"PERSONA DE CONTACTO PARA PASAR LA LLAMADA: {demo.transfer_name.strip()}", ""]
    # Solo se nombra la cita si hay enlace. Sin el, la herramienta existe pero
    # contesta que no hay agenda, y el agente no tiene por que haberla ofrecido.
    if (getattr(demo, "citas_url", None) or "").strip():
        lines += [
            "CITAS:",
            "  - Si quieren cita, visita o reunion, NO digas ninguna hora ni la",
            "    apuntes tu. Pideles el correo en una frase corta, repitelo en voz",
            "    para confirmarlo, y usa `mandar_enlace_cita`. Ellos eligen el",
            "    hueco en el enlace que les llega.",
            "",
        ]
    lines += ["=" * 70, ""]
    return "\n".join(lines)


def _demo_directory(demo) -> list[dict]:
    """Directorio de una sola persona: la que puso en el formulario.

    Sustituye al directorio de Joblanders, porque pasarle la llamada a nuestro
    comercial en una prueba de otro negocio no tiene ningún sentido. Sin
    teléfono no hay fila: así `transfer_to_human` no tiene a dónde marcar y el
    agente se queda con el recado, que es el comportamiento correcto.
    """
    phone = (demo.transfer_phone or "").strip()
    if not phone:
        return []
    return [
        {
            "department": "Contacto",
            "person": (demo.transfer_name or "").strip() or "la persona de contacto",
            "role": "Contacto",
            "keywords": "",
            "phone": phone,
        }
    ]


SALUDO_WAV = Path(__file__).resolve().parent / "audio" / "saludo-generico-es.wav"
SALUDO_TXT = SALUDO_WAV.with_suffix(".txt")


async def _frames_wav(ruta: Path, trozo_ms: int = 10):
    """Lee un WAV PCM del disco y lo va soltando como AudioFrame."""
    with wave.open(str(ruta), "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        por_trozo = int(sr * trozo_ms / 1000)
        while True:
            crudo = w.readframes(por_trozo)
            if not crudo:
                return
            yield rtc.AudioFrame(
                data=crudo, sample_rate=sr, num_channels=ch,
                samples_per_channel=len(crudo) // (2 * ch),
            )


def _saludo_grabado(texto: str):
    """El audio pregrabado SOLO si dice exactamente este texto. Si no, None."""
    try:
        if not (SALUDO_WAV.exists() and SALUDO_TXT.exists()):
            return None
        if SALUDO_TXT.read_text(encoding="utf-8").strip() != texto.strip():
            print("[GREETING] el texto no coincide con el grabado; uso el TTS")
            return None
        return _frames_wav(SALUDO_WAV)
    except Exception as exc:  # noqa: BLE001 — nunca romper el saludo por esto
        print(f"[GREETING] no pude usar el audio pregrabado ({exc!r}); uso el TTS")
        return None


def _dialed_number(ctx) -> str | None:
    """A CUÁL DE NUESTROS NÚMEROS ha llamado. Lee los atributos del tramo SIP.

    ⚠️ Solo da algo con la sala YA CONECTADA. Antes de `ctx.connect()`,
    `remote_participants` está vacío siempre y esto devolvía None en TODAS las
    llamadas, así que el enrutado por DID nunca llegó a funcionar. Por eso el
    `entrypoint` conecta temprano; ver el ⚠️ de allí.

    Devuelve None si no hay tramo SIP (una prueba desde el navegador) o si aún no
    ha llegado. Nunca lanza: un fallo de detección no puede tirar una llamada.
    """
    try:
        room = getattr(ctx, "room", None)
        parts = list(getattr(room, "remote_participants", {}).values()) if room else []
        for pt in parts:
            attrs = getattr(pt, "attributes", {}) or {}
            for k in ("sip.trunkPhoneNumber", "sip.trunk_phone_number", "sip.dialedNumber"):
                v = attrs.get(k)
                if v:
                    return str(v)
    except Exception:  # noqa: BLE001 — never let routing detection break the call
        pass
    return None


async def _dialed_esperando(ctx, limite: float = 2.0) -> str | None:
    """Igual que `_dialed_number()`, pero espera a que el tramo SIP esté dentro.

    En una entrante la sala la crea el servicio SIP y el llamante ya está en ella
    cuando nos despachan, así que esto suele salir en el primer intento. El
    sondeo es para la carrera: conectar devuelve antes de que haya llegado la
    lista de participantes.

    El tope existe porque esto corre ANTES del saludo: quien ha llamado está
    esperando a que descolguemos. Dos segundos es el precio máximo de saber de
    quién es el agente; agotarlo no rompe nada, solo cae al caller-ID.
    """
    fin = time.monotonic() + limite
    while True:
        n = _dialed_number(ctx)
        if n:
            return n
        if time.monotonic() >= fin:
            return None
        await asyncio.sleep(0.05)


def _starting_role(cfg, dialed: str | None) -> str:
    """Which mode the call starts in.

    "unified" (or anything unknown) always starts in Recepción. "separate" starts
    directly in the mode whose configured number matches the dialled DID (last 9
    digits); if nothing matches or it's disabled, fall back to Recepción.
    """
    if getattr(cfg, "routing_mode", "unified") != "separate":
        return "recepcion"
    if not dialed:
        return "recepcion"
    target = _last9(dialed)
    if not target:
        return "recepcion"
    for role in ("ventas", "soporte", "recepcion"):
        a = cfg.agents.get(role) or {}
        ph = a.get("phone")
        if ph and _last9(ph) == target and a.get("enabled", True):
            return role
    return "recepcion"


async def entrypoint(ctx: JobContext) -> None:
    # WarmTransferTask spins its OWN whisper-agent session in a sub-room named
    # "<caller_room>-human-agent" (it summarises the case to the human, then bridges).
    # Our worker uses automatic dispatch, so LiveKit ALSO dispatches THIS entrypoint
    # to that sub-room — which would run the normal greeting agent on top of the
    # whisper agent, so the human hears "hola, soy Lander…" with zero transfer context
    # (exactly the bug seen 2026-07-16). Skip those rooms: let WarmTransferTask own them.
    room_name = ""
    try:
        room_name = (ctx.job.room.name if ctx.job and ctx.job.room else "") or ""
    except Exception:
        room_name = getattr(getattr(ctx, "room", None), "name", "") or ""
    if room_name.endswith("-human-agent"):
        print(f"[TRANSFER] skip auto-dispatch to warm-transfer sub-room {room_name!r}")
        return

    # Pre-warm rooms: the web "call" button creates a "warmup-*" room a few seconds before
    # the real PSTN call connects, which auto-dispatches THIS entrypoint and thus cold-starts
    # the worker ahead of time. We only need the process awake — do NO work (no config read,
    # no session, no TTS/LLM), so the warm-up costs ~nothing. By the time the caller dials,
    # the worker is already hot and answers instantly.
    if room_name.startswith("warmup-"):
        print(f"[PREWARM] worker warmed via {room_name!r}; returning without a session")
        return

    # ⚠️ CONECTAR AQUÍ, Y NO DEJARLO PARA `session.start`.
    #
    # Hasta ahora nadie conectaba la sala a mano: lo hacía `session.start()` al
    # final del arranque. La consecuencia es que `ctx.room.remote_participants`
    # estaba VACÍO en todo este bloque, así que `_dialed_number()` devolvía None
    # en todas las llamadas y no se podía saber a cuál de nuestros números habían
    # llamado. Y a ese número es a quien pertenece el agente: es lo que hace que
    # el recepcionista del cliente conteste como él y no como Joblanders. Lo vio
    # James el 2026-11-10: "he llamado al telefono y almenos responde bien pero
    # me responde como joblanders".
    #
    # `connect()` lleva su propio candado y sale enseguida si ya está conectada
    # (`if self._connected: return`, livekit-agents 1.6.5), así que el
    # `session.start()` de abajo sigue igual y no hay doble conexión.
    #
    # En try porque un fallo aquí no debe tirar la llamada: `session.start()`
    # volvería a intentarlo y lo único que se perdería es elegir por DID.
    try:
        await ctx.connect()
    except Exception as exc:  # noqa: BLE001
        print(f"[ROOM] conexión temprana falló ({exc!r}); lo reintenta session.start")

    # Read dashboard config (prompt / knowledge / params) once at call start.
    # Blocking stdlib HTTP read, so run it off the event loop. Never raises.
    cfg = await asyncio.to_thread(load_config)

    def p(name: str) -> float:
        """Effective value: dashboard override if present, else baked-in default."""
        return cfg.params.get(name, DEFAULTS[name])

    # SIP caller number lands in the room name for inbound calls. LiveKit names the
    # room "call_<phone>_<random>" (e.g. "call_+34623004169_H9CcJpBaDFF5"), so we must
    # take the part BETWEEN "call_" and the trailing random id — NOT rsplit's last
    # chunk (that grabbed the random id and made every caller look unknown).
    # Las SALIENTES las marca el panel del cliente ("llámame ahora", ver
    # app/(cliente)/panel/page.tsx en el dashboard) y la sala la nombra NUESTRO
    # servidor "out_<telefono>_<random>", con el mismo formato a proposito: asi
    # `load_demo` encuentra su agente igual que en una entrante. El prefijo
    # distinto hace falta porque una saliente exige esperar el descuelgue (ver
    # mas abajo, antes del saludo) y una entrante no.
    caller = None
    call_room_name = getattr(ctx.room, "name", None)
    saliente = bool(call_room_name and call_room_name.startswith("out_"))
    if call_room_name and call_room_name.startswith("call_"):
        caller = call_room_name[len("call_"):].rsplit("_", 1)[0] or None
    elif saliente:
        caller = call_room_name[len("out_"):].rsplit("_", 1)[0] or None
    elif call_room_name and "_" in call_room_name:
        caller = call_room_name.rsplit("_", 1)[-1] or None

    # A qué número de los nuestros han llamado. Solo en las ENTRANTES: en una
    # saliente el tramo SIP es el destino y el DID sería nuestro número de salida,
    # que no dice de quién es el agente. Las salientes las marca el panel de un
    # cliente llamándose a sí mismo, así que ahí el caller-ID sigue siendo la
    # clave buena.
    dialed = None if saliente else await _dialed_esperando(ctx)

    # ¿De quién es esta llamada? Dos claves, y en este orden:
    #
    # 1. EL NÚMERO MARCADO. Si han llamado al teléfono propio de un recepcionista,
    #    ese teléfono ES su identidad: lo compró para que sus clientes llamen ahí,
    #    y llame quien llame le tiene que contestar su agente. La fila la deja el
    #    panel en `landeros_demo_agents` con `phone9` = su número (ver
    #    `copiarAArche()` en lib/lander/recepcionistas.ts del dashboard).
    #
    # 2. EL CALLER-ID, como antes. Es lo que hace funcionar el número COMPARTIDO
    #    de la demo: quien se configuró un agente en arch-e.world/lander llama a
    #    nuestro número de siempre y le contesta el suyo, sin comprarle un número
    #    a cada visitante.
    #
    # ⚠️ EL ORDEN ES EL ARREGLO. Al revés, que es como estaba, James llamó a su
    # recepcionista nuevo (+34 902 808 349) desde su móvil y le contestó el agente
    # de Joblanders: el caller-ID de su móvil encontró primero la fila de la demo
    # que él mismo se hizo en la landing. El número marcado manda sobre quién
    # llama, porque el número es del dueño del agente y el móvil es de cualquiera.
    #
    # Lectura best-effort las dos: si fallan, la llamada sigue como Lander.
    demo = await asyncio.to_thread(load_demo, dialed) if dialed else None
    if not demo:
        demo = await asyncio.to_thread(load_demo, caller)
    if demo:
        # Su conocimiento SUSTITUYE al nuestro (mezclarlos daría nuestros
        # precios a su cliente), su contacto sustituye al directorio, y el CRM
        # falso se vacía para que no lo saluden como cliente de Joblanders.
        cfg.knowledge = demo.knowledge
        cfg.directory = _demo_directory(demo)
        cfg.clients = []
        # Un agente de prueba es siempre uno solo: sin triaje ni cambio de modo.
        cfg.routing_mode = "unified"

    # New vs existing: match the caller-ID against the fake client CRM, then tell Lander
    # who is calling and give it the transfer directory so it can route to the right person.
    client = _match_client(caller, cfg.clients)
    if client:
        print(
            f"[CLIENT] caller={caller!r} -> EXISTING {client.get('company')} "
            f"| gestor={client.get('account_manager') or '—'}"
        )
    else:
        print(f"[CLIENT] caller={caller!r} -> NEW/unknown")

    # Recall: past calls from this same caller become context for continuity.
    # Best-effort read (never raises); matched by last-9-digits like the CRM.
    prior_calls = await asyncio.to_thread(fetch_prior_calls, caller, dialed)
    print(f"[RECALL] caller={caller!r} -> {len(prior_calls)} prior call(s)")

    # One Lander, three modes: build a shared bundle (base prompt + per-mode role
    # blocks + this call's context) that every mode reuses when we hand off invisibly.
    base_prompt = cfg.prompt or PROMPT_PATH.read_text(encoding="utf-8")
    # El bloque de la demo va al FINAL del prompt base, así que sus reglas de
    # conducta se conservan y encima se le dice de quién trabaja.
    if demo:
        base_prompt += _demo_block(demo)
    role_prompts = _load_role_prompts(cfg)
    caller_context = _caller_context(client, cfg.directory)
    recall_block = _recall_block(prior_calls)
    directory_block = _directory_block(cfg.directory)

    # Enrutado: en "separate", el número marcado (DID) arranca directamente en
    # Ventas/Soporte (independiente, sin triaje). En "unified" siempre Recepción.
    # `dialed` ya está leído arriba, con la sala conectada; aquí había un segundo
    # `_dialed_number(ctx)` que, sin conexión, devolvía None siempre.
    start_role = _starting_role(cfg, dialed)
    standalone = cfg.routing_mode == "separate" and start_role != "recepcion"
    agent_name = (cfg.agents.get(start_role) or {}).get("name") or "Lander"
    cribado_demo = _is_cribado_demo(caller, call_room_name)
    cribado_direct = cribado_demo and CRIBADO_DIRECT and start_role == "recepcion"
    print(
        f"[ROUTING] mode={cfg.routing_mode} dialed={dialed!r} -> start_role={start_role} "
        f"standalone={standalone} name={agent_name!r} cribado_demo={cribado_demo} "
        f"cribado_direct={cribado_direct}"
    )

    # El modo de ARRANQUE, no None. `branch` solo se reescribía en un handoff, así
    # que una llamada que se quedaba en Recepción se guardaba con branch nulo y el
    # registro no distinguía tres cosas distintas: la que nunca contestó, la que se
    # quedó en triaje, y la que hizo el trabajo de cribado sin llamar a la tool.
    # Esa tercera existe y está medida: la llamada de 13 turnos del 29-sep preguntó
    # años de experiencia, sector y tamaño de equipo desde Recepción, porque el
    # modelo puede hacer el guion sin pasar por `pasar_a_cribado`.
    # Con esto, un branch nulo en la base ya solo puede ser un fallo de escritura.
    branch = "cribado" if cribado_direct else (start_role if standalone else "recepcion")
    # Si el caller-ID ya lo reconoce, su nombre está en la ficha del CRM y no hay
    # que preguntarlo: se siembra aquí para que la llamada quede con nombre en el
    # panel aunque la persona no lo diga nunca en voz alta.
    #
    # Medido el 2026-11-03 sobre las 45 llamadas de un cliente conocido: no dijo
    # su nombre en NINGUNA, y aun así el agente le llamó por su nombre en cinco
    # turnos, porque lo tenía de la ficha. Sin esto el panel enseñaría 45
    # llamadas sin nombre de alguien a quien conocemos.
    #
    # `apuntar_nombre` lo pisa si la persona dice llamarse de otra manera: manda
    # lo que diga quien habla, no lo que diga la ficha.
    nombre_ficha = str((client or {}).get("name") or "").strip() or None
    state = _CallState(standalone=standalone, branch=branch, nombre=nombre_ficha)
    bundle = _Bundle(
        base_prompt=base_prompt,
        role_prompts=role_prompts,
        caller_context=caller_context,
        recall_block=recall_block,
        directory_block=directory_block,
        knowledge=cfg.knowledge,
        transfer_script=cfg.transfer_script,
        directory=cfg.directory,
        clients=cfg.clients,
        state=state,
        routing_mode=cfg.routing_mode,
        agent_name=agent_name,
        caller=caller,
        dialed=dialed,
        citas_url=(getattr(demo, "citas_url", None) if demo else None),
        cribado_demo=cribado_demo,
    )
    voice_settings = elevenlabs.VoiceSettings(
        stability=p("ELEVENLABS_STABILITY"),
        similarity_boost=p("ELEVENLABS_SIMILARITY"),
        style=p("ELEVENLABS_STYLE"),
        use_speaker_boost=True,
    )

    print(
        f"[VOICE] voice_id={ELEVEN_VOICE_ID!r} model={TTS_MODEL!r} api_key_set={bool(ELEVEN_API_KEY)} "
        f"prompt={'dashboard' if cfg.prompt else 'local'} knowledge={len(cfg.knowledge)}"
    )
    # Eleven v4 no habla por el websocket normal de text-to-speech; hay que traducirlo
    # al socket de text-to-dialogue. Ver `eleven_v4.py`. Solo se activa si el modelo
    # empieza por `eleven_v4`, así que con cualquier otro valor esta línea no hace nada.
    if eleven_v4.is_v4(TTS_MODEL):
        eleven_v4.enable()

    # Build the ElevenLabs TTS. `language` is only passed when forced (else auto-detect).
    tts_kwargs: dict = dict(model=TTS_MODEL, api_key=ELEVEN_API_KEY, voice_settings=voice_settings)
    if ELEVEN_VOICE_ID:
        tts_kwargs["voice_id"] = ELEVEN_VOICE_ID
    if TTS_LANGUAGE:
        tts_kwargs["language"] = TTS_LANGUAGE
    tts = elevenlabs.TTS(**tts_kwargs)

    # caching="ephemeral": el prompt del sistema son ~14 KB y se reenvia ENTERO en cada
    # turno. Sin cache, Haiku tardaba 2,5-2,8 s en el primer token. Con cache, a partir
    # del segundo turno Anthropic reutiliza el prefijo y el TTFT baja mucho.
    brain = anthropic.LLM(model=LLM_MODEL, caching="ephemeral")

    session = AgentSession(
        stt=deepgram.STT(model=STT_MODEL, language=STT_LANGUAGE),
        llm=brain,
        tts=tts,
        vad=silero.VAD.load(),
        turn_detection=MultilingualModel(),
        # (preemptive_generation ya viene activado por defecto → menos latencia.)
        # --- Anti-corte (barge-in) sobre línea telefónica con ruido -----------
        # Exigir voz real (duración + palabras) antes de dar por interrumpido a
        # Lander, y retomar la frase si la interrupción fue en falso.
        min_interruption_duration=p("MIN_INTERRUPTION_DURATION"),
        min_interruption_words=int(p("MIN_INTERRUPTION_WORDS")),
        resume_false_interruption=True,
        false_interruption_timeout=p("FALSE_INTERRUPTION_TIMEOUT"),
        # --- Latencia: responder antes tras detectar fin de turno -------------
        min_endpointing_delay=p("MIN_ENDPOINTING_DELAY"),
    )

    # Start in the routed mode. "unified" -> Recepción (master/triage), which hands
    # off invisibly to Ventas/Soporte carrying the conversation memory (chat_ctx).
    # "separate" -> straight into Ventas/Soporte for that number (standalone).
    agent = _ROLE_AGENTS.get(start_role, _ROLE_AGENTS["recepcion"])(bundle)

    # Idioma: STT en modo code-switching (STT_LANGUAGE="multi"). Cuando el llamante
    # habla en otro idioma, cambiamos la voz clonada de James a la de ese idioma
    # (VOICE_BY_LANG: en/ca; ES usa la voz por defecto). Guardas anti-falso-cambio en
    # línea ruidosa (fue el motivo de bloquearlo antes): SOLO turnos FINALES y de
    # >= MIN_LANG_SWITCH_WORDS palabras, y solo si el idioma cambia de verdad. Si aún
    # flapea con el ruido, sube MIN_LANG_SWITCH_WORDS o pon STT_LANGUAGE="es".
    _MIN_LANG_WORDS = int(os.getenv("MIN_LANG_SWITCH_WORDS", "3"))

    @session.on("user_input_transcribed")
    def _on_user_lang(ev) -> None:  # noqa: ANN001 (livekit event payload)
        try:
            if not getattr(ev, "is_final", False):
                return
            lang = (getattr(ev, "language", None) or "").split("-")[0].lower()
            words = len((getattr(ev, "transcript", "") or "").split())
            if not lang or words < _MIN_LANG_WORDS:
                return
            target = VOICE_BY_LANG.get(lang, ELEVEN_VOICE_ID)
            # El plugin guarda la voz en _opts, no como atributo público.
            if target and target != tts._opts.voice_id:
                tts.update_options(voice_id=target)
                print(f"[LANG] caller={lang!r} words={words} -> voice={target!r}")
        except Exception as exc:  # noqa: BLE001 — nunca dejar que el swap rompa la llamada
            print(f"[LANG] swap error: {exc!r}")

    # --- Call log: capture transcript + write one row on shutdown -------------
    # El reloj arranca AQUI, antes del handler, porque `t` se mide contra él y un
    # item puede llegar antes de que terminemos de montar el resto de la sesión.
    started_mono = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()

    transcript: list[dict] = []

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:  # noqa: ANN001 (livekit event payload)
        try:
            item = ev.item
            text = getattr(item, "text_content", None) or ""
            role = getattr(item, "role", "") or ""
            if text:
                # `t` = segundos desde que empezó la llamada. Sin esto el registro
                # dice QUÉ se dijo pero no CUÁNDO, así que no se puede demostrar
                # ninguna latencia. Con él salen las dos cifras que importan:
                # el `t` del primer turno del agente es el tiempo hasta la primera
                # palabra (el arranque en frío), y la resta entre turnos seguidos
                # es lo que el llamante espera tras hablar.
                # Va dentro de `transcript`, que es jsonb, para no tocar el esquema.
                transcript.append({
                    "role": str(role),
                    "text": str(text),
                    "t": round(time.monotonic() - started_mono, 2),
                })
        except Exception:  # noqa: BLE001 — never let logging break the call
            pass

    # Per-turn latency: emit one `[LATENCY]` JSON line per metrics event so a log
    # parser (evals/latency.py) can report p50/p95 per phase and flag the transfer
    # whisper turn. Print-only, fully guarded — never touches the call flow.
    @session.on("metrics_collected")
    def _on_metrics(ev) -> None:  # noqa: ANN001 (livekit event payload)
        try:
            m = ev.metrics
            fields = {
                k: round(v, 4)
                for k in ("end_of_utterance_delay", "transcription_delay",
                          "ttft", "ttfb", "duration")
                if isinstance((v := getattr(m, k, None)), (int, float))
            }
            if fields:
                print("[LATENCY] " + json.dumps(
                    {"kind": type(m).__name__, **fields}, separators=(",", ":")))
        except Exception:  # noqa: BLE001 — metrics are a nice-to-have, never break the call
            pass

    async def _write_call_log() -> None:
        # Only a telephony room is a call. The old guard named ONE harness
        # ("webtest-", the dashboard tester) and let every other one through, so
        # 19 of the 78 rows in the table were my own smoke rooms (smoke-*,
        # siptest*, warmup-test-*): no caller, 167 TTS characters of greeting,
        # zero model tokens. They were counted as calls with an empty transcript,
        # which is what made the transcript look broken when it was not.
        # The test is the SAME prefixes the caller is parsed from above, so
        # the two cannot drift; if LiveKit ever renames the room, this line says
        # so out loud in worker.log instead of dropping calls in silence.
        # "out_" es una saliente y SI es una llamada: sin esta fila el panel del
        # cliente no la ensena y, peor, `atarTelefono()` no puede comprobar que el
        # numero es suyo, que es justo para lo que se marco.
        if not (call_room_name or "").startswith(("call_", "out_")):
            print(f"[CALLLOG] skip {call_room_name!r}: not a telephony room, no row written")
            return

        # Real per-provider usage (not a transcript-length estimate) — see
        # AgentSession.usage in livekit-agents' metrics/usage.py.
        tts_characters = tts_audio_seconds = stt_audio_seconds = 0
        llm_input_tokens = llm_output_tokens = 0
        try:
            for u in session.usage.model_usage:
                if u.type == "tts_usage":
                    tts_characters += u.characters_count
                    tts_audio_seconds += u.audio_duration
                elif u.type == "stt_usage":
                    stt_audio_seconds += u.audio_duration
                elif u.type == "llm_usage":
                    llm_input_tokens += u.input_tokens
                    llm_output_tokens += u.output_tokens
        except Exception:  # noqa: BLE001 — usage is a nice-to-have, never break shutdown
            pass

        await asyncio.to_thread(
            save_call_log,
            room=call_room_name,
            caller=caller,
            started_at=started_at,
            ended_at=datetime.now(timezone.utc).isoformat(),
            duration_seconds=int(time.monotonic() - started_mono),
            turns=len(transcript),
            branch=state.branch,
            nombre=state.nombre,
            # A cuál de NUESTROS números entró. Es quien paga la llamada: el cron
            # de consumo del panel busca al cliente dueño de ese número y le apunta
            # los 0,20 €. Va vacío en una saliente (ahí el tramo SIP es el destino)
            # y en una prueba desde el navegador, y vacío significa "no se cobra".
            dialed=dialed,
            voice_id=ELEVEN_VOICE_ID,
            transcript=transcript,
            tts_characters=tts_characters,
            tts_audio_seconds=tts_audio_seconds,
            stt_audio_seconds=stt_audio_seconds,
            llm_input_tokens=llm_input_tokens,
            llm_output_tokens=llm_output_tokens,
        )

    ctx.add_shutdown_callback(_write_call_log)

    # Calentar la conexión con Anthropic. En frío, la PRIMERA completion tardaba ~18 s
    # (timeout + reintento) y el llamante oía silencio justo tras hablar por primera vez.
    # Esta petición mínima abre TLS y el pool HTTP mientras suena el saludo estático.
    async def _warm_llm() -> None:
        try:
            # DIAGNOSTICO (28-sep): el ttft de los turnos reales es 2,3s, pero este
            # warm-up daba 0,72s desde el MISMO contenedor y con el MISMO modelo. Eso
            # descarta red y modelo. Quedaban dos causas mezcladas: el tamaño del prompt
            # (aquí iba un "hola" pelado) y la contención de CPU (aquí la CPU está libre).
            # Mandando ahora el prompt REAL con la CPU libre, las separamos:
            #   [WARM] ~0,7s  -> el prompt no cuesta nada, los 2,3s son CPU.
            #   [WARM] ~2,3s  -> es el prompt en este entorno, no la CPU.
            warm_ctx = ChatContext()
            warm_ctx.add_message(role="system", content=bundle.instructions_for(start_role))
            warm_ctx.add_message(role="user", content="hola")
            t0 = time.monotonic()
            async with brain.chat(chat_ctx=warm_ctx) as stream:
                async for _ in stream:
                    break
            print(f"[WARM] llm ready in {time.monotonic() - t0:.2f}s "
                  f"(prompt {len(bundle.instructions_for(start_role)):,} chars, cpu libre)")
        except Exception as exc:  # noqa: BLE001 — calentar nunca puede romper la llamada
            print(f"[WARM] llm warmup failed: {exc!r}")

    warm_task = asyncio.create_task(_warm_llm())

    async def _loop_lag_watch() -> None:
        """Mide si el bucle de eventos se queda bloqueado.

        Si VAD y detector de turno saturan la CPU, asyncio no puede atender el socket
        de Anthropic a tiempo y el ttft se infla aunque el token ya haya llegado.
        Pedimos dormir 100 ms y medimos cuánto tardamos de más en despertar: ese
        retraso ES el bloqueo. Solo imprimimos cuando empeora el récord, para no
        llenar el log.
        """
        worst = 0.25
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(0.1)
            lag = time.perf_counter() - t0 - 0.1
            if lag > worst:
                worst = lag
                print(f"[LAG] event loop bloqueado {lag:.2f}s")

    lag_task = asyncio.create_task(_loop_lag_watch())

    async def _stop_lag_watch() -> None:
        lag_task.cancel()

    ctx.add_shutdown_callback(_stop_lag_watch)

    await session.start(agent=agent, room=ctx.room)

    # SALIENTE: esperar el descuelgue antes de saludar.
    #
    # En una llamada ENTRANTE la sala se crea cuando ya han descolgado, asi que
    # el saludo de abajo siempre tiene a alguien al otro lado. En una SALIENTE la
    # sala existe desde el primer tono: si saludamos ahi, el saludo se va al vacio
    # y quien descuelga oye silencio, que es exactamente el fallo que este bloque
    # evita. LiveKit publica el estado del tramo SIP en el atributo
    # "sip.callStatus" del participante: dialing -> ringing -> active (o hangup).
    #
    # Va dentro del `if` a proposito: una entrante no pasa por aqui, asi que su
    # comportamiento no cambia en nada.
    #
    # Antes decia aqui que tenia que ir DESPUES de session.start porque la sala no
    # estaba conectada y `remote_participants` salia vacio. Eso ya no es verdad:
    # el entrypoint conecta al principio (ver su ⚠️). Se queda donde esta porque
    # lo que espera es el DESCUELGUE, no la conexion, y eso tarda lo que tarde la
    # persona.
    if saliente:
        descolgado = False
        limite = time.monotonic() + 60.0
        while time.monotonic() < limite:
            estados = [
                (p.attributes or {}).get("sip.callStatus")
                for p in ctx.room.remote_participants.values()
            ]
            # Sin atributo = no es un tramo SIP (navegador), asi que ya escucha.
            if any(e is None or e == "active" for e in estados):
                descolgado = True
                break
            if estados and all(e == "hangup" for e in estados):
                break
            await asyncio.sleep(0.25)
        if not descolgado:
            print("[SALIENTE] nadie descolgo; se cierra sin gastar ni un caracter de TTS")
            ctx.shutdown(reason="outbound_no_answer")
            return
        print("[SALIENTE] descolgado; saludamos")

    # Saludo PREGRABADO. Medido el 2026-12-17 en una llamada real: el primer
    # `ttfb` de ElevenLabs es 2,75 s y el resto de la llamada baja a 0,13 s. Ese
    # coste es abrir el websocket, se paga una vez y cae justo en el peor momento,
    # el silencio inicial que hace colgar a la gente. El saludo generico es
    # siempre el mismo texto, asi que no hay razon para sintetizarlo cada vez.
    #
    # Solo se usa el fichero si el texto que tocaria decir coincide EXACTO con el
    # que se grabo (audio/saludo-generico-es.txt). Asi, si alguien cambia el
    # nombre del agente o el saludo, vuelve solo al TTS en vez de decir una cosa
    # distinta de la que suena. Cualquier fallo cae al camino de siempre.
    # Mandatory opening turn: STATIC greeting via TTS (no LLM) so the caller ALWAYS
    # hears Lander instantly, even if the first Anthropic completion is slow or times
    # out on a cold start. Covers name + AI disclosure + offer to help. The LLM only
    # kicks in from the caller's first reply onward (with client/recall context).
    # OJO: en la demo `start_role` SIGUE siendo "recepcion" (ver `cribado_direct` arriba);
    # a Cribado se entra por `RecepcionistaCribadoAgent`, no cambiando el rol. Mirar solo
    # `start_role == "cribado"` dejaba la demo con el saludo genérico.
    # El de cliente solo si HAY nombre de empresa. Sin el, el saludo saldria
    # "el asistente de ." y es peor que decir Joblanders.
    empresa_cliente = (getattr(demo, "empresa", None) or "").strip() if demo else ""
    if cribado_direct or start_role == "cribado":
        greeting = GREETING_TEXT_CRIBADO
    elif empresa_cliente:
        greeting = GREETING_TEXT_CLIENTE
    else:
        greeting = GREETING_TEXT
    print(f"[GREETING] cribado={cribado_direct or start_role == 'cribado'} "
          f"start_role={start_role} empresa={empresa_cliente!r}")
    texto_saludo = greeting.format(name=agent_name, empresa=empresa_cliente or "Joblanders")
    audio_saludo = _saludo_grabado(texto_saludo)
    try:
        if audio_saludo is not None:
            print("[GREETING] usando el audio pregrabado")
            await session.say(texto_saludo, audio=audio_saludo, allow_interruptions=True)
        else:
            await session.say(texto_saludo, allow_interruptions=True)
    except Exception as exc:  # noqa: BLE001 — never let the greeting break the call
        print(f"[GREETING] static say failed ({exc!r}); falling back to LLM reply")
        await session.generate_reply(
            instructions=(
                "Da tu primer turno: saluda, di tu nombre, revela claramente que eres "
                "una inteligencia artificial, y pregunta en qué puedes ayudar. Una sola "
                "frase natural, cálida y breve."
            )
        )

    # Ambient background sound (call-center feel). Started AFTER the greeting so it can
    # never delay or hijack the mandatory opening turn — that ordering broke calls once.
    # Fully guarded: if the audio player fails, the conversation continues unaffected.
    try:
        # Sin thinking_sound. Se probó el teclado para tapar el hueco antes de que Lander
        # hable y molesta: suena en CADA turno, justo antes de la voz, y el hueco real ya
        # no es de 3s sino de ~1,9s, así que tapa poco y estorba mucho. El murmullo de
        # oficina sí se queda: es continuo, no marca los turnos y da sensación de sala.
        ambient_vol = float(os.getenv("AMBIENT_SOUND_VOLUME", "0.15"))
        background_audio = BackgroundAudioPlayer(
            ambient_sound=AudioConfig(BuiltinAudioClip.OFFICE_AMBIENCE, volume=ambient_vol),
        )
        await background_audio.start(room=ctx.room, agent_session=session)
    except Exception as exc:  # noqa: BLE001 — background audio is cosmetic, never fatal
        print(f"[BGAUDIO] background audio failed to start ({exc!r}); continuing silent")


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
