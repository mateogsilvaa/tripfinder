"""Provider Ryanair usando su buscador publico de tarifas (no requiere API key).

Endpoint: services-api.ryanair.com/farfnd/v4/roundTripFares
Devuelve las tarifas mas baratas por destino dentro de una ventana de fechas,
que es exactamente el caso de uso de "sorprendeme con un chollo".
"""

from __future__ import annotations

import logging
import math
from datetime import date, timedelta

from ..config import Route
from ..models import FlightOffer, Leg
from ..util import get_json
from . import links
from .base import FlightProvider, register

log = logging.getLogger("tripfinder")

API = "https://services-api.ryanair.com/farfnd/v4/roundTripFares"
API_ONEWAY = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"
# El calendario de precios: la tarifa mas barata de CADA DIA de un mes, en un
# sentido. Es lo que ensena su web encima del buscador.
API_POR_DIA = "https://services-api.ryanair.com/farfnd/v4/oneWayFares/{origen}/{destino}/cheapestPerDay"


def _meses(desde: date, hasta: date) -> list[date]:
    """El dia 1 de cada mes que toca la ventana."""
    salida, d = [], desde.replace(day=1)
    while d <= hasta:
        salida.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return salida


def precios_por_dia(
    origen: str, destino: str, desde: date, hasta: date, min_interval: float = 2
) -> dict[str, dict]:
    """{dia: {price, time, origin, destination, airline, deep_link}} entre dos
    fechas, solo los dias con vuelo y precio. Un mes por llamada."""
    salida: dict[str, dict] = {}
    for mes in _meses(desde, hasta):
        try:
            datos = get_json(
                API_POR_DIA.format(origen=origen, destino=destino),
                params={"outboundMonthOfDate": mes.isoformat(), "currency": "EUR"},
                throttle_key="ryanair",
                min_interval=min_interval,
            )
        except Exception as exc:  # noqa: BLE001 - sin calendario, se sigue con el dia exacto
            log.debug("Ryanair calendario %s-%s %s: %s", origen, destino, mes, exc)
            continue
        vuelos = datos.get("outbound") if isinstance(datos, dict) else None
        tarifas = vuelos.get("fares") if isinstance(vuelos, dict) else None
        if not isinstance(tarifas, list):
            continue
        for t in tarifas:
            if not isinstance(t, dict):
                continue
            dia = str(t.get("day") or "")[:10]
            precio = t.get("price") or {}
            if not isinstance(precio, dict) or precio.get("currencyCode", "EUR") != "EUR":
                continue
            precio = precio.get("value")
            if type(precio) not in (int, float) or not math.isfinite(precio) or precio < .01:
                continue
            if t.get("unavailable") or t.get("soldOut"):
                continue
            if not (desde.isoformat() <= dia <= hasta.isoformat()):
                continue
            try:
                date.fromisoformat(dia)
            except ValueError:
                continue
            if t.get("departureDate") and str(t["departureDate"])[:10] != dia:
                continue
            if dia in salida and salida[dia]["price"] <= precio:
                continue
            salida[dia] = {
                "price": round(float(precio), 2),
                "time": str(t.get("departureDate") or "")[11:16],
                "arrive": str(t.get("arrivalDate") or "")[11:16],
                "arrive_date": str(t.get("arrivalDate") or "")[:10],
                "origin": origen,
                "destination": destino,
                "airline": "Ryanair",
                "deep_link": links.ryanair(origen, destino, dia),
            }
    return salida

# La API rechaza cualquier limit > 20 con {"code": "InvalidLimit"}; hay que paginar.
PAGE_SIZE = 20


def _weekdays_ahead(weekday: int, days_ahead: int, limit: int) -> list[date]:
    """Las proximas fechas que caen en ese dia de la semana (0=lunes)."""
    today = date.today()
    first = today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
    out: list[date] = []
    d = first
    while (d - today).days <= days_ahead and len(out) < limit:
        out.append(d)
        d += timedelta(days=7)
    return out


@register("ryanair")
class RyanairProvider(FlightProvider):
    def __init__(self, search_cfg):
        super().__init__(search_cfg)
        self.errores: list[str] = []

    def _parcial(self, origen: str) -> None:
        aviso = f"Ryanair desde {origen}: faltan tarifas de algunas fechas."
        if aviso not in self.errores:
            self.errores.append(aviso)

    def search(self, route: Route) -> list[FlightOffer]:
        weekend = self.cfg.get("weekend", {}) or {}
        mode = str(weekend.get("mode", "prefer"))

        offers: list[FlightOffer] = []
        if mode in ("prefer", "only"):
            # La busqueda general devuelve la tarifa mas barata por destino, que casi
            # nunca cae en viernes-domingo: hay que preguntar fin de semana a fin de semana.
            offers += self._weekend_sweep(route, weekend)
        if mode != "only":
            offers += self._broad_search(route)

        log.info("Ryanair %s: %d tarifas", route.origin, len(offers))
        return offers

    # -- consultas -------------------------------------------------------
    def _base_params(self, route: Route) -> dict:
        params = {
            "departureAirportIataCode": route.origin,
            "currency": self.cfg.get("currency", "EUR"),
            "market": self.cfg.get("market", "es-es"),
            "adultPaxCount": int(self.cfg.get("adults", 1)),
            "limit": PAGE_SIZE,
            "offset": 0,
        }
        if route.dest_list:
            params["arrivalAirportIataCodes"] = ",".join(route.dest_list)
        return params

    def _broad_search(self, route: Route) -> list[FlightOffer]:
        """Lo mas barato de cada destino, MES A MES.

        `roundTripFares` devuelve UNA tarifa por destino: la mas barata de la
        ventana que se le pida. Con una sola ventana de diez meses salia un
        viaje por destino en todo el horizonte, casi siempre de las proximas
        semanas, y de lo que hay a cuatro u ocho meses —donde estan los chollos
        de verdad— no llegaba nada. Partida en meses, cada destino trae su
        mejor viaje de cada mes. Son diez consultas en vez de una."""
        days_ahead = int(self.cfg.get("days_ahead", 120))
        nights_min = int(self.cfg.get("nights_min", 2))
        nights_max = int(self.cfg.get("nights_max", 7))
        tramo = max(7, int(self.cfg.get("ryanair_window_days", 31)))
        today = date.today()
        ultimo = today + timedelta(days=days_ahead)
        offers: list[FlightOffer] = []
        inicio = today + timedelta(days=1)
        while inicio <= ultimo:
            fin = min(inicio + timedelta(days=tramo - 1), ultimo)
            params = {
                **self._base_params(route),
                "outboundDepartureDateFrom": inicio.isoformat(),
                "outboundDepartureDateTo": fin.isoformat(),
                "inboundDepartureDateFrom": (inicio + timedelta(days=nights_min)).isoformat(),
                "inboundDepartureDateTo": (fin + timedelta(days=nights_max)).isoformat(),
                "durationFrom": nights_min,
                "durationTo": nights_max,
            }
            try:
                offers += self._paginate(params, route, int(self.cfg.get("max_results_per_route", 100)))
            except Exception as exc:  # noqa: BLE001 - un mes fallido no tumba el resto
                self._parcial(route.origin)
                log.warning("Ryanair %s %s..%s: %s", route.origin, inicio, fin, exc)
            inicio = fin + timedelta(days=1)
        return offers

    def _weekend_sweep(self, route: Route, weekend: dict) -> list[FlightOffer]:
        """Una consulta por fin de semana, con filtro de hora de salida y regreso."""
        out_day = int(weekend.get("outbound_weekday", 4))
        in_day = int(weekend.get("inbound_weekday", 6))
        max_weeks = int(weekend.get("max_weeks", 16))
        days_ahead = int(self.cfg.get("days_ahead", 120))

        offers: list[FlightOffer] = []
        for out_date in _weekdays_ahead(out_day, days_ahead, max_weeks):
            nights = (in_day - out_day) % 7 or 7
            in_date = out_date + timedelta(days=nights)
            params = {
                **self._base_params(route),
                "outboundDepartureDateFrom": out_date.isoformat(),
                "outboundDepartureDateTo": out_date.isoformat(),
                "inboundDepartureDateFrom": in_date.isoformat(),
                "inboundDepartureDateTo": in_date.isoformat(),
                "durationFrom": nights,
                "durationTo": nights + 1,  # aterrizar pasada medianoche no cambia el domingo de salida
                "outboundDepartureTimeFrom": weekend.get("outbound_after", "15:00"),
                "outboundDepartureTimeTo": weekend.get("outbound_before", "22:00"),
                "inboundDepartureTimeFrom": weekend.get("inbound_after", "15:00"),
                "inboundDepartureTimeTo": weekend.get("inbound_before", "23:59"),
            }
            try:
                offers += self._paginate(params, route, PAGE_SIZE)
                # Mantener la salida de tarde y permitir descubrir rutas
                # que solo vuelan por la mañana, sin relajar el modo «only».
                libres = int(self.cfg.get("ryanair_flexible_weekends", 0))
                if weekend.get("mode") == "prefer" and libres > 0 and (
                    out_date - date.today()
                ).days <= libres * 7:
                    sin_horas = {k: v for k, v in params.items() if "DepartureTime" not in k}
                    offers += self._paginate(sin_horas, route, PAGE_SIZE)
            except Exception as exc:  # noqa: BLE001 - un finde fallido no tumba el resto
                self._parcial(route.origin)
                log.warning("Ryanair finde %s: %s", out_date, exc)
        log.info("Ryanair %s: %d tarifas de finde", route.origin, len(offers))
        return offers

    def search_oneway(
        self,
        route: Route,
        day: date,
        *,
        inbound: bool = False,
        destinations: list[str] | None = None,
        time_from: str = "00:00",
        time_to: str = "23:59",
    ) -> list[Leg]:
        """Tarifas sueltas de un dia.

        Para la vuelta hay que preguntar al reves (destino -> Madrid), porque la
        API solo filtra por aeropuerto de salida; por eso el llamante pasa la lista
        de destinos que merece la pena mirar.
        """
        if inbound:
            return [
                leg
                for dest in (destinations or [])
                for leg in self._oneway_from(dest, route, day, time_from, time_to)
            ]

        params = {
            **self._base_params(route),
            "outboundDepartureDateFrom": day.isoformat(),
            "outboundDepartureDateTo": day.isoformat(),
            "outboundDepartureTimeFrom": time_from,
            "outboundDepartureTimeTo": time_to,
        }
        if destinations:
            params["arrivalAirportIataCodes"] = ",".join(destinations)
        return self._oneway_call(params, route, inbound=False)

    def _oneway_from(
        self, origin: str, route: Route, day: date, time_from: str, time_to: str
    ) -> list[Leg]:
        params = {
            **self._base_params(route),
            "departureAirportIataCode": origin,
            "arrivalAirportIataCodes": route.origin,
            "outboundDepartureDateFrom": day.isoformat(),
            "outboundDepartureDateTo": day.isoformat(),
            "outboundDepartureTimeFrom": time_from,
            "outboundDepartureTimeTo": time_to,
        }
        try:
            return self._oneway_call(params, route, inbound=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("Ryanair vuelta %s->%s %s: %s", origin, route.origin, day, exc)
            return []

    def _oneway_call(self, params: dict, route: Route, *, inbound: bool) -> list[Leg]:
        data = get_json(
            API_ONEWAY,
            params=params,
            throttle_key="ryanair",
            min_interval=float(self.cfg.get("min_interval_seconds", 2)),
        )
        legs: list[Leg] = []
        for fare in (data.get("fares", []) if isinstance(data, dict) else []):
            out = fare.get("outbound") or {}
            arr, dep = out.get("arrivalAirport") or {}, out.get("departureAirport") or {}
            price = (out.get("price") or {}).get("value")
            when = out.get("departureDate") or ""
            if not (price and when and arr.get("iataCode")):
                continue
            # En la vuelta, el "destino" del viaje es el aeropuerto del que se sale.
            city = dep if inbound else arr
            legs.append(
                Leg(
                    provider="ryanair",
                    airline="Ryanair",
                    origin=dep.get("iataCode", ""),
                    destination=arr.get("iataCode", ""),
                    date=when[:10],
                    time=when[11:16],
                    price=round(float(price), 2),
                    arrive=str(out.get("arrivalDate") or "")[11:16],
                    currency=(out.get("price") or {}).get("currencyCode", "EUR"),
                    destination_name=(city.get("city") or {}).get("name") or city.get("iataCode", ""),
                    destination_country=city.get("countryName", ""),
                    origin_name=route.origin_name,
                    deep_link=links.ryanair(
                        dep.get("iataCode", ""), arr.get("iataCode", ""), when[:10],
                        adultos=max(1, int(self.cfg.get("adults", 1))),
                    ),
                )
            )
        return legs

    def _paginate(self, params: dict, route: Route, max_results: int) -> list[FlightOffer]:
        currency = params.get("currency", "EUR")
        interval = float(self.cfg.get("min_interval_seconds", 2))
        offers: list[FlightOffer] = []
        for offset in range(0, max(max_results, PAGE_SIZE), PAGE_SIZE):
            try:
                data = get_json(
                    API,
                    params={**params, "offset": offset},
                    throttle_key="ryanair",
                    min_interval=interval,
                )
                if not isinstance(data, dict) or not isinstance(data.get("fares"), list):
                    raise ValueError("Ryanair devolvió una respuesta sin lista de tarifas")
            except Exception as exc:
                # Si se corta la conexión, conservar las páginas ya leídas.
                if not offers:
                    raise
                self._parcial(route.origin)
                log.warning("Ryanair %s, página %d: %s", route.origin, offset // PAGE_SIZE + 1, exc)
                break
            fares = data["fares"]
            adultos = max(1, int(self.cfg.get("adults", 1)))
            for fare in fares:
                try:
                    offer = self._parse(fare, route, currency, adultos)
                except (AttributeError, TypeError, ValueError, KeyError) as exc:
                    # Una tarifa truncada no debe borrar el resto del mes.
                    self._parcial(route.origin)
                    log.warning("Ryanair %s: tarifa incompleta (%s)", route.origin, exc)
                    continue
                if offer is not None and offer.return_date:
                    offers.append(offer)
            if len(fares) < PAGE_SIZE:  # ultima pagina
                break
        return offers

    @staticmethod
    def _parse(fare: dict, route: Route, currency: str, adultos: int = 1) -> FlightOffer | None:
        out = fare.get("outbound") or {}
        back = fare.get("inbound") or {}
        arr = out.get("arrivalAirport") or {}
        dep = out.get("departureAirport") or {}
        if not arr.get("iataCode") or not out.get("departureDate"):
            return None
        # Los enlaces de compra se construyen invirtiendo la ruta de ida.
        # Rechazar parejas que requieran cambiar de aeropuerto por cuenta propia.
        if (dep.get("iataCode", route.origin) != route.origin
                or arr["iataCode"] == route.origin
                or (back.get("departureAirport") or {}).get("iataCode", arr["iataCode"]) != arr["iataCode"]
                or (back.get("arrivalAirport") or {}).get("iataCode", route.origin) != route.origin):
            return None

        # El total de ida y vuelta lo da Ryanair en `summary`. Cuando no viene,
        # se suma a mano — y entonces hacen falta LAS DOS MITADES: con un
        # `.get("value", 0)` para la vuelta, una respuesta sin tramo de regreso
        # publicaba un viaje de ida y vuelta al precio de la ida. Es el mismo
        # fallo que se arreglo en Wizz, y el mismo cero silencioso.
        summary_price = (fare.get("summary") or {}).get("price") or {}
        price = summary_price.get("value")
        ida = (out.get("price") or {}).get("value")
        vuelta = (back.get("price") or {}).get("value")
        # Si las dos mitades están en monedas distintas, no sumarlas ni
        # combinarlas. El total confirmado en la moneda pedida sí puede valer.
        if summary_price.get("currencyCode", currency) != currency:
            return None
        for tramo in (out, back):
            if (tramo.get("price") or {}).get("currencyCode", currency) != currency:
                ida = vuelta = None
        if not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in (ida, vuelta)):
            ida = vuelta = None
        if price is None:
            price = ida + vuelta if ida and vuelta else None
        if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
            return None

        depart_raw = out["departureDate"]
        back_raw = back.get("departureDate") or ""
        depart, depart_time = depart_raw[:10], depart_raw[11:16]
        arrive_time = (out.get("arrivalDate") or "")[11:16]
        ret = back_raw[:10] or None
        return_time = back_raw[11:16]
        return_arrive_time = (back.get("arrivalDate") or "")[11:16]
        # La duracion de Ryanair incluye a veces la madrugada de llegada a
        # casa. El hotel se deja el dia en que DESPEGA la vuelta.
        nights = (date.fromisoformat(ret) - date.fromisoformat(depart)).days if ret else None
        if nights is not None and nights < 0:
            return None

        link = links.ryanair(
            dep.get("iataCode", route.origin), arr["iataCode"], depart, ret or "", adultos
        )

        return FlightOffer(
            provider="ryanair",
            origin=dep.get("iataCode", route.origin),
            destination=arr["iataCode"],
            origin_name=(dep.get("city") or {}).get("name") or route.origin_name,
            destination_name=(arr.get("city") or {}).get("name") or arr["iataCode"],
            destination_country=arr.get("countryName") or (arr.get("country") or {}).get("name", ""),
            depart_date=depart,
            return_date=ret,
            nights=nights,
            depart_time=depart_time,
            arrive_time=arrive_time,
            return_time=return_time,
            return_arrive_time=return_arrive_time,
            stops=0,  # Ryanair no opera vuelos con escala
            price=round(float(price), 2),
            price_out=round(float(ida), 2) if ida else None,
            price_back=round(float(vuelta), 2) if vuelta else None,
            currency=summary_price.get("currencyCode", currency),
            airline="Ryanair",
            adults=adultos,
            deep_link=link,
        )
