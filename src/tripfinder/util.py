"""Utilidades HTTP compartidas: sesion con reintentos y rate limiting por host."""

from __future__ import annotations

import logging
import re
import time
from contextlib import suppress
from email.utils import parsedate_to_datetime
from typing import Any

import requests

log = logging.getLogger("tripfinder")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 tripfinder/0.1"
)

_last_call: dict[str, float] = {}

# EL CAMBIO A EUROS. Wizz da cada vuelo en la moneda del pais de SALIDA: la ida
# desde Madrid en euros y la vuelta desde Budapest en forintos. Visto desde un
# runner el 28 de septiembre: Budapest -> Madrid «22790.0», que sumado como
# euros hacia de cualquier vuelta de Wizz desde fuera del euro un precio
# imposible, y el viaje se tiraba. Se pasa con el cambio del dia del BCE
# (frankfurter.app, sin clave); si no se puede, ese precio no vale (None), que
# es mejor que sumar forintos como si fueran euros.
_CAMBIOS: dict[str, float] = {}
CAMBIOS_URL = "https://api.frankfurter.app/latest"


def a_euros(importe: float | None, moneda: str | None) -> float | None:
    """El importe en euros, o None si no se sabe pasar."""
    if importe is None:
        return None
    moneda = (moneda or "EUR").upper()
    if moneda == "EUR":
        return float(importe)
    if not _CAMBIOS:
        try:
            datos = get_json(CAMBIOS_URL, params={"from": "EUR"}, throttle_key="cambios", min_interval=0)
            _CAMBIOS.update({k.upper(): float(v) for k, v in (datos.get("rates") or {}).items()})
            _CAMBIOS.setdefault("_", 1.0)  # marca de que ya se pregunto, haya salido o no
        except Exception as exc:  # noqa: BLE001
            log.warning("Sin cambio de moneda (%s): los precios en otra moneda no cuentan", exc)
            _CAMBIOS["_"] = 1.0
    tasa = _CAMBIOS.get(moneda)
    return round(float(importe) / tasa, 2) if tasa else None

# Los registros de Actions de un repositorio publico los lee cualquiera, y aqui
# se escribian las direcciones de cada cuenta ("Aviso enviado ... a ana@...").
# Todo correo que salga por el log o por pantalla pasa antes por aqui.
_CORREO = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def tapar_correos(texto: object) -> str:
    """'ana.perez@gmail.com' -> 'a***@gmail.com'. Se sabe a quien, sin publicarlo."""
    return _CORREO.sub(r"\1***@\2", str(texto))


def clave_buzon(correo: str) -> str:
    """Con que se apunta en `state.json` cuando le toco el ultimo correo a alguien.

    Antes era la direccion tal cual, y `state.json` esta en un repositorio
    publico y ademas se copiaba a Pages. Un hash corto sirve igual para "¿a este
    buzon ya le toco hoy?" y no dice a quien.
    """
    import hashlib

    limpio = str(correo or "").strip().lower()
    return "b-" + hashlib.sha256(limpio.encode("utf-8")).hexdigest()[:16] if limpio else ""


class TaparCorreos(logging.Filter):
    """Filtro de log: tapa los correos del mensaje ya formateado, errores incluidos."""

    def filter(self, record: logging.LogRecord) -> bool:
        mensaje = record.getMessage()
        tapado = tapar_correos(mensaje)
        if tapado != mensaje:
            record.msg, record.args = tapado, ()
        return True


def throttle(key: str, min_interval: float) -> None:
    """Garantiza min_interval segundos entre llamadas con la misma clave."""
    now = time.monotonic()
    wait = min_interval - (now - _last_call.get(key, 0.0))
    if wait > 0:
        time.sleep(wait)
    _last_call[key] = time.monotonic()


def get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 25,
    retries: int = 3,
    throttle_key: str | None = None,
    min_interval: float = 1.0,
) -> Any:
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    last: Exception | None = None
    for attempt in range(retries):
        if throttle_key:
            throttle(throttle_key, min_interval)
        try:
            r = requests.get(url, params=params, headers=h, timeout=timeout)
            if r.status_code == 429:
                time.sleep(3 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001 - se reintenta y luego se propaga
            last = exc
            log.debug("GET %s fallo (intento %d/%d): %s", url, attempt + 1, retries, exc)
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} fallo tras {retries} intentos: {last}")


def _scrapling_text(url: str, params, headers, timeout: int) -> str | None:
    """Descarga con Scrapling si esta instalado.

    Su `Fetcher` habla por curl_cffi imitando el handshake TLS y las cabeceras
    de un Chrome real, que es lo que miran los antibot antes de servirte nada.
    Sigue siendo una peticion HTTP normal: ni abre navegador ni resuelve
    captchas, solo deja de parecer un script. Si no esta instalado, se usa
    requests y el scraper funciona igual (peor, pero funciona).
    """
    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        return None
    try:
        r = Fetcher.get(
            url,
            params=params,
            headers=headers or {},
            stealthy_headers=True,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - se reintenta con requests
        log.warning("Scrapling fallo (%s), se usa requests", exc)
        return None
    if r is None or getattr(r, "status", 0) >= 400:
        log.warning("Scrapling devolvio %s, se usa requests", getattr(r, "status", "?"))
        return None
    return r.html_content


def hay_sigilo() -> bool:
    """Si Scrapling esta instalado de verdad.

    Sin esto, `stealth=True` cuando no esta instalado hace la MISMA peticion con
    requests que la que acaba de fallar: una descarga de 2,5 MB tirada a la
    basura y una peticion mas contra un sitio que ya nos estaba capando. Quien
    reintenta con sigilo tiene que poder preguntar antes si hay sigilo.
    """
    global _SIGILO
    if _SIGILO is None:
        try:
            import scrapling.fetchers  # noqa: F401

            _SIGILO = True
        except ImportError:
            _SIGILO = False
    return _SIGILO


_SIGILO: bool | None = None


class LimitePeticiones(RuntimeError):
    """La fuente pide que paremos. Retry-After admite segundos o una fecha HTTP."""

    def __init__(self, respuesta: requests.Response):
        super().__init__(f"HTTP {respuesta.status_code}")
        valor = respuesta.headers.get("Retry-After", "").strip()
        self.espera = 0.0
        if valor.isascii() and valor.isdigit():
            self.espera = float(valor)
        elif valor:
            with suppress(ValueError, TypeError, OverflowError, OSError):
                self.espera = max(0.0, parsedate_to_datetime(valor).timestamp() - time.time())


def get_text(
    url: str,
    *,
    params=None,
    headers=None,
    timeout: int = 25,
    stealth: bool = False,
    retries: int = 3,
    throttle_key: str | None = None,
    min_interval: float = 0.0,
    parar_si_limite: bool = False,
) -> str:
    """Una pagina, con los mismos reintentos que `get_json`.

    Antes esto era un `requests.get` pelado: un corte de red, un 502 de paso o
    un timeout y la consulta se perdia entera. En el scan eso no es un fallo
    visible, es un destino que desaparece del listado sin que nadie se entere,
    porque el provider se traga la excepcion y sigue con el siguiente.
    """
    h = {"User-Agent": USER_AGENT, "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"}
    h.update(headers or {})

    if stealth:
        texto = _scrapling_text(url, params, headers, timeout)
        if texto:
            return texto

    last: Exception | None = None
    for intento in range(max(1, retries)):
        if throttle_key and min_interval:
            throttle(throttle_key, min_interval)
        try:
            r = requests.get(url, params=params, headers=h, timeout=timeout)
            if parar_si_limite and r.status_code in (403, 429):
                raise LimitePeticiones(r)
            # 429 es "vas muy rapido", no "no existe": se espera y se vuelve.
            if r.status_code == 429:
                time.sleep(3 * (intento + 1))
                continue
            r.raise_for_status()
            return r.text
        except LimitePeticiones:
            raise
        except Exception as exc:  # noqa: BLE001 - se reintenta y luego se propaga
            last = exc
            log.debug("GET %s fallo (intento %d/%d): %s", url, intento + 1, retries, exc)
            time.sleep(1.5 * (intento + 1))
    raise RuntimeError(f"GET {url} fallo tras {retries} intentos: {last}")


def ids_de_dueno(spec: str | None) -> list[str]:
    """Los ids de una cuenta, de la primera a la ultima: `"uid-nuevo,u-1a2b3c4d"`.

    Una cuenta vinculada con una de antes de Firebase es dueña de lo suyo bajo los
    DOS ids: lo que hizo antes lleva el viejo y lo de ahora, el nuevo. El encargo
    los lleva juntos para poder borrar cualquiera de los dos. Crear algo usa solo
    el primero (`primer_dueno`): lo nuevo siempre sale a nombre de la cuenta nueva.
    """
    return [x.strip() for x in str(spec or "").split(",") if x.strip()]


def primer_dueno(spec: str | None) -> str:
    ids = ids_de_dueno(spec)
    return ids[0] if ids else ""
