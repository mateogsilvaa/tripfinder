"""Provider Google Flights: todas las aerolineas, sin clave de API.

Google no publica API, pero su buscador acepta la busqueda codificada en el
parametro `tfs` (un protobuf en base64) y **sirve los resultados ya renderizados
en el HTML**. Cada resultado trae un `aria-label` en texto plano con precio,
aerolinea, hora y escalas, que es justo lo que necesitamos; parsear eso es mucho
mas estable que perseguir nombres de clases CSS ofuscados.

Dos detalles que hacen que funcione:

* Sin cookie de consentimiento, Google devuelve el muro de cookies y la pagina
  llega vacia. Se manda una cookie `SOCS` minima (sin identificador de usuario)
  para recibir la version no personalizada.
* El precio que muestra es el **total de ida y vuelta** de esa opcion de ida.

Es scraping de una pagina publica: va con throttle alto y numero de consultas
acotado. Si Google cambia el formato, el provider devuelve lista vacia y el
scan continua con el resto.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from datetime import date
from html import unescape

from .. import cache, rutas_vacias
from ..config import Route
from ..models import FlightOffer
from ..util import LimitePeticiones, get_text, hay_sigilo, throttle
from . import links
from .base import FlightProvider, register

log = logging.getLogger("tripfinder")

URL = "https://www.google.com/travel/flights"
# Consentimiento no personalizado. No lleva identificador de usuario.
CONSENT_COOKIE = "SOCS=CAESEwgDEgk0ODE3Nzk3MjQaAmVzIAEaBgiA_LyaBg"

LABEL_RE = re.compile(r'aria-label="([^"]{40,1200})"')
CARD_RE = re.compile(r'<li\b[^>]*\bclass="[^"]*\bpIav2d\b[^"]*"[^>]*>', re.IGNORECASE)
TAGS_RE = re.compile(r"<[^>]+>")
CARD_PRICE_RE = re.compile(r"(\d[\d.]*(?:,\d{1,2})?)\s*(?:€|EUR\b)")
CARD_TIME_RE = re.compile(r"(\d{1,2}:\d{2})")
CARD_AIRLINE_RE = re.compile(r"\d{1,2}:\d{2} el \w+, \d+ \w+ ([A-Za-zÀ-ÿ][\wÀ-ÿ',.\- ]{2,40}?) \d+\s*h")
PRICE_RE = re.compile(r"(?:A partir de|Desde)\s+(\d[\d.]*(?:,\d{1,2})?)\s*(?:euros?|€|EUR\b)", re.IGNORECASE)
SIN_VUELOS = re.compile(
    r">\s*(?:No (?:se han encontrado|se encontraron|hay) vuelos\b|No hay resultados\b)", re.IGNORECASE
)
VERIFICACION = re.compile(
    r'<title[^>]*>\s*(?:Verifying|Antes de (?:ir|continuar)|Before you continue)|'
    r'unusual traffic|id="captcha-form"|Verifying your request', re.IGNORECASE
)
# Google alterna varias formas de nombrar la compania y antes solo se cogian
# dos: las etiquetas de "Vuelo de X y Y" o "con X" se quedaban en "Varias", y
# entonces easyJet o Vueling perdian su enlace de reserva propio.
AIRLINE_RE = re.compile(
    r"(?:Vuelos? directos? de|Vuelos? (?:de|con|operados? por|operado por))\s+([^.]+?)\."
)
# "Air France. Operado por HOP!." -> nos quedamos con quien vende el billete.
OPERADO_RE = re.compile(r"\s*Operad[oa]s? por\s+[^.]+\.?$", re.IGNORECASE)
# "Vuelo con 1 escala de British Airways" cuela el numero de escalas dentro del
# nombre de la compania, y entonces no casa con ningun enlace de reserva.
ESCALAS_PREFIJO_RE = re.compile(r"^\s*(?:\d+\s+)?escalas?\s+(?:de|con)\s+", re.IGNORECASE)
TIME_RE = re.compile(r"Sale de .*? a la[s]? (\d{1,2}:\d{2})", re.IGNORECASE)
ARRIVE_RE = re.compile(r"Llega a .*? a la[s]? (\d{1,2}:\d{2})", re.IGNORECASE)
STOPS_RE = re.compile(r"(\d+)\s+escalas?\b", re.IGNORECASE)
DIRECTO_RE = re.compile(r"\b(?:directos?|sin escalas?)\b", re.IGNORECASE)


def _escalas(texto: str) -> int | None:
    m = STOPS_RE.search(texto)
    if m:
        return int(m[1])
    return 0 if DIRECTO_RE.search(texto) else None


# --- codificacion del parametro tfs (protobuf a mano, sin dependencias) -----
def _varint(n: int) -> bytes:
    out = b""
    while True:
        byte, n = n & 0x7F, n >> 7
        out += bytes([byte | 0x80]) if n else bytes([byte])
        if not n:
            return out


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _string(field: int, value: str) -> bytes:
    raw = value.encode()
    return _tag(field, 2) + _varint(len(raw)) + raw


def _message(field: int, payload: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(payload)) + payload


def _int(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def build_tfs(origin: str, destination: str, out_date: str, in_date: str, adults: int = 1) -> str:
    """Codifica la busqueda como espera Google: campo 3 = cada trayecto."""

    def leg(day: str, frm: str, to: str) -> bytes:
        return _string(2, day) + _message(13, _string(2, frm)) + _message(14, _string(2, to))

    body = _message(3, leg(out_date, origin, destination))
    body += _message(3, leg(in_date, destination, origin))
    body += b"".join(_int(8, 1) for _ in range(adults))  # 8 = pasajeros
    body += _int(9, 1)  # 9 = clase turista
    body += _int(19, 1)  # 19 = ida y vuelta
    return base64.b64encode(body).decode().rstrip("=")


def _limpia_aerolinea(nombre: str) -> str:
    """"Vuelo con 1 escala de Iberia. Operado por Air Nostrum" -> "Iberia"."""
    limpio = OPERADO_RE.sub("", (nombre or "").strip())
    limpio = ESCALAS_PREFIJO_RE.sub("", limpio)
    return limpio.strip(" .,")[:40] or "Varias"


def _bloqueada(html: str) -> bool:
    """Google contestando con el muro de consentimiento o con un captcha.

    Antes esto se traducia en "no hay vuelos" y parecia que la ruta estaba
    vacia; conviene distinguirlo de un resultado de verdad.
    """
    if len(html) < 20000:
        return True
    return bool(VERIFICACION.search(html))


# El reloj monotónico cubre este proceso aunque no se pueda escribir la
# caché. Los demás pasos del barrido leen la fecha de reanudación del disco.
_MURO_HASTA = 0.0

# Lo ya preguntado en este proceso. Tambien de modulo: el barrido levanta un
# provider por busqueda guardada, y dos cuentas que siguen el mismo destino el
# mismo finde pedian la misma pagina de 2,5 MB dos veces. Un barrido dura media
# hora: la respuesta de hace diez minutos sigue siendo la de ahora.
_MEMORIA: dict[tuple, list[FlightOffer] | None] = {}
# Tope por si un dia el barrido se hace mucho mas largo. Cada entrada son seis
# ofertas: mil entradas son unos pocos MB.
_MEMORIA_MAX = 1000


def _clave(recuerdo: tuple) -> str:
    """La consulta, como texto, para poder buscarla en disco."""
    origen, dest, ida, vuelta, adultos = recuerdo
    return f"google:v2:{origen}:{dest}:{ida.isoformat()}:{vuelta.isoformat()}:{adultos}"


def _castigo_activo() -> float:
    """Segundos que faltan del descanso, o 0 si se puede preguntar."""
    return max(cache.pausa("google"), _MURO_HASTA - time.monotonic())


def _castigar(segundos: float) -> None:
    global _MURO_HASTA
    _MURO_HASTA = max(_MURO_HASTA, time.monotonic() + segundos)
    cache.pausar("google", segundos)


def _tarjetas(html: str) -> list[str]:
    """Trocea la pagina por resultados.

    Cortar en el primer </li> parecia lo natural y era el fallo: las tarjetas
    llevan listas anidadas dentro, asi que se quedaba media tarjeta y el precio
    se perdia (visto en MAD-STR, con 18 vuelos de SWISS y Lufthansa invisibles).
    Se corta por el comienzo del siguiente resultado.
    """
    partes = CARD_RE.split(html)
    return partes[1:] if len(partes) > 1 else []


@register("google_flights")
class GoogleFlightsProvider(FlightProvider):
    def __init__(self, search_cfg):
        super().__init__(search_cfg)
        self.gcfg = search_cfg.get("google", {}) or {}
        # El CLI lo rellena con los destinos que ya ha encontrado el resto de
        # providers, para no disparar consultas a ciegas contra todo el mapa.
        self.shortlist: list[tuple[str, date, date]] = []
        self.names: dict[str, tuple[str, str]] = {}  # IATA -> (ciudad, pais)
        # Tope de consultas. El scan automatico usa el del YAML; la busqueda a
        # mano lo sube, porque es una sola tirada y ahi si compensa barrer.
        self.limite: int | None = None
        self.bloqueado = False
        self.paginas_vacias = 0
        # Muros seguidos. Google no dice "vas muy rapido": sirve una pagina de
        # 4 kB y calla, asi que hay que contarlas para saber cuando parar.
        self.muros_seguidos = 0
        # Si la ultima consulta se topo con un muro. Lo mira `search` para no
        # apuntar como "ruta sin vuelos" lo que en realidad es "no nos contestan".
        self.ultimo_muro = False
        self.incompleta = False
        # Lo mismo preguntado dos veces en el mismo barrido —dos cuentas que
        # siguen el mismo destino, el mismo finde— vale la primera respuesta.
        self.memoria = _MEMORIA
        self.stats = {
            "consultas": 0,
            "tarifas": 0,
            "saltadas": 0,   # rutas que ya sabiamos vacias
            "pausadas": 0,   # sin respuesta en caché durante un descanso
            "repetidas": 0,  # servidas de memoria
            "muros": 0,
            "incompletas": 0,  # portada, carga pendiente o formato no reconocido
            "errores": 0,
            "sin_vuelos": 0,
        }

    def _tope(self) -> int:
        """Cuantas companias distintas se guardan de cada consulta.

        Eran 4 y se quedaban fuera las low cost cuando la ruta la copan tres
        tradicionales: con 6 caben easyJet o Transavia sin disparar el tamano
        del JSON, porque el resto se fusiona luego como alternativa.
        """
        return int(self.gcfg.get("airlines_per_query", 6))

    def _sondas_vacias(self) -> int:
        """Cuantas ventanas en blanco seguidas antes de dejar ese destino.

        Dos. Si Madrid-Tartu no da nada ni en el finde que viene ni en el
        siguiente, las diez ventanas que quedan tampoco van a dar nada: no hay
        ruta. Con una sola sonda seria demasiado facil confundir "esa semana no
        vuela" con "ahi no se vuela".
        """
        return max(1, int(self.gcfg.get("sondas_vacias", 2)))

    def _tope_muros(self) -> int:
        """Muros seguidos antes de dejar a Google en paz hasta el barrido que viene."""
        return max(1, int(self.gcfg.get("tope_muros", 4)))

    def search(self, route: Route) -> list[FlightOffer]:
        pairs = self.shortlist
        if not pairs:
            log.info("Google Flights: sin destinos que comprobar para %s", route.origin)
            return []

        queda = _castigo_activo()
        self.bloqueado = bool(queda)
        muros_previos = self.paginas_vacias
        if queda:
            # Otra busqueda de este mismo barrido ya se comio el muro. Insistir
            # ahora no trae ni una tarifa y alarga el castigo para las demas.
            log.warning(
                "Google sigue capado (%.0f s de descanso): esta tanda se salta sus consultas",
                queda,
            )

        solo_cache = bool(cache.pausa("google:lectura"))
        cuaderno = rutas_vacias.cuaderno()
        max_queries = self.limite or int(self.gcfg.get("max_queries", 20))
        offers: list[FlightOffer] = []
        # El presupuesto cuenta CONSULTAS, no candidatas. Antes era `pairs[:40]`
        # y las que se saltaban se perdian: ahorrar cuarenta paginas de Tartu no
        # servia para mirar cuarenta fechas mas de Tallin, solo para terminar
        # antes. Ahora lo ahorrado se gasta en lo que si vuela.
        sondas: dict[str, int] = {}
        blancos: dict[str, int] = {}
        consultas = 0
        saltadas = 0
        fallos_seguidos = 0
        for dest, out_date, in_date in pairs:
            if consultas >= max_queries:
                break
            if self.bloqueado or solo_cache:
                # La pausa se aplica a la red. Una tarifa ya leída para estas
                # fechas y este grupo sigue sirviendo aunque falle otra ruta.
                anteriores = self._en_cache(self._recuerdo(route, dest, out_date, in_date))
                if anteriores is None:
                    self.stats["pausadas"] += 1
                else:
                    consultas += 1
                    self.stats["incompletas"] += int(self.incompleta)
                    offers.extend(anteriores)
                continue
            # Una ruta que lleva barridos sin dar un precio se mira, pero una
            # vez: lo justo para enterarnos el dia que exista.
            if blancos.get(dest, 0) >= self._sondas_vacias() or (
                sondas.get(dest, 0) >= 1 and cuaderno.vacia(route.origin, dest)
            ):
                self.stats["saltadas"] += 1
                saltadas += 1
                continue
            sondas[dest] = sondas.get(dest, 0) + 1
            consultas += 1
            self.incompleta = False
            repetidas = self.stats["repetidas"]
            try:
                encontradas = self._one_search(route, dest, out_date, in_date)
            except Exception as exc:  # noqa: BLE001 - una consulta fallida no tumba el scan
                log.warning("Google Flights %s %s: %s", dest, out_date, exc)
                self.stats["errores"] += 1
                self.incompleta = True
                encontradas = []
            else:
                if self.incompleta:
                    self.stats["incompletas"] += 1
            if self.incompleta:
                # Una portada guardada en otro paso no es un fallo nuevo.
                # Releerla nunca debe alargar el descanso de la fuente.
                if self.stats["repetidas"] > repetidas:
                    continue
                fallos_seguidos += 1
                if fallos_seguidos >= int(self.gcfg.get("tope_incompletas", 6)):
                    log.warning("Google: %d respuestas seguidas sin resultados legibles", fallos_seguidos)
                    solo_cache = True
                    cache.pausar("google:lectura", float(self.gcfg.get("descanso_segundos", 600)))
                continue
            fallos_seguidos = 0
            if encontradas:
                offers += encontradas
                blancos[dest] = 0
                cuaderno.apuntar_viva(route.origin, dest)
            elif not self.ultimo_muro:
                # En blanco, pero la pagina era buena: eso si es una ruta sin
                # vuelos. Una pagina de muro no cuenta, o acabariamos apuntando
                # media Europa como vacia el dia que nos capen.
                self.stats["sin_vuelos"] += 1
                blancos[dest] = blancos.get(dest, 0) + 1

        # Lo que ha terminado el barrido sin un solo precio, al cuaderno.
        for dest, veces in blancos.items():
            if veces >= self._sondas_vacias():
                cuaderno.apuntar_vacia(route.origin, dest)

        self.stats["consultas"] += consultas
        self.stats["tarifas"] += len(offers)
        # Cuantos DESTINOS distintos, no solo cuantas consultas: es lo que
        # separa el barrido de madrugada del diario, y sin verlo en el log no
        # hay forma de saber si de verdad recorrio el mapa entero (#35).
        log.info(
            "Google Flights %s: %d tarifas en %d consultas sobre %d destinos"
            " (%d candidatas saltadas por ruta sin vuelos)",
            route.origin, len(offers), consultas, len(sondas), saltadas,
        )
        # Paginas vacias en cadena = nos han capado. Es importante que se vea:
        # antes parecia "no hay vuelos" cuando en realidad no nos contestaban.
        muros = self.paginas_vacias - muros_previos
        if consultas >= 5 and muros > consultas * 0.3:
            log.warning(
                "Google devuelve muros en %d de %d consultas: limite de peticiones",
                muros, consultas,
            )
            self.bloqueado = True
            _castigar(float(self.gcfg.get("descanso_segundos", 600)))
        return offers

    def _desde_tarjetas(self, html, route, dest, out_date, in_date, url, nights) -> list[FlightOffer]:
        """Lee el texto visible de cada resultado cuando falta la etiqueta."""
        ofertas = []
        for card in _tarjetas(html):
            # La ultima tarjeta va seguida del pie y de los scripts de la
            # pagina. No recoger una cifra que no pertenezca a ese vuelo.
            nivel = 1
            for li in re.finditer(r"</?li\b[^>]*>", card):
                nivel += -1 if li[0].startswith("</") else 1
                if not nivel:
                    card = card[:li.start()]
                    break
            texto = " ".join(unescape(TAGS_RE.sub(" ", card)).split())
            precio = CARD_PRICE_RE.search(texto)
            horas = CARD_TIME_RE.findall(texto)
            if not (precio and horas):
                continue
            aero = CARD_AIRLINE_RE.search(texto)
            aerolinea = _limpia_aerolinea(aero.group(1)) if aero else "Varias"
            adultos = max(1, int(self.cfg.get("adults", 1)))
            enlace_aero, etiqueta_aero = links.por_aerolinea(
                aerolinea, route.origin, dest, out_date.isoformat(), in_date.isoformat(), adultos
            )
            oferta = FlightOffer(
                provider="google",
                origin=route.origin,
                origin_name=route.origin_name,
                destination=dest,
                destination_name=self.names.get(dest, (dest, ""))[0],
                destination_country=self.names.get(dest, ("", ""))[1],
                depart_date=out_date.isoformat(),
                depart_time=horas[0].zfill(5),
                arrive_time=(horas[1].zfill(5) if len(horas) > 1 else ""),
                return_date=in_date.isoformat(),
                nights=nights,
                price=round(float(precio.group(1).replace(".", "").replace(",", ".")), 2),
                airline=aerolinea,
                stops=_escalas(texto),
                adults=adultos,
                deep_link=url,
                airline_link=enlace_aero,
                airline_link_label=etiqueta_aero,
            )
            ofertas.append(oferta)
        return ofertas

    def _descargar(self, tfs: str, dest: str, out_date: date) -> str | None:
        """La pagina de esa busqueda, o None si lo que llega es un muro.

        Cuando Google capa, no lo dice: sirve una pagina de 4 kB y calla. Ante
        un muro se espera —cada vez mas— y se reintenta UNA vez con sigilo, que
        es lo unico que a veces lo salta. El reintento solo se hace si Scrapling
        esta instalado: sin el, `stealth=True` repite la misma peticion con
        requests, y eso no es reintentar, es insistir.
        """
        params = {"tfs": tfs, "curr": "EUR", "hl": "es", "gl": "ES"}
        cabeceras = {"Cookie": CONSENT_COOKIE}
        try:
            html = get_text(URL, params=params, headers=cabeceras, timeout=40, parar_si_limite=True)
        except LimitePeticiones as exc:
            self.stats["muros"] += 1
            self.paginas_vacias += 1
            self.bloqueado = True
            _castigar(max(exc.espera, float(self.gcfg.get("descanso_segundos", 600))))
            log.warning("Google Flights: %s, se suspenden las peticiones", exc)
            return None
        if not _bloqueada(html):
            self.muros_seguidos = 0
            return html

        self.paginas_vacias += 1
        self.stats["muros"] += 1
        self.muros_seguidos += 1
        if VERIFICACION.search(html):
            # Una solicitud explicita de verificacion cierra esta tanda.
            self.bloqueado = True
            _castigar(float(self.gcfg.get("descanso_segundos", 600)))
            return None
        espera = min(60.0, 5.0 * (2 ** (self.muros_seguidos - 1)))
        log.warning(
            "Google %s %s: muro (%d seguido), se espera %.0f s",
            dest, out_date, self.muros_seguidos, espera,
        )
        time.sleep(espera)
        if hay_sigilo():
            try:
                html = get_text(URL, params=params, headers=cabeceras, timeout=40, stealth=True)
            except Exception as exc:  # noqa: BLE001 - el sigilo es un extra, no un requisito
                log.warning("Google %s: el reintento con sigilo fallo (%s)", dest, exc)
            else:
                if not _bloqueada(html):
                    log.info("Google %s: el sigilo paso el muro", dest)
                    self.muros_seguidos = 0
                    return html

        # Insistir contra un muro es lo que alarga el castigo: a partir de aqui
        # se deja a Google en paz hasta el barrido que viene.
        if self.muros_seguidos >= self._tope_muros():
            descanso = float(self.gcfg.get("descanso_segundos", 600))
            log.warning(
                "Google lleva %d muros seguidos: no se le pregunta en %.0f minutos",
                self.muros_seguidos, descanso / 60,
            )
            _castigar(descanso)
            self.bloqueado = True
        return None

    def _recuerdo(self, route: Route, dest: str, out_date: date, in_date: date) -> tuple:
        return route.origin, dest, out_date, in_date, max(1, int(self.cfg.get("adults", 1)))

    def _en_cache(self, recuerdo: tuple) -> list[FlightOffer] | None:
        """None si falta la consulta. Una lista vacía puede ser una respuesta conocida."""
        # Lo mismo preguntado dos veces en el mismo barrido: dos cuentas
        # siguiendo el mismo destino el mismo finde eran dos descargas de 2,5 MB.
        self.incompleta = False
        if recuerdo in self.memoria:
            self.stats["repetidas"] += 1
            self.ultimo_muro = False
            anteriores = self.memoria[recuerdo]
            self.incompleta = anteriores is None
            return [FlightOffer.from_dict(o.to_dict()) for o in anteriores or []]

        # Y si no lo ha preguntado ESTE proceso, quiza lo pregunto el anterior:
        # el barrido arranca `scan-flights` y despues `watch run`, minutos
        # despues y en el mismo runner.
        guardado = cache.leer(_clave(recuerdo))
        if guardado == {"incompleta": True}:
            self.stats["repetidas"] += 1
            self.ultimo_muro = False
            self.incompleta = True
            return []
        if isinstance(guardado, list):
            try:
                ofertas = [FlightOffer.from_dict(d) for d in guardado]
            except (TypeError, ValueError, KeyError, AttributeError):
                return None
            self.stats["repetidas"] += 1
            self.ultimo_muro = False
            if len(self.memoria) < _MEMORIA_MAX:
                self.memoria[recuerdo] = ofertas
            return [FlightOffer.from_dict(o.to_dict()) for o in ofertas]
        return None

    def _one_search(self, route: Route, dest: str, out_date: date, in_date: date) -> list[FlightOffer]:
        recuerdo = self._recuerdo(route, dest, out_date, in_date)
        anteriores = self._en_cache(recuerdo)
        if anteriores is not None:
            return anteriores
        adultos = recuerdo[-1]
        throttle("google", float(self.gcfg.get("min_interval_seconds", 4)))
        tfs = build_tfs(route.origin, dest, out_date.isoformat(), in_date.isoformat(), adultos)
        url = f"{URL}?tfs={tfs}&curr=EUR&hl=es&gl=ES"
        html = self._descargar(tfs, dest, out_date)

        # Aqui NO se filtra por hora a proposito. Aplicar la franja de la
        # escapada (15:00-22:00) descartaba a Iberia, Vueling o TAP solo por
        # volar de mañana, y dejaba a Ryanair ganando siempre por descarte.
        # Que salga en el listado lo decide despues el scoring; aunque no sea
        # la ganadora, la tarifa queda como alternativa de esa ruta y fecha.
        nights = (in_date - out_date).days

        # Una pagina de 4 kB no es una ruta sin vuelos, es una puerta cerrada.
        # Se distingue para no apuntar la ruta como vacia por culpa del muro.
        self.ultimo_muro = html is None
        if html is None:
            return []

        vuelos: dict[tuple, FlightOffer] = {}
        for cruda in LABEL_RE.findall(html):
            label = " ".join(unescape(cruda).split())
            price_m, time_m = PRICE_RE.search(label), TIME_RE.search(label)
            if not (price_m and time_m):
                continue

            hora = time_m.group(1).zfill(5)  # "9:00" -> "09:00"

            airline_m = AIRLINE_RE.search(label)
            airline = _limpia_aerolinea(airline_m.group(1)) if airline_m else "Varias"
            # easyJet, Vueling o Transavia salen aqui pero se reservan en su
            # web: el enlace de Google sirve para mirar, no para comprar.
            enlace_aero, etiqueta_aero = links.por_aerolinea(
                airline, route.origin, dest, out_date.isoformat(), in_date.isoformat(), adultos
            )

            offer = FlightOffer(
                provider="google",
                origin=route.origin,
                origin_name=route.origin_name,
                destination=dest,
                destination_name=self.names.get(dest, (dest, ""))[0],
                destination_country=self.names.get(dest, ("", ""))[1],
                depart_date=out_date.isoformat(),
                depart_time=hora,
                arrive_time=(ARRIVE_RE.search(label).group(1).zfill(5)
                             if ARRIVE_RE.search(label) else ""),
                return_date=in_date.isoformat(),
                nights=nights,
                price=round(float(price_m.group(1).replace(".", "").replace(",", ".")), 2),
                airline=airline,
                stops=_escalas(label),
                adults=adultos,
                deep_link=url,
                airline_link=enlace_aero,
                airline_link_label=etiqueta_aero,
            )

            clave = (airline.casefold(), hora, offer.stops)
            previa = vuelos.get(clave)
            if previa is None or offer.price < previa.price:
                vuelos[clave] = offer

        # Algunas tarjetas carecen de etiqueta, incluso en la misma pagina.
        # Una etiqueta reconocida tiene prioridad sobre el texto visible.
        horarios = {(o.depart_time, o.price) for o in vuelos.values()}
        for o in self._desde_tarjetas(html, route, dest, out_date, in_date, url, nights):
            if o.airline == "Varias" and (o.depart_time, o.price) in horarios:
                continue
            vuelos.setdefault((o.airline.casefold(), o.depart_time, o.stops), o)

        # El tope es de compañias. Mantener sus salidas de mañana y tarde
        # permite aplicar la franja solicitada incluso si no es la mas barata.
        companias: set[str] = set()
        ofertas = []
        for vuelo in sorted(vuelos.values(), key=lambda o: o.price):
            nombre = vuelo.airline.casefold()
            if vuelo.price > 0 and (nombre in companias or len(companias) < self._tope()):
                companias.add(nombre)
                ofertas.append(vuelo)
        if not ofertas and not SIN_VUELOS.search(html):
            # Un HTTP 200 puede ser solo la portada. Recordamos el fallo para
            # no repetirlo en este barrido, nunca como ruta sin vuelos.
            self.incompleta = True
            if len(self.memoria) < _MEMORIA_MAX:
                self.memoria[recuerdo] = None
            cache.guardar(_clave(recuerdo), {"incompleta": True})
            return []
        return self._recordar(recuerdo, ofertas)

    def _recordar(self, recuerdo: tuple, ofertas: list[FlightOffer]) -> list[FlightOffer]:
        """Guarda la respuesta y devuelve copias.

        Copias y no las mismas: al volver, cada oferta la puntua y la retoca
        quien la pidio, y dos busquedas compartiendo objeto se pisarian el
        `score` y el nombre del destino.
        """
        if len(self.memoria) < _MEMORIA_MAX:
            self.memoria[recuerdo] = [FlightOffer.from_dict(o.to_dict()) for o in ofertas]
        cache.guardar(_clave(recuerdo), [o.to_dict() for o in ofertas])
        return ofertas
