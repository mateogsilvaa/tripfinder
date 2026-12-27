"""Provider Wizz Air, atacando su propia API.

Es la compania que mas se te escapaba: Google no la devuelve de forma fiable y
en rutas como Bucarest o Sofia es justo la que tiene el precio bueno.

Como funciona, que es lo interesante:

* Wizz publica la version de su API dentro del HTML de su web
  (`https://be.wizzair.com/<version>/Api`). Esa version cambia cada pocas
  semanas, asi que se descubre en cada ejecucion en vez de dejarla fija.
* `asset/map` da el mapa de rutas: que destinos vuela de verdad desde Madrid.
  Sin eso se preguntaria por rutas que no existen.
* `search/timetable` devuelve el precio mas barato de cada dia en una ventana,
  que es exactamente lo que hace falta para buscar chollos. Trae la hora de
  salida pero no la de llegada: esa sale de `search/search`, una vez por ruta
  (ver `duraciones.py`).

La peticion va con curl_cffi imitando el TLS de Chrome (via Scrapling): con
`requests` pelado responde 403.

Y el detalle que lo cambia todo: **hay que tirar las cookies despues de cada
peticion**. Wizz devuelve una cookie de sesion que invalida la siguiente
llamada con `{"handlerError":"InvalidProtocol"}`, asi que reutilizando la
sesion solo contestaba la primera consulta de todo el scan y Wizz aportaba
practicamente nada. Limpiandolas, responden todas.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date, timedelta

from .. import duraciones as dur
from ..config import Route
from ..models import FlightOffer, Leg
from ..util import a_euros, get_text, throttle
from . import links
from .base import FlightProvider, register

log = logging.getLogger("tripfinder")

HOME = "https://www.wizzair.com/en-gb"
VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)/Api")

# Codigos que no son un aeropuerto sino la ciudad entera.
CODIGOS_CIUDAD = {"LON", "MIL", "ROM", "PAR", "MOW", "NYC", "STO", "VEN", "WSW", "GHV"}

_cache: dict[object, object] = {}


def _nombre(iata: str) -> tuple[str, str]:
    """Ciudad y pais. Wizz solo devuelve el codigo, y "OTP" no le dice nada a nadie."""
    from ..routes import _mundial

    return _mundial(iata)


def _importe(vuelo: dict) -> float | None:
    """Lo que cuesta ese dia, o None si Wizz no da precio.

    AQUI ESTABA EL FALLO QUE HACIA QUE UN VIAJE COSTARA SOLO LA IDA. El
    `timetable` devuelve TODOS los dias de la ventana, tambien aquellos en los
    que no vuela o no queda plaza, y esos vienen con el objeto `price` puesto
    pero con el importe a cero o a nulo. Filtrar por "trae precio" los dejaba
    pasar, y despues `(ida + (vuelta or 0))` daba un total que era exactamente
    la tarifa de ida: un viaje de ida y vuelta publicado al precio de la mitad.

    Salia barato, o sea que ganaba el desempate por ruta y se colocaba arriba
    del tablon. Justo los que mas se miran.

    Por eso esto devuelve None y no 0: un cero se suma sin protestar; un None
    hay que mirarlo.
    """
    if not isinstance(vuelo, dict):
        return None
    precio = vuelo.get("price")
    if not isinstance(precio, dict):
        return None
    try:
        importe = float(precio.get("amount") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(importe) or importe <= 0:
        return None
    # Y EN EUROS. Wizz da el precio en la moneda del pais de salida: la vuelta
    # desde Budapest llegaba en forintos («22790.0») y se sumaba como euros.
    return a_euros(importe, precio.get("currencyCode"))


def _sesion():
    """Sesion con huella de Chrome. Sin esto Wizz contesta 403."""
    from curl_cffi import requests as cr

    if "s" not in _cache:
        _cache["s"] = cr.Session(impersonate="chrome")
    return _cache["s"]


def _post(ruta: str, cuerpo: dict, timeout: int = 35):
    """POST a la API tirando la cookie que Wizz deja puesta.

    Sin el `cookies.clear()` la segunda llamada de la sesion ya responde 400.
    """
    s = _sesion()
    try:
        return s.post(f"{_base_url()}{ruta}", json=cuerpo, headers=_cabeceras(), timeout=timeout)
    finally:
        s.cookies.clear()


def _get(ruta: str, timeout: int = 30):
    s = _sesion()
    try:
        return s.get(f"{_base_url()}{ruta}", headers=_cabeceras(), timeout=timeout)
    finally:
        s.cookies.clear()


def _base_url() -> str:
    """Descubre la version viva de la API leyendola de su propia web."""
    if _cache.get("base"):
        return str(_cache["base"])
    html = get_text(HOME, stealth=True, timeout=30)
    version = VERSION_RE.search(html)
    if not version:
        raise RuntimeError("no se encontro la version de la API de Wizz")
    _cache["base"] = f"https://be.wizzair.com/{version.group(1)}/Api"
    log.info("Wizz: API %s", _cache["base"])
    return str(_cache["base"])


def _cabeceras() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.wizzair.com",
        "Referer": "https://www.wizzair.com/",
    }


def destinos_desde(origen: str) -> list[str]:
    """Que destinos vuela Wizz desde ese aeropuerto, segun su mapa de rutas."""
    clave = f"map-{origen}"
    if clave in _cache:
        return list(_cache[clave])  # type: ignore[arg-type]
    r = _get("/asset/map?languageCode=en-gb")
    r.raise_for_status()
    datos = r.json()
    ciudades = datos if isinstance(datos, list) else datos.get("cities")
    if not isinstance(ciudades, list):
        raise ValueError("Wizz devolvió un mapa sin ciudades")
    for c in ciudades:
        if c.get("iata") == origen:
            # El mapa mezcla codigos de ciudad (LON, MIL, ROM, VEN) con los de
            # aeropuerto. Los de ciudad no sirven para pedir precios y ademas
            # salian duplicados en la web ("Milan" y "MIL" como dos destinos).
            destinos = [
                x["iata"]
                for x in c.get("connections", [])
                if x.get("iata") and x["iata"] not in CODIGOS_CIUDAD
            ]
            _cache[clave] = destinos
            log.info("Wizz: %d destinos desde %s", len(destinos), origen)
            return destinos
    _cache[clave] = []
    return []


def _hora(vuelo: dict) -> str:
    """HH:MM del primer vuelo del dia, de `departureDates`; "" si no viene."""
    for d in vuelo.get("departureDates") or []:
        hora = str(d)[11:16]
        if len(hora) == 5 and hora != "00:00":
            return hora
    return ""


def precios_por_dia(
    origen: str, destino: str, desde: date, hasta: date, cfg: dict | None = None
) -> dict[str, dict]:
    """{dia: {price, time, origin, destination, airline, deep_link}}, en el
    sentido origen -> destino, solo los dias con precio de verdad. Lo usa el
    Interrail, que entra por una ciudad y sale por otra: Wizz vuela de Madrid a
    Budapest, Viena o Roma, y sin el ahi solo quedaba Ryanair.

    Solo si Wizz vuela esa ruta (su mapa lo dice): preguntar por una que no
    existe es una llamada perdida y, con esta API, una sesion envenenada."""
    try:
        if destino not in destinos_desde(origen):
            return {}
    except Exception as exc:  # noqa: BLE001 - sin mapa no se pregunta
        log.debug("Wizz mapa %s: %s", origen, exc)
        return {}
    prov = WizzairProvider(cfg or {})
    idas, _ = prov._ventana(Route(origin=origen), destino, desde.isoformat(), hasta.isoformat())
    salida: dict[str, dict] = {}
    for dia, vuelo in idas.items():
        precio = _importe(vuelo)
        if precio is None or not (desde.isoformat() <= dia <= hasta.isoformat()):
            continue
        hora = _hora(vuelo)
        salida[dia] = {
            "price": round(precio, 2),
            "time": hora,
            "arrive": dur.llegada(hora, dur.duraciones().de(origen, destino)),
            "origin": origen,
            "destination": destino,
            "airline": "Wizz Air",
            "deep_link": links.wizzair(origen, destino, dia),
        }
    return salida


def _duracion_tipica(vuelos) -> int | None:
    """La mediana de lo que tardan los vuelos que ha devuelto el buscador.
    Si ese dia hay dos, suelen tardar lo mismo; la mediana aparta un dato raro."""
    minutos = sorted(
        m
        for f in (vuelos if isinstance(vuelos, list) else [])
        if isinstance(f, dict)
        and (m := dur.minutos_de_vuelo(f.get("departureDateTime") or "", f.get("arrivalDateTime") or ""))
    )
    return minutos[len(minutos) // 2] if minutos else None


def _par_de_muestra(idas: dict, vueltas: dict, noches: int, noches_max: int) -> tuple[str, str] | None:
    """Un dia de ida y uno de vuelta que existan, para preguntar al buscador."""
    for iso in sorted(idas):
        salida = date.fromisoformat(iso)
        for n in range(noches, noches_max + 1):
            regreso = (salida + timedelta(days=n)).isoformat()
            if regreso in vueltas:
                return iso, regreso
    primera = min(idas)
    despues = sorted(v for v in vueltas if v > primera)
    return (primera, despues[0]) if despues else None


@register("wizzair")
class WizzairProvider(FlightProvider):
    def __init__(self, search_cfg):
        super().__init__(search_cfg)
        self.sueltos: list[Leg] = []
        self.errores: list[str] = []
        self.limite_alcanzado = False

    def _parcial(self, origen: str) -> None:
        msg = f"Wizz Air no pudo consultar todas las fechas desde {origen}."
        if msg not in self.errores:
            self.errores.append(msg)

    def _tramos(self, route, destino, idas, vueltas):
        """También sirven los días en que Wizz solo tiene uno de los dos vuelos."""
        adultos = max(1, int(self.cfg.get("adults", 1)))
        nombre, pais = _nombre(destino)
        for vuelta, tarifas in ((False, idas), (True, vueltas)):
            a, b = (destino, route.origin) if vuelta else (route.origin, destino)
            for dia, vuelo in tarifas.items():
                importe = _importe(vuelo)
                if not importe:
                    continue
                hora = _hora(vuelo)
                self.sueltos.append(Leg(
                    provider=self.name, airline="Wizz Air", origin=a, destination=b, date=dia,
                    time=hora, arrive=dur.llegada(hora, dur.duraciones().de(a, b)),
                    adults=adultos, price=round(importe * adultos, 2),
                    origin_name=nombre if vuelta else route.origin_name,
                    destination_name=route.origin_name if vuelta else nombre,
                    destination_country="" if vuelta else pais,
                    deep_link=links.wizzair(a, b, dia, "", adultos),
                ))

    def search(self, route: Route) -> list[FlightOffer]:
        self.sueltos = []
        try:
            posibles = destinos_desde(route.origin)
        except Exception as exc:  # noqa: BLE001 - si Wizz cambia algo, el resto sigue
            log.warning("Wizz: no se pudo leer el mapa de rutas (%s)", exc)
            self._parcial(route.origin)
            return []

        pedidos = route.dest_list
        destinos = [d for d in posibles if not pedidos or d in pedidos]
        if not destinos:
            return []

        dias = int(self.cfg.get("days_ahead", 300))
        noches = int(self.cfg.get("nights_min", 2))
        max_dest = int(self.cfg.get("wizz_max_destinations", 20))
        hoy = date.today()

        ofertas: list[FlightOffer] = []
        if 0 < max_dest < len(destinos):
            inicio = (hoy.toordinal() * max_dest) % len(destinos)
            destinos = destinos[inicio:] + destinos[:inicio]
        for destino in destinos[:max_dest]:
            try:
                ofertas += self._ruta(route, destino, hoy, dias, noches)
            except Exception as exc:  # noqa: BLE001
                self._parcial(route.origin)
                log.debug("Wizz %s-%s: %s", route.origin, destino, exc)
        log.info("Wizz %s: %d tarifas", route.origin, len(ofertas))
        dur.guardar()
        return ofertas

    def _ruta(self, route: Route, destino: str, hoy: date, dias: int, noches: int) -> list[FlightOffer]:
        """Precio mas barato por dia de ida y de vuelta, y se casan entre si."""
        # Wizz rechaza con 400 cualquier ventana larga: acepta mes a mes.
        meses = int(self.cfg.get("wizz_months", 4))
        idas: dict[str, dict] = {}
        vueltas: dict[str, dict] = {}
        for i in range(meses):
            desde_d = hoy + timedelta(days=1 + 30 * i)
            hasta_d = min(desde_d + timedelta(days=29), hoy + timedelta(days=dias))
            if desde_d > hasta_d:
                break
            try:
                i_idas, i_vueltas = self._ventana(route, destino, desde_d.isoformat(), hasta_d.isoformat())
            except Exception as exc:  # noqa: BLE001 - conservar los demás meses
                self._parcial(route.origin)
                log.debug("Wizz %s-%s %s: %s", route.origin, destino, desde_d, exc)
                continue
            idas.update(i_idas)
            vueltas.update(i_vueltas)

        self._aprender_duraciones(route.origin, destino, idas, vueltas, noches)
        self._tramos(route, destino, idas, vueltas)
        return self._casar(route, destino, idas, vueltas, noches)

    # -- lo que tarda cada vuelo ------------------------------------------
    def _aprender_duraciones(self, origen: str, destino: str, idas: dict, vueltas: dict, noches: int) -> None:
        """Pregunta a `search/search` cuanto tarda la ruta, si no se sabe ya.

        Una sola consulta por ruta y por mes y medio, con un dia que tenga
        vuelo de ida y otro de vuelta: el buscador no contesta por dias sin
        vuelo. Si falla tres veces seguidas se deja por este barrido: un
        endpoint cerrado no puede costar una consulta por destino."""
        libreta = dur.duraciones()
        if not (libreta.hace_falta(origen, destino) or libreta.hace_falta(destino, origen)):
            return
        if int(_cache.get("dur_fallos", 0)) >= 3 or not idas or not vueltas:
            return
        par = _par_de_muestra(idas, vueltas, noches, int(self.cfg.get("nights_max", 4)))
        if par is None:
            return
        cuerpo = {
            "isFlightChange": False,
            "flightList": [
                {"departureStation": origen, "arrivalStation": destino, "date": par[0]},
                {"departureStation": destino, "arrivalStation": origen, "date": par[1]},
            ],
            "adultCount": 1,
            "childCount": 0,
            "infantCount": 0,
            "wdc": True,
        }
        throttle("wizz", float(self.cfg.get("min_interval_seconds", 2)))
        motivo = ""
        try:
            r = _post("/search/search", cuerpo)
            datos = r.json() if r.status_code == 200 else None
            if datos is None:
                motivo = f"HTTP {r.status_code}: {str(getattr(r, 'text', ''))[:300]}"
        except Exception as exc:  # noqa: BLE001 - sin llegada, la oferta sale igual
            motivo = str(exc)[:300]
            datos = None
        if not isinstance(datos, dict):
            _cache["dur_fallos"] = int(_cache.get("dur_fallos", 0)) + 1
            # 429 es que nos ha tomado por un robot: insistir no lo arregla, y
            # las duraciones salen igual de Ryanair y Google (`aprender_de`).
            if motivo.startswith("HTTP 429"):
                _cache["dur_fallos"] = 99
            _cache.pop("s", None)
            # En el log del barrido, y no en debug: es la unica forma de saber
            # desde fuera por que Wizz no da la hora de llegada.
            log.warning("Wizz: el buscador no dio horarios %s-%s (%s)",
                        origen, destino, motivo or "sin datos")
            return
        if not (datos.get("outboundFlights") or datos.get("returnFlights")):
            log.warning("Wizz: el buscador contesto sin vuelos %s-%s (claves: %s)",
                        origen, destino, ", ".join(sorted(datos))[:200])
        _cache["dur_fallos"] = 0
        for (a, b), lista in (
            ((origen, destino), datos.get("outboundFlights")),
            ((destino, origen), datos.get("returnFlights")),
        ):
            m = _duracion_tipica(lista)
            if m:
                libreta.apuntar(a, b, m)
                log.debug("Wizz %s-%s: %d min", a, b, m)

    def _ventana(self, route: Route, destino: str, desde: str, hasta: str) -> tuple[dict, dict]:
        """Precio mas barato de cada dia, en las dos direcciones."""
        clave = (route.origin, destino, desde, hasta, int(self.cfg.get("adults", 1)))
        guardado = _cache.get(clave)
        if guardado is not None:
            return guardado  # type: ignore[return-value]
        if self.limite_alcanzado:
            self._parcial(route.origin)
            return {}, {}

        cuerpo = {
            "flightList": [
                {"departureStation": route.origin, "arrivalStation": destino,
                 "from": desde, "to": hasta},
                {"departureStation": destino, "arrivalStation": route.origin,
                 "from": desde, "to": hasta},
            ],
            "priceType": "regular",
            "adultCount": int(self.cfg.get("adults", 1)),
            "childCount": 0,
            "infantCount": 0,
        }

        datos = None
        for intento in range(2):
            throttle("wizz", float(self.cfg.get("min_interval_seconds", 2)))
            try:
                r = _post("/search/timetable", cuerpo)
            except Exception as exc:  # noqa: BLE001 - se reintenta una vez
                log.debug("Wizz %s-%s: %s", route.origin, destino, exc)
                continue
            if r.status_code == 200:
                datos = r.json()
                break
            if r.status_code in (403, 429):
                self.limite_alcanzado = True
                break
            # 400 = InvalidProtocol, que casi siempre es la cookie envenenada de
            # la peticion anterior. Se descarta la sesion y se vuelve a probar.
            log.debug("Wizz %s-%s %s..%s -> %s (intento %d)",
                      route.origin, destino, desde, hasta, r.status_code, intento + 1)
            _cache.pop("s", None)

        if not isinstance(datos, dict) or not any(
            isinstance(datos.get(k), list) for k in ("outboundFlights", "returnFlights")
        ):
            self._parcial(route.origin)
            return {}, {}

        # Solo los dias con un importe de verdad: ver `_importe`. Un dia sin
        # tarifa no es un dia barato, es un dia en el que no se puede volar.
        def validos(vuelos):
            dias = {}
            for f in vuelos if isinstance(vuelos, list) else []:
                precio = _importe(f)
                if not precio:
                    continue
                try:
                    dia = date.fromisoformat(f["departureDate"][:10]).isoformat()
                except (KeyError, ValueError, TypeError):
                    self._parcial(route.origin)
                    continue
                if desde <= dia <= hasta and (dia not in dias or precio < _importe(dias[dia])):
                    dias[dia] = f
            return dias

        salida = (validos(datos.get("outboundFlights")), validos(datos.get("returnFlights")))
        _cache[clave] = salida
        return salida

    # -- busqueda por fechas concretas -----------------------------------
    def buscar_fechas(
        self, route: Route, destinos: list[str], pares: list[tuple[date, date]]
    ) -> list[FlightOffer]:
        """Precios de Wizz para pares (ida, vuelta) exactos.

        Lo usa la busqueda personalizada: alli las fechas las pone el usuario,
        no se barre el calendario entero. Una consulta cubre todo un mes, asi
        que varios findes del mismo mes salen de la misma peticion.
        """
        self.sueltos = []
        if not pares:
            return []
        try:
            posibles = set(destinos_desde(route.origin))
        except Exception as exc:  # noqa: BLE001
            log.warning("Wizz: sin mapa de rutas (%s)", exc)
            self._parcial(route.origin)
            return []
        objetivo = [d for d in destinos if d in posibles] if destinos else sorted(posibles)
        if not objetivo:
            return []

        # Una ventana por mes tocado: Wizz rechaza rangos largos.
        meses = sorted({(d.year, d.month) for par in pares for d in par})
        ofertas: list[FlightOffer] = []
        for destino in objetivo:
            dias_ida: dict[str, dict] = {}
            dias_vuelta: dict[str, dict] = {}
            for anio, mes in meses:
                primero = date(anio, mes, 1)
                ultimo = (primero + timedelta(days=32)).replace(day=1) - timedelta(days=1)
                try:
                    i, v = self._ventana(route, destino, primero.isoformat(), ultimo.isoformat())
                except Exception as exc:  # noqa: BLE001
                    self._parcial(route.origin)
                    log.debug("Wizz %s %s-%s: %s", destino, anio, mes, exc)
                    continue
                dias_ida.update(i)
                dias_vuelta.update(v)
            self._aprender_duraciones(route.origin, destino, dias_ida, dias_vuelta,
                                      int(self.cfg.get("nights_min", 2)))
            salidas = {d.isoformat() for d, _ in pares}
            regresos = {r.isoformat() for _, r in pares}
            self._tramos(route, destino,
                         {d: v for d, v in dias_ida.items() if d in salidas},
                         {d: v for d, v in dias_vuelta.items() if d in regresos})
            for salida, regreso in pares:
                ida = dias_ida.get(salida.isoformat())
                vuelta = dias_vuelta.get(regreso.isoformat())
                if not (ida and vuelta):
                    continue
                oferta = self._oferta(route, destino, salida.isoformat(), regreso.isoformat(),
                                      ida, vuelta, (regreso - salida).days)
                if oferta is not None:
                    ofertas.append(oferta)
        log.info("Wizz %s: %d tarifas en %d destinos", route.origin, len(ofertas), len(objetivo))
        dur.guardar()
        return ofertas

    def _oferta(self, route: Route, destino: str, iso: str, regreso: str,
                ida: dict, vuelta: dict, noches: int) -> FlightOffer | None:
        # OJO: `search/timetable` devuelve el precio POR PERSONA y se rie del
        # `adultCount` que le mandes (comprobado: 1, 2 y 3 pasajeros dan la
        # misma cifra). El resto de providers dan el total del grupo, asi que
        # sin multiplicar aqui Wizz salia a mitad de precio que nadie y se
        # comia las primeras posiciones de la lista.
        adultos = max(1, int(self.cfg.get("adults", 1)))
        # LAS DOS MITADES O NADA. Sin una de ellas esto no es un viaje de ida y
        # vuelta mas barato: es medio viaje con el precio de medio viaje.
        precio_ida, precio_vuelta = _importe(ida), _importe(vuelta)
        if precio_ida is None or precio_vuelta is None:
            return None
        precio = (precio_ida + precio_vuelta) * adultos
        ciudad, pais = _nombre(destino)
        # La hora de cada vuelo viene en `departureDates` y se tiraba: todo Wizz
        # salia en la web con «hora en el enlace», y no se podia filtrar por
        # mañana o tarde. Si ese dia hay varios, el primero.
        hora_ida, hora_vuelta = _hora(ida), _hora(vuelta)
        # Y la de llegada, con lo que tarda la ruta (`duraciones.py`). Sin ella
        # no hay «viaje real» ni horas utiles: el score trataba a Wizz a ciegas.
        libreta = dur.duraciones()
        llega_ida = dur.llegada(hora_ida, libreta.de(route.origin, destino))
        llega_vuelta = dur.llegada(hora_vuelta, libreta.de(destino, route.origin))
        return FlightOffer(
            provider="wizzair",
            origin=route.origin,
            origin_name=route.origin_name,
            destination=destino,
            destination_name=ciudad,
            destination_country=pais,
            depart_date=iso,
            return_date=regreso,
            nights=noches,
            price=round(float(precio), 2),
            # `_importe` ya lo ha pasado todo a euros.
            currency="EUR",
            airline="Wizz Air",
            stops=0,
            adults=adultos,
            depart_time=hora_ida,
            arrive_time=llega_ida,
            return_time=hora_vuelta,
            return_arrive_time=llega_vuelta,
            price_out=round(precio_ida * adultos, 2),
            price_back=round(precio_vuelta * adultos, 2),
            deep_link=links.wizzair(route.origin, destino, iso, regreso, adultos),
        )

    def _casar(self, route: Route, destino: str, idas: dict, vueltas: dict, noches: int) -> list[FlightOffer]:
        """Cada salida con la mejor vuelta de las duraciones permitidas.

        La oferta la monta `_oferta`, que es el unico sitio donde se suma un
        precio de Wizz. Antes esto llevaba su propia copia de esa suma, y una
        copia es justo lo que deja que dos trozos de codigo dejen de decir lo
        mismo: el fallo del viaje al precio de la ida vivia en las dos.
        """
        weekend = self.cfg.get("weekend", {}) or {}
        dia_ida = int(weekend.get("outbound_weekday", 4))

        ofertas: list[FlightOffer] = []
        for iso, ida in idas.items():
            salida = date.fromisoformat(iso)
            # Solo se cierran viajes de la duracion buscada; ademas se prioriza
            # el dia de salida configurado para la escapada.
            opciones = []
            for n in range(noches, int(self.cfg.get("nights_max", 4)) + 1):
                regreso = (salida + timedelta(days=n)).isoformat()
                vuelta = vueltas.get(regreso)
                if not vuelta:
                    continue
                oferta = self._oferta(route, destino, iso, regreso, ida, vuelta, n)
                if oferta is None:
                    continue
                opciones.append(oferta)
            if opciones:
                # El viernes interesa conservar el domingo. El resto de la
                # semana no hay razón para perder una vuelta posterior más barata.
                domingo = int(weekend.get("inbound_weekday", 6))
                ofertas.append(min(opciones, key=lambda o: (
                    salida.weekday() == dia_ida and date.fromisoformat(o.return_date).weekday() != domingo,
                    o.price,
                )))
        # Solo lo mas barato, y priorizando los findes. POR MES y no del total:
        # con un tope de doce para toda la ventana se quedaban los doce viajes
        # mas baratos, que casi siempre caian en los primeros meses, y lo de
        # dentro de medio año —donde estan los chollos de verdad— no salia.
        ofertas.sort(key=lambda o: (date.fromisoformat(o.depart_date).weekday() != dia_ida, o.price))
        por_mes = int(self.cfg.get("wizz_per_month", 4))
        cuenta: dict[str, int] = {}
        salida: list[FlightOffer] = []
        for o in ofertas:
            mes = o.depart_date[:7]
            if cuenta.get(mes, 0) < por_mes:
                cuenta[mes] = cuenta.get(mes, 0) + 1
                salida.append(o)
        return salida
