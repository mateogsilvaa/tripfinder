"""Calendarios públicos de las aerolíneas. Precios orientativos para una persona.

Se leen las tarifas con fecha de la propia página de la ruta. Los titulares
«desde», los días sin precio y los billetes con millas no son ofertas. En las
rutas de solo ida se necesita una segunda tarifa independiente para volver.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from .. import cache
from ..config import Route
from ..models import FlightOffer, Leg
from ..routes import _mundial
from ..util import get_text
from .base import FlightProvider, register

log = logging.getLogger("tripfinder")

# Solo rutas de las que conocemos la página pública. El código de aeropuerto
# se comprueba de nuevo en cada tarifa (algunas páginas agrupan aeropuertos).
NOMBRES = {"TP": "TAP Air Portugal", "A3": "AEGEAN", "BT": "airBaltic", "AT": "Royal Air Maroc"}
CIUDADES = {"MAD": "madrid", "BCN": "barcelona", "VLC": "valencia", "SVQ": "sevilla",
            "BIO": "bilbao", "AGP": "malaga", "ALC": "alicante", "LPA": "gran-canaria",
            "TFS": "tenerife", "PMI": "mallorca"}
TAP = "https://www.flytap.com/es_es/vuelos-desde-{}-a-lisboa"
AEGEAN = "https://flights.aegeanair.com/es/vuelos-desde-{}-a-{}"
BALTIC = "https://www.airbaltic.com/en/flight-deals/flights-from-{}-to-{}"
MAROC = "https://www.royalairmaroc.com/es_es/vuelos-desde-{}-a-casablanca"
DATOS = re.compile(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)
MAX_EDAD = timedelta(hours=48)


def paginas(origen: str) -> list[tuple[str, str, str, str]]:
    """Compañía, destino, página de ida (o viaje completo) y página de vuelta."""
    ciudad = CIUDADES.get(origen)
    if not ciudad:
        return []
    # La página de Tenerife de TAP y Royal Air Maroc usa Tenerife Norte
    # (TFN), no el aeropuerto del sur del tablón (TFS).
    if origen == "TFS":
        return [("BT", "RIX", BALTIC.format(ciudad, "riga"), BALTIC.format("riga", ciudad))]
    if origen == "PMI":
        return [("TP", "LIS", "https://www.flytap.com/en_es/flights-from-mallorca-to-lisbon", "")]
    rutas = [("TP", "LIS", TAP.format(ciudad), "")]
    if origen == "MAD":
        rutas.append(("TP", "OPO", "https://www.flytap.com/en_es/flights-from-madrid-to-porto", ""))
    if origen in ("MAD", "BCN", "AGP"):
        # En esta web Málaga sí lleva tilde en ambas direcciones.
        ciudad_a3 = "m%C3%A1laga" if origen == "AGP" else ciudad
        rutas.append(("A3", "ATH", AEGEAN.format(ciudad_a3, "atenas"), AEGEAN.format("atenas", ciudad_a3)))
    if origen in ("MAD", "BCN", "AGP", "ALC"):
        rutas.append(("BT", "RIX", BALTIC.format(ciudad, "riga"), BALTIC.format("riga", ciudad)))
    rutas.append(("AT", "CMN", MAROC.format(ciudad), ""))
    return rutas


def _tarifa(d: dict, cia: str, origen: str, destino: str, solo_ida: bool, ahora: datetime) -> dict | None:
    vuelo = d.get("outboundFlight") or {}
    vuelta = d.get("inboundFlight") or {}
    precio = d.get("priceSpecification") or {}
    if (
        (d.get("airline") or {}).get("iataCode") != cia
        or vuelo.get("departureAirportIataCode") != origen
        or vuelo.get("arrivalAirportIataCode") != destino
        or vuelo.get("fareClass") != "ECONOMY"
        or precio.get("currencyCode") != "EUR"
        or d.get("journeyType") != ("ONE_WAY" if solo_ida else "ROUND_TRIP")
        or d.get("redemption") or d.get("promoCode") or d.get("isPastDay")
        or isinstance(precio.get("totalPrice"), bool)
        or (not solo_ida and (
            vuelta.get("fareClass") != "ECONOMY"
            or vuelta.get("departureAirportIataCode", destino) != destino
            or vuelta.get("arrivalAirportIataCode", origen) != origen
        ))
    ):
        return None
    importe = float(precio["totalPrice"])
    visto = datetime.fromisoformat(d["searchDate"])
    if visto.tzinfo is None:
        return None
    visto = visto.astimezone(UTC)
    dia = date.fromisoformat(d["departureDate"])
    regreso = None if solo_ida else date.fromisoformat(d["returnDate"])
    if (
        not math.isfinite(importe) or importe < .01 or dia <= ahora.date()
        or not timedelta(0) <= ahora - visto <= MAX_EDAD
        or (regreso and regreso <= dia)
    ):
        return None
    return {"ida": dia.isoformat(), "vuelta": regreso.isoformat() if regreso else "",
            "precio": round(importe, 2), "visto": visto.isoformat(timespec="seconds")}


def leer_calendario(
    html: str, cia: str, origen: str, destino: str, solo_ida: bool, ahora: datetime
) -> list[dict]:
    m = DATOS.search(html)
    if not m:
        raise ValueError("página sin calendario")
    props = json.loads(m.group(1))["props"]["pageProps"]
    if props.get("tenant") != cia.lower():
        raise ValueError("la compañía no corresponde a la ruta")
    modulos = props["apolloState"]["data"]
    precios: dict[tuple, dict] = {}
    presente = False
    for modulo in modulos.values():
        if not isinstance(modulo, dict):
            continue
        config = modulo.get("cmpConfig") or {}
        if not isinstance(config, dict) or not isinstance(config.get("settings"), dict):
            continue
        inicial = config["settings"].get("initialState")
        if not isinstance(inicial, dict):
            continue
        for nombre in ("monthlyHistogram", "dailyHistogram", "seoDailyHistogram"):
            dias = inicial.get(nombre)
            if not isinstance(dias, list):
                continue
            presente = True
            for dia in dias:
                try:
                    t = _tarifa(dia, cia, origen, destino, solo_ida, ahora)
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    continue
                if t:
                    k = t["ida"], t["vuelta"]
                    if k not in precios or t["visto"] > precios[k]["visto"]:
                        precios[k] = t
    if not presente:
        raise ValueError("formato de calendario desconocido")
    return list(precios.values())


@register("calendarios")
class CalendariosProvider(FlightProvider):
    def __init__(self, search_cfg):
        super().__init__(search_cfg)
        self.sueltos: list[Leg] = []
        self.stats = Counter()
        self.errores: list[str] = []

    def _pedir(self, url: str, cia: str, origen: str, destino: str, solo_ida: bool) -> list[dict]:
        clave = f"cal:v2:{cia}:{origen}:{destino}:{solo_ida}"
        tarifas = cache.leer(clave)
        ahora = datetime.now(UTC)
        if isinstance(tarifas, list):
            try:
                vigentes = [t for t in tarifas if (
                    timedelta(0) <= ahora - datetime.fromisoformat(t["visto"]) <= MAX_EDAD
                    and date.fromisoformat(t["ida"]) > ahora.date()
                    and (solo_ida or date.fromisoformat(t["vuelta"]) > date.fromisoformat(t["ida"]))
                    and math.isfinite(t["precio"]) and t["precio"] > 0
                )]
            except (TypeError, KeyError, ValueError, OverflowError):
                pass  # Si la copia está dañada, volver a la página.
            else:
                if vigentes or not tarifas:
                    self.stats["repetidas"] += 1
                    return vigentes
        self.stats["consultas"] += 1
        try:
            # Un corte de conexión no debería descartar todos los días de la
            # ruta. Un solo reintento espaciado, sin repetir el parseo fallido.
            html = get_text(url, throttle_key=f"cal-{cia}", min_interval=4, retries=2, timeout=16)
            tarifas = leer_calendario(html, cia, origen, destino, solo_ida, ahora)
        except Exception as exc:  # noqa: BLE001 - cada calendario es independiente
            msg = f"{NOMBRES[cia]} {origen}-{destino}: calendario no disponible"
            self.errores.append(msg)
            self.stats["errores"] += 1
            log.warning("%s (%s)", msg, exc)
            return []
        cache.guardar(clave, tarifas)
        return tarifas

    def search(self, route: Route) -> list[FlightOffer]:
        return self.buscar_fechas(route, route.dest_list)

    def buscar_fechas(
        self, route: Route, destinos: list[str], pares: list[tuple[date, date]] | None = None,
    ) -> list[FlightOffer]:
        self.sueltos = []
        # Las tarifas del calendario no garantizan plazas para un grupo.
        if self.cfg.get("adults", 1) != 1 or self.cfg.get("currency", "EUR") != "EUR" or pares == []:
            return []
        origen = route.origin
        fechas = {(a.isoformat(), b.isoformat()) for a, b in pares or [] if b > a}
        if pares is not None and not fechas:
            return []
        salidas, regresos = {a for a, _ in fechas}, {b for _, b in fechas}
        minimo, maximo = int(self.cfg.get("nights_min", 2)), int(self.cfg.get("nights_max", 4))
        fin = date.today() + timedelta(days=int(self.cfg.get("days_ahead", 300)))
        ofertas = []
        for cia, dest, url, inversa in paginas(origen):
            if destinos and dest not in destinos:
                continue
            nombre, pais = _mundial(dest)
            idas = self._pedir(url, cia, origen, dest, bool(inversa))
            vueltas = self._pedir(inversa, cia, dest, origen, True) if inversa else []
            if inversa:
                # Conservar también los tramos sin pareja de la misma compañía.
                # Pueden servir para una combinación con otra aerolínea.
                for regreso, filas in ((False, idas), (True, vueltas)):
                    for t in filas:
                        if fechas and t["ida"] not in (regresos if regreso else salidas):
                            continue
                        horizonte = fin + timedelta(days=maximo if regreso else 0)
                        if not fechas and date.fromisoformat(t["ida"]) > horizonte:
                            continue
                        self.sueltos.append(Leg(
                            provider=self.name, airline=NOMBRES[cia], date=t["ida"], time="",
                            origin=dest if regreso else origen, destination=origen if regreso else dest,
                            origin_name=nombre if regreso else route.origin_name,
                            destination_name=route.origin_name if regreso else nombre,
                            destination_country="" if regreso else pais,
                            price=t["precio"], deep_link=inversa if regreso else url, found_at=t["visto"],
                        ))
            por_dia = {t["ida"]: t for t in vueltas}
            opciones: dict[str, list[str]] = {}
            for a, b in sorted(fechas):
                opciones.setdefault(a, []).append(b)
            for ida in idas:
                salida = date.fromisoformat(ida["ida"])
                if not fechas and salida > fin:
                    continue
                candidatas = [ida]
                if inversa:
                    dias = opciones.get(ida["ida"], []) if fechas else [
                        (salida + timedelta(days=n)).isoformat() for n in range(minimo, maximo + 1)
                    ]
                    candidatas = [por_dia[d] for d in dias if d in por_dia]
                for vuelta in candidatas:
                    regreso = vuelta["ida"] if inversa else ida["vuelta"]
                    noches = (date.fromisoformat(regreso) - salida).days
                    if fechas:
                        if (ida["ida"], regreso) not in fechas:
                            continue
                    elif not minimo <= noches <= maximo:
                        continue
                    ofertas.append(FlightOffer(
                        provider=self.name, origin=origen, origin_name=route.origin_name,
                        destination=dest, destination_name=nombre, destination_country=pais,
                        depart_date=ida["ida"], return_date=regreso, nights=noches,
                        price=round(ida["precio"] + (vuelta["precio"] if inversa else 0), 2),
                        price_out=ida["precio"] if inversa else None,
                        price_back=vuelta["precio"] if inversa else None,
                        airline=NOMBRES[cia], deep_link=url, deep_link_back=inversa,
                        found_at=min(ida["visto"], vuelta["visto"]), stops=None,
                    ))
                    self.stats[cia] += 1
        return ofertas
