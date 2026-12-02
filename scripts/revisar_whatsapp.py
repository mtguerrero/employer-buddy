"""Revisa que todo esté listo para probar el bot desde WhatsApp. No muestra tokens ni claves.

Uso (desde la carpeta del proyecto, con la API web y el túnel ya arrancados):
    uv run python scripts/revisar_whatsapp.py
    uv run python scripts/revisar_whatsapp.py --enviar   # además te manda un mensaje de prueba
"""

import re
import secrets
import sys
from urllib.parse import urlparse

import httpx
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from employer_buddy.config import get_settings
from employer_buddy.db import get_engine
from employer_buddy.whatsapp import WhatsAppClient, _api

LOCAL = "http://localhost:8000"
problems = 0


def ok(text: str) -> None:
    print(f"  ✓ {text}")


def fail(text: str, hint: str = "") -> None:
    global problems
    problems += 1
    print(f"  ✗ {text}")
    if hint:
        print(f"    → {hint}")


def check_env(s) -> None:
    print("1. Archivo .env")
    for name in (
        "anthropic_api_key",
        "whatsapp_token",
        "whatsapp_phone_number_id",
        "whatsapp_app_secret",
        "whatsapp_verify_token",
    ):
        if getattr(s, name):
            ok(f"{name.upper()} tiene valor")
        else:
            fail(f"{name.upper()} está vacío")

    numbers = s.allowed_number_set
    if not numbers:
        fail("ALLOWED_NUMBERS está vacío", "Pon tu celular con indicativo, sin + ni espacios.")
    for n in numbers:
        if re.fullmatch(r"\d{10,15}", n):
            ok(f"ALLOWED_NUMBERS incluye …{n[-4:]}")
        else:
            fail(f"ALLOWED_NUMBERS tiene un valor raro: {n!r}", "Solo dígitos, ej. 573001112233.")

    url = urlparse(s.public_base_url)
    if url.scheme == "https" and url.hostname not in ("localhost", "127.0.0.1"):
        ok(f"PUBLIC_BASE_URL es {s.public_base_url}")
    else:
        fail(
            f"PUBLIC_BASE_URL es {s.public_base_url}",
            "Pon la dirección https://….trycloudflare.com que muestra el túnel; si no, "
            "el enlace de revisión no abrirá en tu celular.",
        )


def check_db() -> None:
    print("2. Base de datos")
    try:
        with get_engine().connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()
    except Exception as exc:  # noqa: BLE001 - se muestra el error tal cual
        fail(f"No pude conectarme: {exc.__class__.__name__}", "¿Está corriendo PostgreSQL?")
        return
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    if current == head:
        ok("Conectada y con todas las migraciones")
    else:
        fail("Faltan migraciones", "Corre: uv run alembic upgrade head")


def check_meta(s, http: httpx.Client) -> bool:
    print("3. Meta (WhatsApp Cloud API)")
    try:
        r = http.get(
            _api(s, s.whatsapp_phone_number_id),
            params={"fields": "display_phone_number,verified_name"},
            headers={"Authorization": f"Bearer {s.whatsapp_token}"},
        )
    except httpx.HTTPError as exc:
        fail(f"No pude llegar a Meta: {exc.__class__.__name__}", "Revisa tu conexión a internet.")
        return False
    if r.status_code == 200:
        data = r.json()
        ok(f"Token válido; número del bot: {data.get('display_phone_number')}")
        return True
    message = r.json().get("error", {}).get("message", r.text[:200]) if r.content else ""
    hint = "Genera un token nuevo en WhatsApp > API Setup (el temporal dura 24 horas)."
    if r.status_code == 400 and "phone" in message.lower():
        hint = "Revisa WHATSAPP_PHONE_NUMBER_ID (es el ID, no el número de teléfono)."
    fail(f"Meta respondió {r.status_code}: {message}", hint)
    return False


def check_server(s, http: httpx.Client) -> None:
    print("4. API web y túnel")
    try:
        http.get(f"{LOCAL}/health").raise_for_status()
        ok("La API web responde en localhost:8000")
    except httpx.HTTPError:
        fail("La API web no responde", "Arráncala: uv run uvicorn employer_buddy.main:app")
        return

    challenge = secrets.token_hex(4)
    params = {
        "hub.mode": "subscribe",
        "hub.verify_token": s.whatsapp_verify_token,
        "hub.challenge": challenge,
    }
    r = http.get(f"{LOCAL}/webhook", params=params)
    if r.status_code == 200 and r.text == challenge:
        ok("La API web usa el mismo WHATSAPP_VERIFY_TOKEN del .env")
    else:
        fail(
            "La API web no acepta el WHATSAPP_VERIFY_TOKEN del .env",
            "Reinicia uvicorn: lee el .env solo al arrancar.",
        )

    if not s.public_base_url.startswith("https://"):
        return
    try:
        r = http.get(f"{s.public_base_url}/webhook", params=params)
    except httpx.HTTPError as exc:
        fail(f"El túnel no responde: {exc.__class__.__name__}", "¿Sigue abierto cloudflared?")
        return
    if r.status_code == 200 and r.text == challenge:
        ok("El túnel llega a la API web")
        print(f"    Callback URL para Meta: {s.public_base_url}/webhook")
    else:
        fail(f"El túnel respondió {r.status_code}", "¿La URL del túnel cambió? Actualiza el .env.")


def send_test(s, http: httpx.Client) -> None:
    print("5. Mensaje de prueba")
    to = sorted(s.allowed_number_set)[0]
    try:
        WhatsAppClient(s, http).send_text(to, "Prueba de conexión de Employer Buddy ✅")
        ok(f"Enviado a …{to[-4:]}. Revisa tu WhatsApp.")
    except httpx.HTTPStatusError as exc:
        message = exc.response.json().get("error", {}).get("message", "")
        fail(
            f"Meta no lo envió ({exc.response.status_code}): {message}",
            "Si dice que el número no está permitido, agrégalo y verifícalo en API Setup > To.",
        )


def main() -> None:
    s = get_settings()
    with httpx.Client(timeout=10) as http:
        check_env(s)
        check_db()
        token_ok = bool(s.whatsapp_token and s.whatsapp_phone_number_id) and check_meta(s, http)
        check_server(s, http)
        if "--enviar" in sys.argv and token_ok and s.allowed_number_set:
            send_test(s, http)
    print()
    if problems:
        sys.exit(f"Hay {problems} cosa(s) por corregir.")
    print('Todo listo. Escríbele "Hola" al número de prueba desde tu WhatsApp.')


if __name__ == "__main__":
    main()
