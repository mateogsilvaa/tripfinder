"""Calendarios públicos de las aerolíneas. Precios orientativos para el grupo indicado.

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
from ..util import LimitePeticiones, get_text
from . import tarifas_web
from .base import FlightProvider, register

log = logging.getLogger("tripfinder")

# Solo rutas de las que conocemos la página pública. El código de aeropuerto
# se comprueba de nuevo en cada tarifa (algunas páginas agrupan aeropuertos).
NOMBRES = {"TP": "TAP Air Portugal", "A3": "AEGEAN", "BT": "airBaltic", "AT": "Royal Air Maroc",
           "EI": "Aer Lingus", "AC": "Air Canada", "IB": "Iberia", "U2": "easyJet", "G9": "Air Arabia",
           "V7": "Volotea"}
CIUDADES = {"MAD": "madrid", "BCN": "barcelona", "VLC": "valencia", "SVQ": "sevilla",
            "BIO": "bilbao", "AGP": "malaga", "ALC": "alicante", "LPA": "gran-canaria",
            "TFS": "tenerife", "PMI": "mallorca", "SCQ": "santiago-de-compostela"}
TAP = "https://www.flytap.com/es_es/vuelos-desde-{}-a-lisboa"
AEGEAN = "https://flights.aegeanair.com/es/vuelos-desde-{}-a-{}"
BALTIC = "https://www.airbaltic.com/en/flight-deals/flights-from-{}-to-{}"
MAROC = "https://www.royalairmaroc.com/es_es/vuelos-desde-{}-a-casablanca"
DATOS = re.compile(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)
MAX_EDAD = timedelta(hours=48)
CANADA = {"YYZ": "toronto", "YUL": "montreal"}
PORTUGAL = {"FNC": "funchal", "FAO": "faro", "PDL": "ponta-delgada", "OPO": "porto"}
RUTAS_TAP = {
    "MAD": ("OPO", "FNC", "FAO", "PDL"), "BCN": ("FNC", "FAO", "PDL"),
    "VLC": ("OPO", "FNC", "FAO"), "BIO": ("OPO", "FNC"), "AGP": ("OPO", "FNC"),
}
ARABIA = "https://flights.airarabia.com/es/vuelos-desde-{}-a-{}"
MARRUECOS = {"TNG": "tanger", "CMN": "casablanca", "NDR": "nador"}
RUTAS_ARABIA = {"MAD": ("TNG", "CMN", "NDR"), "BCN": ("TNG", "CMN", "NDR"),
                "BIO": ("TNG",), "AGP": ("CMN",)}
VOLOTEA = "https://www.volotea.com/es/vuelos-directos/{}/{}/"
CIUDADES_VOLOTEA = {
    **CIUDADES, "VCE": "venecia", "OVD": "asturias", "BRI": "bari", "FLR": "florencia",
    "NAP": "napoles", "LYS": "lyon", "LIL": "lille",
}
RUTAS_VOLOTEA = {
    "BIO": ("VCE", "ALC", "VLC", "SVQ", "AGP", "BRI", "FLR", "NAP"),
    "VLC": ("BIO", "OVD", "LYS", "LIL"), "AGP": ("OVD", "BIO"),
    "ALC": ("OVD", "BIO"), "SVQ": ("OVD", "BIO"),
}

# Se usan las dos páginas españolas para obtener ambos billetes en euros.
EASYJET = "https://www.easyjet.com/es/vuelos-baratos/{}/{}"
CIUDADES_EASYJET = {
    **CIUDADES, "LPA": "gran-canaria-las-palmas", "PMI": "mallorca-palma", "TFS": "tenerife-sur",
    "GVA": "ginebra", "LGW": "londres-gatwick", "LTN": "londres-luton", "MXP": "milan-malpensa",
    "LIS": "lisboa", "BRS": "bristol", "BSL": "basilea-mulhouse-friburgo", "EDI": "edimburgo",
    "MAN": "manchester", "LYS": "lyon", "NTE": "nantes", "ZRH": "zurich", "NCE": "nice",
}
RUTAS_EASYJET = {
    "MAD": ("LGW", "LIS", "GVA", "LTN", "BRS", "EDI", "LYS", "MAN", "BSL", "NTE", "NCE"),
    "BCN": ("LGW", "GVA", "MXP", "BRS", "BSL", "LIS"), "VLC": ("LGW", "GVA", "MAN"),
    "AGP": ("LGW", "GVA", "ZRH"), "LPA": ("LGW", "GVA", "MXP"), "TFS": ("LGW", "GVA", "MXP"),
    "PMI": ("LGW", "GVA", "BSL"), "ALC": ("LGW", "GVA"), "SVQ": ("LGW", "MXP", "GVA"),
    "BIO": ("GVA", "BRS", "MXP"), "SCQ": ("GVA", "BSL"),
}
IBERIA = "https://www.iberia.com/es/vuelos-baratos/{}-{}/"
CIUDADES_IBERIA = {
    "MAD": "Madrid", "BCN": "Barcelona", "BIO": "Bilbao", "ALC": "Alicante", "AGP": "Malaga",
    "SCQ": "Santiago-de-Compostela", "VLC": "Valencia", "SVQ": "Sevilla", "PMI": "Palma-de-Mallorca",
    "LPA": "Gran-Canaria", "AMS": "Amsterdam", "BER": "Berlin", "BRU": "Bruselas", "VIE": "Viena",
    "ZRH": "Zurich", "CPH": "Copenhague", "FRA": "Frankfurt", "MUC": "Munich", "LIS": "Lisboa",
    "OPO": "Oporto",
}


def _habituales(origen: str, ciudad: str) -> list[tuple[str, str, str, str]]:
    if origen == "SCQ":
        return []
    # La página de Tenerife de TAP y Royal Air Maroc usa Tenerife Norte
    # (TFN), no el aeropuerto del sur del tablón (TFS).
    if origen == "TFS":
        return [("BT", "RIX", BALTIC.format(ciudad, "riga"), BALTIC.format("riga", ciudad))]
    if origen == "PMI":
        return [("TP", "LIS", "https://www.flytap.com/en_es/flights-from-mallorca-to-lisbon", "")]
    rutas = [("TP", "LIS", TAP.format(ciudad), "")]
    ciudad_tp = "valencia-es" if origen == "VLC" else ciudad
    for codigo in RUTAS_TAP.get(origen, ()):
        url = f"https://www.flytap.com/en_es/flights-from-{ciudad_tp}-to-{PORTUGAL[codigo]}"
        rutas.append(("TP", codigo, url, ""))
    if origen in ("MAD", "BCN", "AGP", "BIO"):
        # En esta web Málaga sí lleva tilde en ambas direcciones.
        ciudad_a3 = "m%C3%A1laga" if origen == "AGP" else ciudad
        rutas.append(("A3", "ATH", AEGEAN.format(ciudad_a3, "atenas"), AEGEAN.format("atenas", ciudad_a3)))
    if origen in ("MAD", "BCN", "AGP", "ALC"):
        rutas.append(("BT", "RIX", BALTIC.format(ciudad, "riga"), BALTIC.format("riga", ciudad)))
    rutas.append(("AT", "CMN", MAROC.format(ciudad), ""))
    for codigo in RUTAS_ARABIA.get(origen, ()):
        slug = MARRUECOS[codigo]
        rutas.append(("G9", codigo, ARABIA.format(ciudad, slug), ARABIA.format(slug, ciudad)))
    return rutas


def paginas(origen: str, adultos: int = 1) -> list[tuple[str, str, str, str]]:
    """Compañía, destino, página de ida (o viaje completo) y página de vuelta."""
    ciudad = CIUDADES.get(origen)
    if not ciudad or adultos not in (1, 2):
        return []
    if adultos == 2:
        desde = CIUDADES_EASYJET[origen]
        return [
            ("U2", dest, EASYJET.format(desde, CIUDADES_EASYJET[dest]),
             EASYJET.format(CIUDADES_EASYJET[dest], desde))
            for dest in RUTAS_EASYJET[origen]
        ]
    rutas = _habituales(origen, ciudad)
    if origen != "VLC":
        ida = "m%C3%A1laga" if origen == "AGP" else ciudad
        vuelta = (f"en-ie/flights-from-dublin-to-{ciudad}" if origen != "SVQ"
                  else "es-es/vuelos-desde-dubl%C3%ADn-a-sevilla")
        rutas.append(("EI", "DUB", f"https://www.aerlingus.com/es-es/vuelos-desde-{ida}-a-dubl%C3%ADn",
                      f"https://www.aerlingus.com/{vuelta}"))
    if origen in ("AGP", "TFS"):
        rutas.append(("EI", "ORK", f"https://www.aerlingus.com/en-es/flights-from-{ciudad}-to-cork",
                      f"https://www.aerlingus.com/en-ie/flights-from-cork-to-{ciudad}"))
    if origen in ("MAD", "BCN"):
        griegas = "https://flights.aegeanair.com/en/flights-from-{}-to-{}"
        rutas.append(("A3", "SKG", griegas.format(ciudad, "thessaloniki"),
                      griegas.format("thessaloniki", ciudad)))
        for iata, slug in (("VNO", "vilnius"), ("TLL", "tallinn")):
            rutas.append(("BT", iata, BALTIC.format(ciudad, slug), BALTIC.format(slug, ciudad)))
        for iata, slug in CANADA.items():
            rutas.append(("AC", iata, f"https://www.aircanada.com/en-es/flights-from-{ciudad}-to-{slug}", ""))
    if origen == "MAD":
        rutas.append(("AT", "RAK", "https://www.royalairmaroc.com/es_es/vuelos-desde-madrid-a-marrakech", ""))
        destinos = ["BCN", "BIO", "ALC", "AGP", "SCQ", "SVQ", "PMI", "LPA", "AMS", "VIE",
                    "CPH", "ZRH", "FRA", "MUC", "BRU", "BER", "LIS", "OPO"]
    else:
        destinos = ["MAD"] if origen in CIUDADES_IBERIA else []
    for dest in destinos:
        rutas.append(("IB", dest, IBERIA.format(CIUDADES_IBERIA[origen], CIUDADES_IBERIA[dest]), ""))
    for dest in RUTAS_VOLOTEA.get(origen, ()):
        slug = CIUDADES_VOLOTEA[dest]
        rutas.append(("V7", dest, VOLOTEA.format(ciudad, slug), VOLOTEA.format(slug, ciudad)))
    return rutas


def _seleccion(origen: str, adultos: int, destinos: list[str], hoy: date) -> list[tuple[str, str, str, str]]:
    """Rotar parte de las rutas en búsquedas abiertas, sin recortar una petición concreta."""
    rutas = [r for r in paginas(origen, adultos) if not destinos or r[1] in destinos]
    if destinos and len(destinos) <= 8:
        return rutas
    # Iberia y Volotea muestran una sola fecha por página. easyJet usa dos
    # páginas por ruta. Dejar las más frecuentes y rotar las demás cada día.
    for cia, limite in (("IB", 5), ("U2", 3), ("V7", 2)):
        candidatas = [r for r in rutas if r[0] == cia]
        if len(candidatas) <= limite:
            continue
        fijas = (limite + 1) // 2
        resto = candidatas[fijas:]
        inicio = hoy.toordinal() % len(resto)
        elegidas = candidatas[:fijas] + (resto[inicio:] + resto[:inicio])[:limite - fijas]
        rutas = [r for r in rutas if r[0] != cia or r in elegidas]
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
    if cia == "U2" and solo_ida:
        return tarifas_web.easyjet(html, origen, destino, ahora)
    if cia == "IB" and not solo_ida:
        return tarifas_web.iberia(html, origen, destino, ahora)
    if cia == "V7" and solo_ida:
        return tarifas_web.volotea(html, origen, destino, ahora)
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
        fuente = f"cal-{cia}"
        if cache.pausa(fuente):
            self.stats["pausadas"] += 1
            msg = f"{NOMBRES[cia]} ha limitado las consultas."
            if msg not in self.errores:
                self.errores.append(msg)
            return []
        self.stats["consultas"] += 1
        try:
            # Un corte de conexión no debería descartar todos los días de la
            # ruta. Un solo reintento espaciado, sin repetir el parseo fallido.
            html = get_text(url, throttle_key=fuente, min_interval=4, retries=2, timeout=16,
                            parar_si_limite=True)
            tarifas = leer_calendario(html, cia, origen, destino, solo_ida, ahora)
        except Exception as exc:  # noqa: BLE001 - cada calendario es independiente
            if isinstance(exc, LimitePeticiones):
                cache.pausar(fuente, max(600, exc.espera))
            msg = f"{NOMBRES[cia]} {origen}-{destino}: calendario no disponible"
            self.errores.append(msg)
            self.stats["errores"] += 1
            log.warning("%s (%s)", msg, exc)
            return []
        cache.guardar(clave, tarifas)
        return tarifas

    def search(self, route: Route) -> list[FlightOffer]:
        return self.buscar_fechas(route, route.dest_list)

    def largo_radio(self, route: Route, config: dict) -> list[FlightOffer]:
        """El barrido de escapadas no debe buscar Toronto para dos noches."""
        destinos = [d for cia, d, _, _ in paginas(route.origin, 1)
                    if cia == "AC" and d in config.get("destinations", [])]
        if not config.get("enabled", True) or not destinos or self.cfg.get("adults", 1) != 1:
            return []
        hoy = date.today()
        pares = [
            (hoy + timedelta(days=i), hoy + timedelta(days=i + n))
            for i in range(1, 30 * int(config.get("months", 8)) + 1)
            for n in config.get("calendar_nights", [config.get("nights", 8)])
        ]
        tope = float(config.get("max_price", 650))
        return self.buscar_fechas(route, destinos, pares, tope=tope)

    def buscar_fechas(
        self, route: Route, destinos: list[str], pares: list[tuple[date, date]] | None = None,
        *, tope: float | None = None,
    ) -> list[FlightOffer]:
        self.sueltos = []
        adultos = self.cfg.get("adults", 1)
        if adultos not in (1, 2) or self.cfg.get("currency", "EUR") != "EUR" or pares == []:
            return []
        origen = route.origin
        fechas = {(a.isoformat(), b.isoformat()) for a, b in pares or [] if b > a}
        if pares is not None and not fechas:
            return []
        salidas, regresos = {a for a, _ in fechas}, {b for _, b in fechas}
        minimo, maximo = int(self.cfg.get("nights_min", 2)), int(self.cfg.get("nights_max", 4))
        fin = date.today() + timedelta(days=int(self.cfg.get("days_ahead", 300)))
        opciones: dict[str, list[str]] = {}
        for a, b in sorted(fechas):
            opciones.setdefault(a, []).append(b)
        ofertas = []
        for cia, dest, url, inversa in _seleccion(origen, adultos, destinos, date.today()):
            if cia == "AC" and pares is None:
                continue  # La tanda de largo radio tiene duración y tope propios.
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
                            provider=self.name, airline=NOMBRES[cia], date=t["ida"], adults=adultos,
                            time=t.get("salida", ""), arrive=t.get("llegada", ""),
                            arrive_date=t.get("fecha_llegada", ""),
                            origin=dest if regreso else origen, destination=origen if regreso else dest,
                            origin_name=nombre if regreso else route.origin_name,
                            destination_name=route.origin_name if regreso else nombre,
                            destination_country="" if regreso else pais,
                            price=t["precio"], deep_link=inversa if regreso else url, found_at=t["visto"],
                        ))
            por_dia = {t["ida"]: t for t in vueltas}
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
                    precio = round(ida["precio"] + (vuelta["precio"] if inversa else 0), 2)
                    if tope is not None and precio > tope:
                        continue
                    ofertas.append(FlightOffer(
                        provider=self.name, origin=origen, origin_name=route.origin_name,
                        destination=dest, destination_name=nombre, destination_country=pais,
                        depart_date=ida["ida"], return_date=regreso, nights=noches,
                        depart_time=ida.get("salida", ""), arrive_time=ida.get("llegada", ""),
                        return_time=vuelta.get("salida", "") if inversa else "",
                        return_arrive_time=vuelta.get("llegada", "") if inversa else "",
                        adults=adultos, long_haul=cia == "AC",
                        price=precio,
                        price_out=ida["precio"] if inversa else None,
                        price_back=vuelta["precio"] if inversa else None,
                        airline=NOMBRES[cia], deep_link=url, deep_link_back=inversa,
                        found_at=min(ida["visto"], vuelta["visto"]), stops=None,
                    ))
                    self.stats[cia] += 1
        return ofertas
