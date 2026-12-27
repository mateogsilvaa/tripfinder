"""Compara dos billetes de ida con el viaje de una sola compañía."""

from __future__ import annotations

import logging
import math
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta

from .models import FlightOffer, Leg
from .providers import links, ryanair

log = logging.getLogger("tripfinder")
AHORRO_MINIMO = 3.0


def completar_ryanair(
    ofertas: list[FlightOffer], sueltos: list[Leg], origen: str, cfg: dict,
    destinos: list[str] | None = None,
) -> list[Leg]:
    """Un mes por petición y sentido, solo donde otra compañía aporta tramos."""
    tope = int(cfg.get("meses_mixtos", 0))
    if tope <= 0 or cfg.get("adults", 1) != 1 or cfg.get("currency", "EUR") != "EUR":
        return []
    from .routes import _mundial

    rutas = {o.destination for o in ofertas if o.provider == "ryanair" and o.origin == origen}
    if destinos:
        rutas.update(destinos)
    hoy = date.today()
    minimo = max(1, int(cfg.get("nights_min", 2)))
    maximo = max(minimo, int(cfg.get("nights_max", 4)))
    meses: set[tuple[str, str]] = set()
    for t in sueltos:
        if (t.provider == "ryanair" or t.adults != 1 or t.currency != "EUR"
                or origen not in (t.origin, t.destination)):
            continue
        ida = t.origin == origen
        destino = t.destination if ida else t.origin
        if destino not in rutas or t.date <= hoy.isoformat():
            continue
        # Buscar el mes del tramo que FALTA. Para salir el 31 de enero
        # y volver el 2 de febrero no sirve pedir dos veces enero.
        try:
            dia = date.fromisoformat(t.date)
            for n in (minimo, maximo):
                falta = dia + timedelta(days=n if ida else -n)
                if falta > hoy:
                    meses.add((falta.strftime("%Y-%m"), destino))
        except (ValueError, OverflowError):
            continue
    # Hay rutas con tarifas todos los meses. Una parte del presupuesto cubre
    # las fechas cercanas y el resto gira por todo el horizonte de búsqueda.
    orden = sorted(meses)
    fijas = min(tope // 2, len(orden))
    resto = orden[fijas:]
    inicio = (hoy.toordinal() * (tope - fijas)) % max(1, len(resto))
    candidatas = orden[:fijas] + resto[inicio:] + resto[:inicio]
    extra = []
    for mes, dest in candidatas[:tope]:
        primero = date.fromisoformat(mes + "-01")
        ultimo = primero.replace(day=monthrange(primero.year, primero.month)[1])
        desde = max(hoy + timedelta(days=1), primero)
        for a, b in ((origen, dest), (dest, origen)):
            try:
                calendario = ryanair.precios_por_dia(a, b, desde, ultimo, cfg.get("min_interval_seconds", 2))
            except Exception as exc:  # noqa: BLE001 - seguir con otros sentidos y otros meses
                log.warning("Ryanair: calendario %s-%s %s no disponible (%s)", a, b, mes, exc)
                continue
            ciudad, pais = _mundial(b)
            for dia, v in calendario.items():
                extra.append(Leg(provider="ryanair", date=dia, origin_name=_mundial(a)[0],
                                 destination_name=ciudad, destination_country=pais, **v))
    return extra


def _enlace(airline: str, origen: str, destino: str, dia: str, adultos: int) -> str:
    if airline.lower().startswith("wizz"):
        return links.wizzair(origen, destino, dia, "", adultos)
    if airline.lower() == "ryanair":
        return links.ryanair(origen, destino, dia, "", adultos)
    return ""


def mezclar(
    ofertas: list[FlightOffer],
    noches_min: int = 2,
    noches_max: int = 4,
    *,
    sueltos: list[Leg] | None = None,
    origen: str = "",
    horarios: bool = False,
) -> list[FlightOffer]:
    """Compara el mismo viaje, moneda y pasajeros, sin descartar horarios antes de filtrar.

    Los calendarios también pueden dar una ida aunque esa compañía no tenga
    vuelta. Solo se usa si hay un precio y un enlace de compra para cada sentido.
    """
    idas: dict[tuple, dict[tuple, Leg]] = defaultdict(dict)
    vueltas: dict[tuple, dict[tuple, Leg]] = defaultdict(dict)
    completas: dict[tuple, float] = {}

    def anotar(tramo: Leg, vuelta: bool, adultos: int) -> None:
        if (not tramo.deep_link or not tramo.airline or tramo.price <= 0 or not math.isfinite(tramo.price)
                or tramo.origin == tramo.destination or adultos < 1):
            return
        try:
            date.fromisoformat(tramo.date)
        except (ValueError, TypeError):
            return
        ruta = (tramo.destination, tramo.origin) if vuelta else (tramo.origin, tramo.destination)
        grupo = (vueltas if vuelta else idas)[(*ruta, adultos, tramo.currency, tramo.date)]
        k = (tramo.airline.casefold(), tramo.time, tramo.arrive)
        if k not in grupo or grupo[k].price > tramo.price:
            grupo[k] = tramo

    for o in ofertas:
        if o.via or o.hidden_city or o.long_haul or not o.return_date or o.mixed:
            continue
        clave = (o.origin, o.destination, o.adults, o.currency, o.depart_date, o.return_date)
        completas[clave] = min(completas.get(clave, o.price), o.price)
        if not (o.price_out and o.price_back and o.airline) or o.stops != 0:
            continue
        # Un precio de ida y vuelta no implica que se venda cada tramo solo.
        for vuelta, desde, hasta, dia, precio, hora, llega in (
            (False, o.origin, o.destination, o.depart_date, o.price_out, o.depart_time, o.arrive_time),
            (True, o.destination, o.origin, o.return_date, o.price_back, o.return_time, o.return_arrive_time),
        ):
            enlace = _enlace(o.airline, desde, hasta, dia, o.adults)
            anotar(Leg(
                provider=o.provider, airline=o.airline, origin=desde, destination=hasta,
                date=dia, time=hora, arrive=llega, price=precio, currency=o.currency,
                origin_name=o.destination_name if vuelta else o.origin_name,
                destination_name=o.origin_name if vuelta else o.destination_name,
                destination_country="" if vuelta else o.destination_country,
                deep_link=enlace, found_at=o.found_at,
            ), vuelta, o.adults)

    for tramo in sueltos or []:
        if origen in (tramo.origin, tramo.destination):
            anotar(tramo, tramo.destination == origen, tramo.adults)

    # Solo se recorren los regresos que realmente tienen precio. También
    # acota el trabajo si el usuario indica un intervalo desmesurado.
    por_ruta = defaultdict(list)
    for *ruta, regreso in vueltas:
        por_ruta[tuple(ruta)].append(regreso)
    salida = []
    for (desde, destino, adultos, moneda, dia), grupo in idas.items():
        inicio = date.fromisoformat(dia)
        ruta = (desde, destino, adultos, moneda)
        if noches_max - noches_min > len(por_ruta[ruta]):
            regresos = sorted(por_ruta[ruta])
        else:
            regresos = [(inicio + timedelta(days=n)).isoformat() for n in range(noches_min, noches_max + 1)]
        for regreso in regresos:
            opciones = vueltas.get((*ruta, regreso))
            if not opciones:
                continue
            n = (date.fromisoformat(regreso) - inicio).days
            if not max(1, noches_min) <= n <= noches_max:
                continue
            entera = completas.get((*ruta, dia, regreso), float("inf"))
            # La pareja completa de una misma compañía puede haber quedado
            # fuera del recorte mensual. También sirve de referencia.
            for ida in grupo.values():
                for vuelta in opciones.values():
                    if ida.airline.casefold() == vuelta.airline.casefold():
                        entera = min(entera, round(ida.price + vuelta.price, 2))
            for ida in grupo.values():
                for vuelta in opciones.values():
                    if ida.airline.casefold() == vuelta.airline.casefold():
                        continue
                    total = round(ida.price + vuelta.price, 2)
                    # Una pareja algo más cara puede ser la única que entra
                    # en el horario pedido. El filtro se aplica al viaje entero.
                    if not horarios and round(entera - total, 2) < AHORRO_MINIMO:
                        continue
                    salida.append(FlightOffer(
                        provider="mixto", origin=desde, destination=destino,
                        origin_name=ida.origin_name, destination_name=ida.destination_name,
                        destination_country=ida.destination_country,
                        depart_date=dia, return_date=regreso, nights=n, price=total,
                        price_out=ida.price, price_back=vuelta.price, currency=moneda,
                        airline=ida.airline, airline_back=vuelta.airline,
                        depart_time=ida.time, arrive_time=ida.arrive, return_time=vuelta.time,
                        return_arrive_time=vuelta.arrive, adults=adultos,
                        deep_link=ida.deep_link, deep_link_back=vuelta.deep_link,
                        found_at=min(ida.found_at, vuelta.found_at),
                        stops=None if "calendarios" in (ida.provider, vuelta.provider) else 0,
                    ))
    return salida
