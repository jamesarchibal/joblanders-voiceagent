"""Write one call record to Supabase (landeros_calls) at session shutdown.

Mirrors config.py: standard library only, best-effort, never raises. The
dashboard (LanderOS → Llamadas) reads these rows to show transcript, duration,
detected branch and cost inputs, so failures here must never break a live call.
"""

from __future__ import annotations

import json
import os
import urllib.request

SUPABASE_URL = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")

# Approximate provider rates, USD — review/adjust if pricing plans change.
# ElevenLabs Turbo v2.5 (Creator plan-ish), Deepgram Nova-2 streaming,
# Anthropic Claude Haiku 4.5 input/output.
RATE_TTS_PER_1K_CHARS_USD = 0.10
RATE_STT_PER_MIN_USD = 0.0043
RATE_LLM_INPUT_PER_MTOK_USD = 1.00
RATE_LLM_OUTPUT_PER_MTOK_USD = 5.00


def _estimate_cost_usd(
    tts_characters: int | None,
    stt_audio_seconds: float | None,
    llm_input_tokens: int | None,
    llm_output_tokens: int | None,
) -> float | None:
    if not any([tts_characters, stt_audio_seconds, llm_input_tokens, llm_output_tokens]):
        return None
    cost = 0.0
    cost += (tts_characters or 0) / 1000 * RATE_TTS_PER_1K_CHARS_USD
    cost += (stt_audio_seconds or 0) / 60 * RATE_STT_PER_MIN_USD
    cost += (llm_input_tokens or 0) / 1_000_000 * RATE_LLM_INPUT_PER_MTOK_USD
    cost += (llm_output_tokens or 0) / 1_000_000 * RATE_LLM_OUTPUT_PER_MTOK_USD
    return round(cost, 4)


def _post(payload: dict) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/landeros_calls",
        data=data,
        method="POST",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        },
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 (trusted URL)
        return resp.status, ""


def _last9(phone: str | None) -> str:
    """Last 9 digits of a phone (ignores +/00/country prefix + separators)."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else digits


def fetch_prior_calls(
    caller: str | None, dialed: str | None = None, *, limit: int = 3
) -> list[dict]:
    """Best-effort read of this caller's most recent past calls. Never raises.

    Matches by the last 9 digits of the phone (same rule as client matching in
    agent.py), so formatting differences (+34 / 0034 / spaces) still line up.
    Returns the newest `limit` rows (started_at/branch/duration_seconds/transcript)
    so the agent can greet a returning caller with continuity.

    ⚠️ SE FILTRA TAMBIEN POR EL NUMERO AL QUE LLAMARON (`dialed`), y eso no es un
    detalle: sin ese filtro, alguien que llamo a nuestro numero y luego llama al
    recepcionista de un cliente le llega a ESE cliente con lo que nos dijo a
    NOSOTROS, y al reves. Es el mismo fallo que el cobro por caller-ID, pero lo
    que se escapa no es dinero, son conversaciones.

    Sin `dialed` no se recuerda nada. Es a proposito: antes del 12-11-2026 las
    filas no guardaban a quien llamaron, asi que no se pueden atribuir, y
    recordar de mas es peor que no recordar.
    """
    key = _last9(caller)
    did = _last9(dialed)
    if not (SUPABASE_URL and SUPABASE_KEY and key and did):
        return []
    query = (
        f"{SUPABASE_URL}/rest/v1/landeros_calls"
        f"?select=started_at,branch,duration_seconds,transcript"
        f"&caller=like.*{key}"
        f"&dialed9=eq.{did}"
        f"&order=started_at.desc"
        f"&limit={int(limit)}"
    )
    req = urllib.request.Request(
        query,
        method="GET",
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 (trusted URL)
            rows = json.loads(resp.read().decode("utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception as exc:  # noqa: BLE001 — recall is a nice-to-have, never break a call
        print(f"[CALLLOG] fetch_prior_calls failed ({exc!r})")
        return []


def save_call_log(
    *,
    room: str | None,
    caller: str | None,
    started_at: str | None,
    ended_at: str | None,
    duration_seconds: int | None,
    turns: int | None,
    branch: str | None,
    voice_id: str | None,
    transcript: list[dict],
    nombre: str | None = None,
    dialed: str | None = None,
    tts_characters: int | None = None,
    tts_audio_seconds: float | None = None,
    stt_audio_seconds: float | None = None,
    llm_input_tokens: int | None = None,
    llm_output_tokens: int | None = None,
) -> None:
    """Best-effort insert of a call record. Never raises."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        print("[CALLLOG] SUPABASE_URL/KEY not set; skipping call log")
        return

    base_payload = {
        "room": room,
        "caller": caller,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "turns": turns,
        "branch": branch,
        "voice_id": voice_id,
        "transcript": transcript,
    }
    cost_usd = _estimate_cost_usd(tts_characters, stt_audio_seconds, llm_input_tokens, llm_output_tokens)
    # `nombre` y `dialed` van en el payload extendido y no en el base a propósito:
    # son columnas nuevas (2026-11-03 y 2026-11-10) y el reintento de abajo tiene
    # que seguir funcionando contra una base que todavía no las tenga. Perder el
    # nombre es molesto; perder la llamada entera no es aceptable.
    #
    # `dialed` es A CUÁL DE NUESTROS NÚMEROS entró la llamada, y es lo que permite
    # cobrar: la base calcula `dialed9` y el cron de consumo del panel reparte cada
    # llamada al cliente dueño de ese número. Sin esto, repartir por caller-ID
    # cobraría a un cliente las llamadas de otro, así que el cron no cobraba nada.
    extended_payload = {
        **base_payload,
        "nombre": nombre,
        "dialed": dialed,
        "tts_characters": tts_characters,
        "tts_audio_seconds": tts_audio_seconds,
        "stt_audio_seconds": stt_audio_seconds,
        "llm_input_tokens": llm_input_tokens,
        "llm_output_tokens": llm_output_tokens,
        "cost_usd": cost_usd,
    }

    try:
        status, _ = _post(extended_payload)
        print(f"[CALLLOG] saved call ({status}) room={room} turns={turns} dur={duration_seconds}s cost=${cost_usd}")
        return
    except Exception as exc:  # noqa: BLE001 — usage columns may not exist yet; fall back below
        print(f"[CALLLOG] extended insert failed ({exc!r}), retrying with base fields")

    try:
        status, _ = _post(base_payload)
        print(f"[CALLLOG] saved call ({status}) room={room} turns={turns} dur={duration_seconds}s")
    except Exception as exc:  # noqa: BLE001 — degrade gracefully
        print(f"[CALLLOG] save failed ({exc!r})")
