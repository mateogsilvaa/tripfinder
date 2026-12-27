"""Interfaz de linea de comandos. Es lo que ejecutan los workflows de Actions."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import cache, rutas_vacias
from .config import Config, Route, load_config, site_url
from .models import FlightOffer, StayOffer
from .providers import build_providers
from .scoring import is_deal, score_offer, should_notify
from .stays import StayRequest, build_stay_providers
from .store import Store
from .util import clave_buzon, primer_dueno, tapar_correos

log = logging.getLogger("tripfinder")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stdout,
    )
    from .util import TaparCorreos

    for manejador in logging.getLogger().handlers:
        manejador.addFilter(TaparCorreos())


def _shortlist(
    found: list[FlightOffer], cfg: Config, limit: int, consultas: int | None = None
) -> tuple[list, dict]:
    """Destinos y fechas que merece la pena contrastar con otras aerolineas.

    Tres fuentes, en este orden:

    1. Lo que ya han encontrado los demas providers, por si otra compania lo
       mejora. Un cuarto de las consultas (`google.contraste`).
    2. Los destinos declarados en el YAML: a esos vuelan Iberia o Vueling
       aunque Ryanair no los ofrezca.
    3. El resto del mapa de rutas del origen. Este es el que faltaba. Sin el,
       un destino solo se miraba si Ryanair lo volaba o si estaba escrito a
       mano en la config, y todo lo demas era invisible por definicion.

    Como el presupuesto de consultas no da para el mapa entero en una tanda, el
    bloque 3 se baraja con la fecha como semilla: cada scan mira un trozo
    distinto y en unos dias se ha recorrido todo, sin repetir siempre los
    mismos veinte.

    `limit` es cuantas candidatas se preparan y `consultas` cuantas se van a
    gastar de verdad, que ya no es lo mismo: el provider se salta las rutas que
    sabe sin vuelos y tira de las siguientes. La mitad reservada al bloque 1 se
    mide sobre las CONSULTAS —si se midiera sobre las candidatas, preparar el
    triple significaria contrastar el triple y descubrir lo mismo de siempre—.
    """
    consultas = consultas or limit
    pairs: list[tuple[str, date, date]] = []
    names: dict[str, tuple[str, str]] = {}
    google_cfg = cfg.search.get("google", {}) or {}

    # CONTRASTAR ES UN CUARTO, NO LA MITAD. Repetir con Google un viaje que ya
    # ha traido Ryanair casi siempre devuelve el mismo Ryanair: era la mitad del
    # presupuesto para descubrir poco. Lo que trae aerolineas nuevas (Iberia,
    # Vueling, easyJet, Volotea, TAP...) es preguntar por lo que las low cost
    # de siempre no vuelan.
    cuota = float(google_cfg.get("contraste", 0.25))
    vistos: dict[str, FlightOffer] = {}
    for o in sorted(found, key=lambda x: (not x.weekend, -x.score)):
        if o.return_date:
            vistos.setdefault(o.destination, o)
    for o in list(vistos.values())[: int(consultas * cuota)]:
        pairs.append((o.destination, date.fromisoformat(o.depart_date), date.fromisoformat(o.return_date)))
        names[o.destination] = (
            o.destination_name or cfg.city_names.get(o.destination, (o.destination, ""))[0],
            o.destination_country or cfg.city_names.get(o.destination, ("", ""))[1],
        )

    # LOS FINDES DE TODO EL HORIZONTE, no los cuatro proximos: con esos, todo
    # lo que Google traia era de este mes, y los chollos estan a 4-8 meses.
    weekend = cfg.weekend
    findes = _next_weekends(
        int(weekend.get("outbound_weekday", 4)),
        int(weekend.get("inbound_weekday", 6)),
        weeks=max(4, int(google_cfg.get("findes", weekend.get("max_weeks", 16)))),
    )

    declarados = [d for r in cfg.routes for d in r.dest_list]
    universo: dict[str, tuple[str, str]] = {}
    origen = cfg.routes[0].origin if cfg.routes else "MAD"
    try:
        from . import routes as rutas

        universo = rutas.destinos(origen, cfg)
    except Exception as exc:  # noqa: BLE001 - sin mapa se sigue con lo declarado
        log.warning("No se pudo montar el mapa de rutas de %s: %s", origen, exc)

    # Primero los destinos a los que no ha llegado nadie en este barrido: ahi
    # Google es la unica via, y es donde salen las otras aerolineas.
    cubiertos = {o.destination for o in found}
    semilla = random.Random(date.today().toordinal())
    # Ya hay mas destinos declarados que consultas libres. Si van siempre
    # delante, el final de la lista y el resto del mapa nunca reciben turno.
    candidatos = list(dict.fromkeys([*declarados, *universo]))
    candidatos = [d for d in candidatos if d != origen]
    semilla.shuffle(candidatos)
    candidatos.sort(key=lambda d: d in cubiertos)

    # Por rondas: en cada una, cada destino con UN finde, y destinos seguidos
    # con findes distintos. Asi el presupuesto cubre muchos destinos repartidos
    # por todo el horizonte en vez de cuatro findes de los mismos.
    ya = {(p[0], p[1], p[2]) for p in pairs}
    desfase = date.today().toordinal()
    for ronda in range(len(findes)):
        for i, dest in enumerate(candidatos):
            if len(pairs) >= limit:
                return pairs[:limit], names
            out_date, in_date = findes[(i + desfase + ronda) % len(findes)]
            if (dest, out_date, in_date) not in ya:
                pairs.append((dest, out_date, in_date))
                ya.add((dest, out_date, in_date))
                names.setdefault(dest, universo.get(dest) or cfg.city_names.get(dest, (dest, "")))
    return pairs[:limit], names


def _next_weekends(out_day: int, in_day: int, weeks: int) -> list[tuple[date, date]]:
    today = date.today()
    first = today + timedelta(days=(out_day - today.weekday()) % 7 or 7)
    nights = (in_day - out_day) % 7 or 7
    return [
        (first + timedelta(days=7 * i), first + timedelta(days=7 * i + nights))
        for i in range(weeks)
    ]


def _alternativa(o: FlightOffer) -> dict[str, Any]:
    """Datos necesarios para comparar y abrir otra tarifa sin cambiar el id del viaje."""
    datos = {
        "provider": o.provider,
        "airline": o.airline,
        "airline_back": o.airline_back,
        "price": o.price,
        "price_per_person": o.price_per_person,
        "price_out": o.price_out,
        "price_back": o.price_back,
        "adults": o.adults,
        "deep_link": o.airline_link or o.deep_link,
        "deep_link_back": o.deep_link_back,
        "depart_time": o.depart_time,
        "arrive_time": o.arrive_time,
        "return_date": o.return_date,
        "return_time": o.return_time,
        "return_arrive_time": o.return_arrive_time,
        "stops": o.stops,
        "weekend": o.weekend,
        "found_at": o.found_at,
    }
    return {k: v for k, v in datos.items() if v != ""}


def _dedupe(offers: list[FlightOffer]) -> list[FlightOffer]:
    """Un id publico por salida. Las demas opciones sobreviven al publicar el tablon."""
    from dataclasses import replace

    def clave(a: dict) -> tuple:
        return (a.get("airline", "").casefold(), a.get("airline_back", "").casefold(),
                a.get("return_date"), a.get("depart_time"), a.get("arrive_time"),
                a.get("return_time"), a.get("return_arrive_time"), a.get("stops"))

    grupos: dict[tuple, list[FlightOffer]] = {}
    for o in offers:
        grupos.setdefault((o.route_key, o.depart_date, o.adults, o.currency), []).append(o)

    ganadoras: list[FlightOffer] = []
    for candidatas in grupos.values():
        candidatas.sort(key=lambda o: (not o.weekend, o.price))
        mejor = candidatas[0]
        # El scan agrupa una vez al puntuar y otra tras añadir escalas. Antes
        # la segunda pasada vaciaba las alternativas de la primera y al
        # modificar la ganadora se alteraba tambien la lista de avisos.
        opciones: dict[tuple, dict] = {}
        for o in candidatas:
            # Una escala propia lleva cuatro billetes. Sin sus instrucciones
            # no se puede presentar como otra tarifa de ida y vuelta.
            if o.via or o.hidden_city:
                continue
            for a in [*o.alternatives, _alternativa(o)]:
                if not a.get("airline") or not a.get("price"):
                    continue
                k = clave(a)
                if k not in opciones or a["price"] < opciones[k]["price"]:
                    opciones[k] = a
        opciones.pop(clave(_alternativa(mejor)), None)
        # Una por compañia antes de repetir compañia con otra hora o regreso.
        vistas = {(mejor.airline.casefold(), mejor.airline_back.casefold())}
        otras, horarios = [], []
        for a in sorted(opciones.values(), key=lambda a: a["price"]):
            nombre = (a["airline"].casefold(), a.get("airline_back", "").casefold())
            (horarios if nombre in vistas else otras).append(a)
            vistas.add(nombre)
        ganadoras.append(replace(mejor, alternatives=(otras + horarios)[:8]))
    return ganadoras


def _nombre_mundial(iata: str) -> tuple[str, str]:
    """Ciudad y pais desde el listado mundial, para que no salga solo "JFK"."""
    from .config import DATA_DIR

    cache = _nombre_mundial.__dict__.setdefault("cache", {})
    if not cache:
        import json

        f = DATA_DIR / "airports_world.json"
        if f.exists():
            try:
                for a in json.loads(f.read_text(encoding="utf-8")):
                    cache[a["code"]] = (a.get("ciudad") or a["code"], a.get("pais", ""))
            except (json.JSONDecodeError, KeyError):
                pass
    return cache.get(iata, (iata, ""))


def _publicables(found: list[FlightOffer], limite: int) -> list[FlightOffer]:
    """Que ofertas van a la web.

    Ordenar por score y cortar por lo sano dejaba fuera cualquier destino donde
    no vuele una low cost: Amsterdam o Zurich nunca van a puntuar como Bergamo.
    Asi que primero entra la mejor de CADA destino y luego se rellena por score.
    """
    mejor_por_destino: dict[str, FlightOffer] = {}
    for o in found:
        actual = mejor_por_destino.get(o.destination)
        if actual is None or o.score > actual.score:
            mejor_por_destino[o.destination] = o

    publicadas = list(mejor_por_destino.values())
    ya = {id(o) for o in publicadas}
    for o in found:
        if len(publicadas) >= limite:
            break
        if id(o) not in ya:
            publicadas.append(o)
    publicadas.sort(key=lambda o: (-o.score, o.price))
    return publicadas


def _escalas_vigentes(store: Store, origen: str) -> list[FlightOffer]:
    """Las escalas propias del tablon que todavia no han salido."""
    from .escalas import conexiones_validas

    hoy = date.today().isoformat()
    return [o for o in store.load_tablon(origen) if o.via and o.depart_date > hoy and conexiones_validas(o)]


ESCALAS_EN_PORTADA = 40


def _para_portada(todo: list[FlightOffer], escalas: int = ESCALAS_EN_PORTADA) -> list[FlightOffer]:
    """Lo que entra en el tablon rapido: todo lo directo y, de las escalas
    propias, la mejor de cada destino nuevo hasta un tope. El resto de escalas
    —otras fechas, otros puentes— esta en el tablon entero."""
    directas = [o for o in todo if not o.via]
    mejores: dict[str, FlightOffer] = {}
    for o in todo:
        if o.via and (o.destination not in mejores or o.score > mejores[o.destination].score):
            mejores[o.destination] = o
    elegidas = sorted(mejores.values(), key=lambda o: (-o.score, o.price))[:escalas]
    return directas + elegidas


# --------------------------------------------------------------------------- #
# scan-escalas: dos low cost por un aeropuerto puente
# --------------------------------------------------------------------------- #
def _tanda(lista: list[str], cuantos: int, hoy: date | None = None, *, hora: int | None = None) -> list[str]:
    """Que trozo de una lista toca en esta pasada. Gira con el dia y con la
    media jornada (hay dos barridos al dia), asi que en dos o tres dias se ha
    pasado por todos sin que ninguna pasada se alargue."""
    if not lista or cuantos <= 0:
        return []
    if cuantos >= len(lista):
        return list(lista)
    hoy = hoy or date.today()
    hora = datetime.now(UTC).hour if hora is None else hora
    vuelta = hoy.toordinal() * 2 + (1 if hora >= 12 else 0)
    inicio = (vuelta * cuantos) % len(lista)
    return [lista[(inicio + i) % len(lista)] for i in range(cuantos)]


def cmd_scan_escalas(args: argparse.Namespace) -> int:
    from . import routes as rutas
    from .escalas import Escalas, conexiones_validas, salidas_de_finde

    cfg = load_config(args.config)
    conf = dict(cfg.raw.get("escalas", {}) or {})
    if not conf.get("enabled", True):
        print("Escalas propias apagadas en la config.")
        return 0
    store = Store()
    ruta = cfg.routes[0]
    origen, nombre = ruta.origin, ruta.origin_name or ruta.origin
    # Los destinos con directo desde Madrid ya estan en el tablon: aqui solo
    # interesan los que no.
    try:
        directos = set(rutas.destinos(origen, cfg))
    except Exception as exc:  # noqa: BLE001 - sin el mapa de rutas, al menos lo publicado
        log.warning("Escalas: sin mapa de rutas (%s)", exc)
        directos = set()
    directos |= {o.destination for o in store.load_tablon(origen) if not o.via}
    puentes = [p.upper() for p in conf.get("puentes", ["BGY", "STN", "CRL", "DUB", "BUD", "MLA"])]
    tanda = args.puentes.split(",") if args.puentes else _tanda(puentes, int(conf.get("por_tanda", 2)))
    salidas = salidas_de_finde(int(conf.get("salidas", 6)), dias=tuple(conf.get("dias_salida", [4])))
    noches = [int(n) for n in conf.get("noches", [2, 3])]

    buscador = Escalas({**cfg.search, **conf}, directos)
    nuevas: list[FlightOffer] = []
    for puente in tanda:
        if puente in directos or puente == origen:
            try:
                nuevas += buscador.buscar(origen, nombre, puente, salidas, noches)
            except Exception as exc:  # noqa: BLE001 - un puente caido no tumba los demas
                log.warning("Escalas via %s: %s", puente, exc)
        else:
            log.info("Escalas: %s no tiene directo desde %s, no sirve de puente", puente, origen)
    history = store.load_history()
    for o in nuevas:
        score_offer(o, history, ruta, cfg.weekend)
    print(f"{len(nuevas)} viajes con escala propia via {', '.join(tanda)} "
          f"({len({o.destination for o in nuevas})} destinos, {buscador.consultas} consultas)")
    if args.dry_run:
        return 0

    # Se sustituyen las de los puentes de esta tanda; las de los demas se quedan.
    antes = store.load_tablon(origen)
    hoy = date.today().isoformat()
    quedan = [o for o in antes if not o.via or (
        o.via not in tanda and o.depart_date > hoy and conexiones_validas(o)
    )]
    todo = _dedupe(quedan + nuevas)
    todo.sort(key=lambda o: (-o.score, o.price))
    store.save_tablon(origen, nombre, todo)
    # Y la mejor de cada destino nuevo, tambien en el tablon rapido: son
    # justo los sitios que antes no salian.
    portada = store._read("offers.json", {"offers": []})
    sin_escala = [FlightOffer.from_dict(o) for o in portada.get("offers", []) if not o.get("via")]
    juntas = _para_portada(sin_escala + [o for o in todo if o.via])
    juntas.sort(key=lambda o: (-o.score, o.price))
    store.save_offers(juntas, errors=portada.get("errors"), fuentes=portada.get("fuentes"))
    return 0


# --------------------------------------------------------------------------- #
# scan-origenes: el tablon de otras ciudades de salida
# --------------------------------------------------------------------------- #
def _ruta_larga(ruta: Route, config: dict) -> Route:
    tope = float(config.get("max_price", 650))
    return Route(
        origin=ruta.origin, origin_name=ruta.origin_name, destinations=list(config.get("destinations", [])),
        max_price=tope, max_price_weekend=tope, baseline_price=tope * 1.6, baseline_price_weekend=tope * 1.6,
    )


def cmd_scan_origenes(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    conf = dict(cfg.raw.get("origenes", {}) or {})
    lista = [(str(x[0]).upper(), str(x[1])) for x in conf.get("lista", [])]
    if not lista:
        print("No hay mas ciudades de salida en la config.")
        return 0
    store = Store()
    nombres = dict(lista)
    if args.origenes:
        tanda = [x.upper() for x in args.origenes.split(",")]
    else:
        # Las mas viejas primero: la que nunca se ha barrido, antes que ninguna.
        fechas = {x["iata"]: x.get("generated_at", "") for x in store.tablon_index()}
        orden = sorted(nombres, key=lambda c: (fechas.get(c, ""), c))
        tanda = orden[: int(conf.get("por_tanda", 3))]

    # Menos Wizz que en Madrid: es el proveedor caro en consultas (una por mes
    # y destino) y aqui se barren varias ciudades en la misma pasada.
    busqueda = {
        **cfg.search,
        "wizz_max_destinations": int(conf.get("wizz_destinos", 12)),
        "wizz_months": int(conf.get("wizz_meses", 2)),
        "weekend": {**cfg.weekend, "max_weeks": int(conf.get("findes", 16))},
    }
    nombres_proveedores = [p for p in cfg.providers if p in ("ryanair", "wizzair", "calendarios")]
    providers = build_providers(nombres_proveedores, busqueda)
    base = cfg.routes[0]
    history = store.load_history()
    for origen in tanda:
        ruta = Route(
            origin=origen,
            origin_name=nombres.get(origen, origen),
            destinations="any",
            max_price=base.max_price,
            max_price_weekend=base.max_price_weekend,
            baseline_price=base.baseline_price,
            baseline_price_weekend=base.baseline_price_weekend,
        )
        encontradas: list[FlightOffer] = []
        sueltos = []
        larga = _ruta_larga(ruta, cfg.long_haul)
        for p in providers:
            try:
                encontradas += p.search(ruta)
                sueltos.extend(getattr(p, "sueltos", []))
                if p.name == "calendarios":
                    encontradas += p.largo_radio(larga, cfg.long_haul)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s desde %s: %s", p.name, origen, exc)
        from .mixtos import completar_ryanair, mezclar

        if "ryanair" in nombres_proveedores:
            sueltos += completar_ryanair(encontradas, sueltos, origen, busqueda)
        encontradas += mezclar(
            encontradas, int(cfg.search.get("nights_min", 2)), int(cfg.search.get("nights_max", 4)),
            sueltos=sueltos, origen=origen,
        )
        from . import duraciones as dur

        dur.aprender_de(encontradas)
        dur.completar_llegadas(encontradas)
        for o in encontradas:
            score_offer(o, history, larga if o.long_haul else ruta, cfg.weekend)
            if not o.destination_name or o.destination_name == o.destination:
                o.destination_name, pais = _nombre_mundial(o.destination)
                o.destination_country = o.destination_country or pais
        dur.guardar()
        todo = _dedupe(encontradas)
        todo.sort(key=lambda o: (-o.score, o.price))
        print(f"{ruta.origin_name}: {len(todo)} viajes a {len({o.destination for o in todo})} destinos")
        if not args.dry_run and todo:
            store.save_tablon(origen, ruta.origin_name, todo)
    return 0


# --------------------------------------------------------------------------- #
# scan-flights
# --------------------------------------------------------------------------- #
def cmd_scan_flights(args: argparse.Namespace) -> int:
    cfg: Config = load_config(args.config)
    store = Store()
    history = store.load_history()
    state = store.load_state()

    providers = build_providers(cfg.providers, cfg.search)
    if not providers:
        log.error("Ningun provider activo. Revisa 'providers:' en el YAML y los secretos.")
        return 1

    min_score = int(cfg.notify.get("min_score", 88))
    weekend_cfg = cfg.weekend
    weekend_mode = str(weekend_cfg.get("mode", "prefer"))
    renotify = float(cfg.notify.get("renotify_drop_pct", 12))

    found: list[FlightOffer] = []
    deals: list[FlightOffer] = []
    errors: list[str] = []
    mudos: dict[str, int] = {}  # proveedores que no han devuelto ni una tarifa
    sueltos = []
    calendarios = next((p for p in providers if p.name == "calendarios"), None)
    completos = {r.origin for r in cfg.routes if not r.dest_list}

    for route in cfg.routes:
        for provider in providers:
            if provider.name == "google_flights":
                continue  # se ejecuta despues, con la lista corta ya construida
            if provider is calendarios and route.dest_list and route.origin in completos:
                continue  # el calendario de «cualquier destino» ya incluye estas rutas
            try:
                results = provider.search(route)
                sueltos.extend(getattr(provider, "sueltos", []))
            except Exception as exc:  # noqa: BLE001 - un provider caido no tumba el scan
                msg = f"{provider.name} / {route.origin}: {exc}"
                log.warning("Fallo %s", msg)
                errors.append(msg)
                continue
            # UN PROVEEDOR QUE NO HACE NADA SE VE IGUAL QUE UNO QUE NO
            # ENCUENTRA NADA, y por eso Amadeus llevaba meses devolviendo cero
            # sin que nadie lo notara: se salta la ruta entera cuando no hay
            # destinos explicitos, que es el caso del barrido diario
            # (`destinations: any`). Quedaba en un `log.info` que no lee nadie.
            if not results:
                mudos.setdefault(provider.name, 0)
                mudos[provider.name] += 1
            for offer in results:
                score_offer(offer, history, route, weekend_cfg)
                found.append(offer)
                if is_deal(offer, route, min_score, weekend_mode):
                    deals.append(offer)

    from .mixtos import completar_ryanair, mezclar

    rutas_por_origen = {r.origin: r for r in cfg.routes}
    origen = cfg.routes[0].origin
    if "ryanair" in cfg.providers:
        sueltos += completar_ryanair(found, sueltos, origen, cfg.search)
    for offer in mezclar(found, int(cfg.search.get("nights_min", 2)), int(cfg.search.get("nights_max", 4)),
                          sueltos=sueltos, origen=origen):
        route = rutas_por_origen.get(offer.origin, cfg.routes[0])
        score_offer(offer, history, route, weekend_cfg)
        found.append(offer)
        if is_deal(offer, route, min_score, weekend_mode):
            deals.append(offer)

    # Google Flights va al final: contrasta con el resto de aerolineas los
    # destinos y fechas que ya han salido, en vez de buscar a ciegas.
    google = next((p for p in providers if p.name == "google_flights"), None)
    if google is not None:
        tope = int(cfg.search.get("google", {}).get("max_queries", 20))
        # Se preparan mas candidatas que consultas a proposito: el provider se
        # salta las rutas que ya sabemos sin vuelos, y lo que ahorra ahi lo
        # gasta en las siguientes de la lista en vez de terminar antes.
        pairs, names = _shortlist(found, cfg, tope * 3, consultas=tope)
        google.shortlist, google.names = pairs, names
        google.limite = tope
        for route in cfg.routes[:1]:  # el origen es el mismo en todas
            try:
                for offer in google.search(route):
                    score_offer(offer, history, route, weekend_cfg)
                    found.append(offer)
                    if is_deal(offer, route, min_score, weekend_mode):
                        deals.append(offer)
            except Exception as exc:  # noqa: BLE001
                log.warning("Google Flights fallo: %s", exc)
                errors.append(f"google_flights: {exc}")
    # Otros continentes: estancias largas y presupuesto propio. Van aparte
    # porque un vuelo a Bangkok jamas competira con un finde a Bergamo, pero
    # un ofertón de largo radio no se puede dejar pasar.
    lh = cfg.long_haul
    ruta_lh = _ruta_larga(cfg.routes[0], lh)
    if calendarios is not None:
        try:
            for offer in calendarios.largo_radio(ruta_lh, lh):
                score_offer(offer, history, ruta_lh, weekend_cfg)
                found.append(offer)
                if is_deal(offer, ruta_lh, min_score, "prefer"):
                    deals.append(offer)
        except Exception as exc:  # noqa: BLE001 - Google sigue siendo independiente
            log.warning("Calendarios de largo radio: %s", exc)
            errors.append(f"calendarios / largo radio: {exc}")
    if google is not None and lh.get("enabled", True) and lh.get("destinations"):
        noches = int(lh.get("nights", 8))
        pares, nombres = [], {}
        for i in range(int(lh.get("months", 8))):
            salida = date.today() + timedelta(days=30 * (i + 1))
            for dest in lh["destinations"]:
                pares.append((dest, salida, salida + timedelta(days=noches)))
                nombres[dest] = cfg.city_names.get(dest) or _nombre_mundial(dest)
        # Mover los destinos y los meses a ritmos distintos. Si los dos
        # avanzan con el mismo índice, algunas ciudades repiten siempre mes.
        ancho = len(lh["destinations"])
        desfase = date.today().toordinal()
        meses = len(pares) // ancho
        google.shortlist = [
            pares[((i + desfase // ancho) % meses) * ancho + (i + desfase) % ancho]
            for i in range(min(len(pares), int(lh.get("max_queries", 16))))
        ]
        google.limite = len(google.shortlist)
        google.names.update(nombres)
        try:
            for offer in google.search(ruta_lh):
                offer.long_haul = True
                score_offer(offer, history, ruta_lh, weekend_cfg)
                found.append(offer)
                if is_deal(offer, ruta_lh, min_score, "prefer"):
                    deals.append(offer)
        except Exception as exc:  # noqa: BLE001
            log.warning("Largo radio fallo: %s", exc)
            errors.append(f"long_haul: {exc}")

    for o in found:
        if not o.destination_name or o.destination_name == o.destination:
            o.destination_name, pais = _nombre_mundial(o.destination)
            o.destination_country = o.destination_country or pais

    # LA HORA DE LLEGADA DE WIZZ. Su tabla de precios solo trae la salida; lo
    # que tarda cada ruta se aprende de los directos de Ryanair y Google que
    # ya tienen las dos horas, y con eso se completa (y se vuelve a puntuar:
    # las horas utiles en destino cuentan en el score).
    from . import duraciones as dur

    aprendidas = dur.aprender_de(found)
    completadas = dur.completar_llegadas(found)
    for o in completadas:
        score_offer(o, history, rutas_por_origen.get(o.origin, cfg.routes[0]), weekend_cfg)
    dur.guardar()
    if aprendidas or completadas:
        log.info("Duraciones: %d rutas aprendidas, %d ofertas con la llegada puesta",
                 aprendidas, len(completadas))

    if getattr(args, "nocturno", False):
        for o in found:
            o.nocturno = True

    found = _dedupe(found)
    deals = _dedupe(deals)
    found.sort(key=lambda o: (-o.score, o.price))
    deals.sort(key=lambda o: (-o.score, o.price))

    findes = sum(1 for o in found if o.weekend)
    print(
        f"\n{len(found)} ofertas ({findes} escapadas de finde), "
        f"{len(deals)} superan score {min_score}"
    )
    for o in deals[:15]:
        marca = "FINDE" if o.weekend else "  ·  "
        horas = f"{o.depart_time or '--:--'}>{o.return_time or '--:--'}"
        print(
            f"  {o.score:3d} {marca} {o.price:7.2f}{o.currency}  "
            f"{o.origin}->{o.destination:<4} {o.depart_date} {horas} "
            f"{o.useful_hours:5.1f}h utiles {o.price_per_hour:5.2f}EUR/h "
            f"(-{o.discount_pct:.0f}%) {o.destination_name}"
        )

    if args.dry_run:
        print("\n--dry-run: no se escribe nada ni se envia email.")
        return 0

    # Dos motivos para escribir: un chollo excepcional en cualquier momento, o
    # el resumen del domingo. Asi no llega un correo cada dia por costumbre.
    max_email = int(cfg.notify.get("max_offers_per_email", 6))
    digest_day = int(cfg.notify.get("digest_weekday", 6))
    digest_min = int(cfg.notify.get("digest_min_score", 70))

    excepcionales = [o for o in deals if should_notify(o, state, renotify)]
    es_dia_de_digest = date.today().weekday() == digest_day
    if excepcionales:
        to_notify, motivo = excepcionales, "chollo excepcional"
    elif es_dia_de_digest:
        to_notify = [o for o in deals if o.score >= digest_min][:max_email]
        motivo = "resumen semanal"
    else:
        to_notify, motivo = [], ""
    if to_notify:
        log.info("Motivo del aviso: %s", motivo)

    caducados = store.purge_expired_stays()
    if caducados:
        print(f"{caducados} busquedas de alojamiento caducadas (el viaje ya paso).")

    # El parte del barrido: de donde sale cada tarifa y que ha costado sacarla.
    from collections import Counter as _Cuenta

    fuentes: dict[str, Any] = {"tarifas": dict(_Cuenta(o.provider for o in found))}
    for proveedor in providers:
        errors.extend(getattr(proveedor, "errores", ()))
    if calendarios is not None:
        fuentes["calendarios"] = dict(calendarios.stats)
    if google is not None and google.bloqueado:
        errors.append("Google Flights ha limitado las consultas. Puede faltar alguna tarifa.")
    elif google is not None and any(google.stats.get(k) for k in ("incompletas", "errores", "pausadas")):
        errors.append("Google Flights no pudo leer todas las tarifas. La cobertura es parcial.")
    # Los que estaban encendidos y no han puesto nada, con su nombre. Sin esta
    # linea, un proveedor roto y un proveedor sin suerte son indistinguibles.
    callados = sorted(n for n in mudos if not any(o.provider == n for o in found))
    if callados:
        fuentes["sin_tarifas"] = callados
        log.warning("Proveedores encendidos que no han puesto ni una tarifa: %s",
                    ", ".join(callados))
    if google is not None:
        fuentes["google"] = {**google.stats, "bloqueado": bool(google.bloqueado)}
        log.info(
            "Google: %d consultas, %d tarifas, %d saltadas por ruta vacia, "
            "%d servidas de memoria, %d muros, %d en pausa",
            google.stats["consultas"], google.stats["tarifas"], google.stats["saltadas"],
            google.stats["repetidas"], google.stats["muros"], google.stats.get("pausadas", 0),
        )
    # Lo aprendido sobre rutas sin vuelo, al disco: es lo que ahorra el barrido
    # que viene. Y de paso se tira lo que ya caduco de la cache de consultas,
    # que en el runner da igual —es efimero— pero en un portatil se acumula.
    rutas_vacias.guardar()
    cache.limpiar()

    store.record_prices(found)
    # Las escalas propias las busca otro paso (`scan-escalas`) y se quedan de
    # una tanda a la siguiente mientras no hayan salido: sin esto, cada barrido
    # de Madrid borraria las que encontro el paso de despues.
    origen = cfg.routes[0].origin
    todo = _dedupe(found + _escalas_vigentes(store, origen))
    todo.sort(key=lambda o: (-o.score, o.price))
    store.save_tablon(origen, cfg.routes[0].origin_name or origen, todo)
    store.save_offers(_publicables(_para_portada(todo), args.limit), errors=errors, fuentes=fuentes)
    retiradas, corregidas = store.depurar_tablones(date.today())
    if retiradas or corregidas:
        log.info("Tablones: %d salidas retiradas, %d estancias corregidas", retiradas, corregidas)
    # El mapa de continentes que usa el filtro de la portada. Sale del listado
    # mundial, que es estatico, asi que casi siempre escribe lo mismo y no
    # genera commit; esta aqui para que no se pueda quedar viejo.
    store.save_continents()
    # Y lo que cuesta dormir en cada sitio, para poder estimar la escapada
    # completa en el tablon sin abrir el panel de alojamiento.
    store.save_beds()

    if args.no_email:
        print(f"{len(to_notify)} ofertas notificables, pero --no-email esta activo.")
        return 0

    # El barrido de madrugada no escribe a nadie: lo apunta y lo manda el scan
    # de la manana con lo suyo (#36). Un correo a las tres de la madrugada es
    # exactamente lo contrario de la gracia de buscar de noche.
    if getattr(args, "diferir_avisos", False):
        nuevas = aparcar_avisos(state, to_notify[:max_email])
        store.save_state(state)
        print(
            f"{len(nuevas)} avisos aparcados para el proximo scan "
            f"({len(state['avisos_pendientes'])} en total). No se envia nada ahora."
        )
        return 0

    # Y aqui se recogen. Van delante porque llevan horas esperando, y entran
    # tambien en `deals` para que un resumen diario o semanal los vea: si el
    # precio se movio de madrugada a la manana, hoy podrian no estar.
    aparcados = recoger_aparcados(state)
    if aparcados:
        ids = {a.id for a in aparcados}
        to_notify = aparcados + [o for o in to_notify if o.id not in ids]
        deals = aparcados + [o for o in deals if o.id not in ids]
        log.info("%d avisos venian aparcados del barrido de madrugada", len(aparcados))

    # A quien se le manda y que. Cada cuenta decide cada cuanto quiere saber de
    # los chollos y a partir de que precio le interesan; el buzon de la config
    # sigue recibiendo lo de siempre si no hay una cuenta que ya lo cubra.
    reparto = _reparto_de_chollos(deals, to_notify, cfg, state, max_email)
    # Las notificaciones del movil van aparte del correo, con su propia cuenta
    # de "ya te toco hoy". Cuentan igual para dar el chollo por avisado.
    enviado_algo = _mandar_push_chollos(deals, to_notify, state, max_email)
    if not reparto and not enviado_algo:
        print("Nada nuevo que notificar.")
        return 0

    from .notify import notify_offers  # import tardio: no hace falta para --dry-run

    today = date.today().isoformat()
    for destino, (batch, motivo_destino) in reparto.items():
        try:
            used = notify_offers(
                batch,
                to=destino,
                method=cfg.notify.get("method", "resend"),
            )
        except Exception as exc:  # noqa: BLE001
            log.error("No se pudo enviar el email a %s: %s", destino, exc)
            errors.append(tapar_correos(f"email {destino}: {exc}"))
            continue
        enviado_algo = True
        state.setdefault("digest", {})[clave_buzon(destino)] = today
        print(
            f"Aviso enviado por {used} a {tapar_correos(destino)} "
            f"({len(batch)} ofertas, {motivo_destino})."
        )

    # El registro de "ya te la mande" es global a proposito: marca la oferta como
    # vista, y quien la reciba depende de las preferencias de cada uno. Solo se
    # apunta si de verdad salio algun correo, para no perder un chollo por un
    # fallo de SMTP.
    if enviado_algo:
        for o in to_notify[:max_email]:
            state.setdefault("notified", {})[o.id] = {"price": o.price, "date": today}
        # Lo aparcado ya se conto: si el envio fallo, sigue ahi para la proxima.
        # Es lo que garantiza que un chollo de madrugada se cuente una vez, ni
        # cero ni dos.
        state.pop("avisos_pendientes", None)
    store.save_state(state)
    return 0


# Dos barridos al dia, a las 6 y a las 18 UTC (con el retraso que meta GitHub).
# Antes de esta hora es el de la manana.
HORA_CORTE_UTC = 14


def _cada_cuanto(frecuencia: str, ultimo: str, prefs: dict | None = None) -> bool:
    """Si toca escribir en este barrido segun lo que pidio esa cuenta."""
    prefs = prefs or {}
    if frecuencia == "nunca":
        return False
    hoy = date.today()
    franja = prefs.get("franja", "cualquiera")
    if frecuencia != "cada_vez" and franja in ("manana", "noche"):
        manana = datetime.now(UTC).hour < HORA_CORTE_UTC
        if manana != (franja == "manana"):
            return False
    dia = prefs.get("dia")
    if frecuencia in ("semanal", "quincenal", "mensual") and dia is not None and hoy.weekday() != dia:
        return False
    if frecuencia == "dos_semana" and hoy.weekday() not in (0, 3):
        return False
    if frecuencia == "cada_vez" or not ultimo:
        return True
    try:
        dias = (hoy - date.fromisoformat(ultimo[:10])).days
    except ValueError:
        return True
    # Con dia fijo basta un dia menos: el barrido de ese dia puede caer antes o
    # despues de la hora a la que salio el anterior.
    minimo = {"diario": 1, "dos_semana": 2, "semanal": 7, "quincenal": 14, "mensual": 28}.get(frecuencia, 1)
    if dia is not None and minimo >= 7:
        minimo -= 1
    return dias >= minimo


def aparcar_avisos(state: dict, ofertas: list[FlightOffer]) -> list[FlightOffer]:
    """Guarda en `state` los avisos que el barrido de madrugada no manda ahora.

    Devuelve los que se apuntaron de nuevo. Los repetidos no se duplican: si dos
    barridos seguidos encuentran la misma ruta, sigue siendo un aviso."""
    pendientes = state.setdefault("avisos_pendientes", [])
    ya = {d.get("id") for d in pendientes}
    nuevas = [o for o in ofertas if o.id not in ya]
    pendientes.extend(o.to_dict() for o in nuevas)
    return nuevas


def recoger_aparcados(state: dict) -> list[FlightOffer]:
    """Lo que dejo el barrido de madrugada, listo para el correo de la manana.

    No se borra aqui: solo se borra cuando de verdad salio algun correo, que es
    lo que garantiza que un chollo de madrugada se cuente una vez y no cero."""
    salida = []
    for d in state.get("avisos_pendientes", []):
        try:
            salida.append(FlightOffer.from_dict(d))
        except (TypeError, ValueError) as exc:  # un state.json a medias no tumba el scan
            log.warning("Aviso aparcado ilegible, se descarta: %s", exc)
    return salida


def _reparto_de_chollos(
    deals: list[FlightOffer],
    nuevas: list[FlightOffer],
    cfg: Config,
    state: dict,
    max_email: int,
) -> dict[str, tuple[list[FlightOffer], str]]:
    """Que ofertas le tocan hoy a cada buzon.

    Dos cosas distintas conviven aqui: "avisame en cuanto aparezca" manda lo que
    ha salido nuevo hoy, y "una vez al dia" o "a la semana" manda lo mejor que
    hay vivo en ese momento. Si a alguien le llegara solo lo nuevo del dia que
    le toca su resumen, se perderia justo los chollos de los otros seis dias.
    """
    ultimos = state.get("digest", {})
    salida: dict[str, tuple[list[FlightOffer], str]] = {}
    buzon_config = (cfg.notify.get("to") or "").strip()
    cubiertos = set()

    for u in _cuentas_con_aviso()[0]:
        correo = (u.email or "").strip()
        if not correo:
            continue
        cubiertos.add(correo.lower())
        # Apagado salvo que lo haya encendido el: ver `users.PREFS_DEFECTO`. Y
        # quien los quiere solo en el movil no recibe correo.
        if not u.prefs.get("avisos") or u.prefs.get("canal") == "app":
            continue
        ultimo = ultimos.get(clave_buzon(correo)) or ultimos.get(correo, "")
        lote = _chollos_de(u.prefs, deals, nuevas, ultimo, max_email)
        if lote:
            salida[correo] = lote

    # El buzon de la configuracion tambien esta apagado salvo que se encienda
    # (`notify.buzon_fijo`). Y si hay una cuenta con ese mismo email, manda lo
    # que haya elegido esa cuenta y no se duplica el correo.
    if not cfg.notify.get("buzon_fijo"):
        buzon_config = ""
    if buzon_config and buzon_config.lower() not in cubiertos and nuevas:
        salida[buzon_config] = (nuevas[:max_email], "lo nuevo")
    return salida


def _chollos_de(
    prefs: dict, deals: list[FlightOffer], nuevas: list[FlightOffer], ultimo: str, max_email: int
) -> tuple[list[FlightOffer], str] | None:
    """Lo que le toca a una cuenta, si le toca algo: igual por correo que en el
    movil, para que cambiar de canal no cambie lo que llega."""
    frecuencia = str(prefs.get("chollos", "cada_vez"))
    if not _cada_cuanto(frecuencia, ultimo, prefs):
        return None
    tope = prefs.get("chollos_max_precio")
    fuente = nuevas if frecuencia == "cada_vez" else deals
    suyas = [o for o in fuente if not tope or o.price <= float(tope)]
    if not suyas:
        return None
    return suyas[:max_email], ("lo nuevo" if frecuencia == "cada_vez" else f"resumen {frecuencia}")


def clave_aparato(uid: str) -> str:
    """Con que se apunta en `state.json` el ultimo aviso al movil de una cuenta.
    Aparte del correo: con «las dos», cada canal lleva su cuenta."""
    return "app:" + clave_buzon(uid)


def _reparto_push(
    deals: list[FlightOffer], nuevas: list[FlightOffer], state: dict, max_email: int
) -> dict[str, tuple[list[FlightOffer], str]]:
    """Lo mismo que `_reparto_de_chollos`, pero por cuenta y para las que
    quieren los avisos en el aparato."""
    ultimos = state.get("digest", {})
    salida: dict[str, tuple[list[FlightOffer], str]] = {}
    for u in _cuentas_con_aviso()[0]:
        if not u.prefs.get("avisos") or u.prefs.get("canal") not in ("app", "ambos"):
            continue
        lote = _chollos_de(u.prefs, deals, nuevas, ultimos.get(clave_aparato(u.id), ""), max_email)
        if lote:
            salida[u.id] = lote
    return salida


def _mandar_push_chollos(
    deals: list[FlightOffer], nuevas: list[FlightOffer], state: dict, max_email: int
) -> bool:
    """Las notificaciones de chollos. Devuelve si llego alguna."""
    from .notify import push

    if not push.configurado():
        return False
    hoy = date.today().isoformat()
    algo = False
    for uid, (lote, motivo) in _reparto_push(deals, nuevas, state, max_email).items():
        n = push.avisar(uid, push.datos_chollos(lote))
        if n:
            algo = True
            state.setdefault("digest", {})[clave_aparato(uid)] = hoy
            print(f"Notificacion enviada a {n} aparato(s) de una cuenta ({len(lote)} ofertas, {motivo}).")
    return algo


# --------------------------------------------------------------------------- #
# scan-stays
# --------------------------------------------------------------------------- #
def _find_offer(store: Store, offer_id: str) -> FlightOffer | None:
    """Busca la oferta en los tres sitios donde puede estar.

    Antes solo se miraba `offers.json`, que es el resultado del scan diario. Si
    pedias alojamiento para un vuelo salido de una busqueda a mano o de un
    seguimiento —que es lo normal, porque son los que tienen tus fechas— la
    oferta no aparecia: sin ella no hay resumen del viaje completo y, si ademas
    faltaba alguna fecha en la peticion, el comando abortaba y la web se
    quedaba esperando un fichero que no iba a llegar nunca.
    """
    import json as _json

    for o in store.load_offers():
        if o.id == offer_id:
            return o

    for f in sorted(store.searches_dir.glob("*.json"), reverse=True):
        if f.name == "index.json":
            continue
        try:
            datos = _json.loads(f.read_text(encoding="utf-8"))
        except (OSError, _json.JSONDecodeError):
            continue
        for crudo in datos.get("offers", []):
            if crudo.get("id") == offer_id:
                return FlightOffer.from_dict(crudo)

    watch = store.root / "watch.json"
    if watch.exists():
        try:
            datos = _json.loads(watch.read_text(encoding="utf-8"))
        except (OSError, _json.JSONDecodeError):
            datos = {}
        for w in datos.get("watches", []):
            for crudo in w.get("last_offers", []):
                if crudo.get("id") == offer_id:
                    return FlightOffer.from_dict(crudo)

    log.warning("La oferta %s no esta en offers.json, ni en searches, ni en watch.json", offer_id)
    return None


def cmd_scan_stays(args: argparse.Namespace) -> int:
    cfg: Config = load_config(args.config)
    store = Store()
    offer = _find_offer(store, args.offer_id)

    if offer is None and not (args.city and args.checkin):
        log.error(
            "No existe la oferta %s por ningun lado y la peticion no trae "
            "--city/--checkin como alternativa.",
            args.offer_id,
        )
        return 1

    if offer is not None:
        # La ciudad del YAML manda sobre la del vuelo: Wizz da el MUNICIPIO del
        # aeropuerto, y con eso Skopie salia como «Ilinden» —un pueblo a 13 km—
        # y las camas, buscadas alrededor del pueblo, «a 10 min andando del
        # centro» cuando al de verdad hay media hora en coche.
        fija = cfg.city_names.get(offer.destination)
        city = args.city or (fija[0] if fija else "") or offer.destination_name or offer.destination
        iata = offer.destination
        checkin = args.checkin or offer.depart_date
        checkout = args.checkout or offer.return_date or (
            date.fromisoformat(offer.depart_date) + timedelta(days=3)
        ).isoformat()
        country = args.country or (fija[1] if fija else "") or offer.destination_country
    else:
        city, iata = args.city, (args.iata or "")
        checkin = args.checkin
        checkout = args.checkout or (
            date.fromisoformat(args.checkin) + timedelta(days=3)
        ).isoformat()
        country = args.country or ""

    req = StayRequest(
        city=city,
        iata=iata,
        checkin=checkin,
        checkout=checkout,
        adults=args.adults or cfg.adults,
        max_total=args.max_total,
        country=country,
        solo_enteros=bool(getattr(args, "solo_enteros", False)),
        centro=getattr(args, "centro", None),
    )
    # Siempre alrededor del centro, no solo en el Interrail. Por nombre de
    # ciudad Airbnb y Holidu devolvian pisos a 4, 6 y 8 km —en Copenhague, los
    # cuatro primeros a mas de 6 km—, y a partir de 2,5 km ya hay que coger
    # transporte para todo. Si no se sabe donde esta el centro, como antes.
    if req.centro is None:
        from .stays.centro import coordenadas

        req.centro = coordenadas(req.city, req.country)
    req.radio_km = RADIO_KM if req.centro else None

    stays: list[StayOffer] = []
    errors: list[str] = []
    for provider in build_stay_providers(cfg.stay_providers or ["deeplinks"], cfg.search):
        try:
            stays.extend(provider.search(req))
        except Exception as exc:  # noqa: BLE001
            log.warning("Fallo %s: %s", provider.name, exc)
            errors.append(f"{provider.name}: {exc}")

    # Precio Y cercania al centro, no solo precio: un estudio a doce kilometros
    # no es mas barato que uno normal y central, es otro viaje. Los enlaces de
    # busqueda, que no traen precio, se quedan al final.
    from .stays.ranking import a_pie, ordenar

    if req.solo_enteros:
        from .stays.enteros import solo_enteros

        stays = solo_enteros(stays)
    stays = ordenar(stays, req)

    print(f"\n{req.city} {req.checkin} -> {req.checkout} ({req.nights} noches, {req.adults} adultos)")
    for s in stays[:20]:
        price = f"{s.price_total:7.0f}EUR" if s.price_total else "   enlace"
        donde = f"  {a_pie(s.km_centro)}" if s.km_centro is not None else ""
        sello = f"  · {s.sello}" if s.sello else ""
        print(f"  {price}  [{s.provider}] {s.name[:52]}{donde}{sello}")

    if args.dry_run:
        print("\n--dry-run: no se escribe nada.")
        return 0

    resumen = _trip_summary(offer, stays, req.adults, req)
    if resumen:
        print(
            f"\nEscapada completa para {resumen['party']}: {resumen['total']:.0f} EUR "
            f"({resumen['per_person']:.0f} EUR por cabeza) = vuelos {resumen['flights']:.0f} "
            f"+ alojamiento {resumen['stay']:.0f}"
        )

    # Y EN QUE ZONA. Es la pregunta que se hace al organizar un viaje y que no
    # contestaba nadie: el barrio venia dentro del `area` de cada anuncio
    # («Apartamento en Monastiraki») y solo se usaba como texto suelto.
    #
    # Se guarda en el resumen porque es un derivado de lo scrapeado: calcularlo
    # aqui una vez es mejor que recalcularlo en cada navegador que abra el
    # panel, y ademas queda en el fichero para quien lo lea a mano.
    from .stays.zonas import recomendar as recomendar_zona

    zona = recomendar_zona(stays, req.city)
    if zona:
        resumen = {**(resumen or {}), "zona": zona}
        print(
            f"Zona recomendada: {zona['zona']} — {zona['cuantos']} sitios"
            + (f", a {zona['km']:.1f} km del centro" if zona.get("km") is not None else "")
        )

    path = store.save_stays(
        args.offer_id, offer, stays, req.checkin, req.checkout, errors, summary=resumen
    )
    from . import nube

    if nube.hay_firebase():
        nube.publicar_resultado(f"stay-{args.offer_id}", json.loads(path.read_text(encoding="utf-8")))
    # Cada busqueda de cama mejora la estimacion del tablon: aqui es cuando hay
    # dato nuevo que destilar.
    store.save_beds()
    print(f"\nGuardado en {path}")
    if args.summary_out:
        with open(args.summary_out, "w", encoding="utf-8") as fh:
            fh.write(_stays_markdown(args.offer_id, req, stays, resumen))
    return 0


def _trip_summary(
    offer: FlightOffer | None, stays: list[StayOffer], party: int, req: StayRequest
) -> dict:
    """Lo que de verdad cuesta el finde: vuelos de todos + una cama para todos.

    El precio del vuelo puede ser de una persona o de todo el grupo.
    Sumarlos sin tener eso en cuenta es el error clasico, y es justo el numero
    que nadie te da: cuanto sale la escapada completa por cabeza.
    """
    con_precio = [s.price_total for s in stays if s.price_total]
    if not (offer and con_precio):
        return {}
    vuelos = offer.price if party == offer.adults else offer.price * party / max(1, offer.adults)
    cama = min(con_precio)
    total = vuelos + cama
    return {
        "party": party,
        "flights": round(vuelos, 2),
        "stay": round(cama, 2),
        "total": round(total, 2),
        "per_person": round(total / party, 2),
        "per_person_night": round(total / party / max(1, req.nights), 2),
        "useful_hours": offer.useful_hours,
        "cost_per_useful_hour": (
            round(total / party / offer.useful_hours, 2) if offer.useful_hours else None
        ),
    }


def _stays_markdown(
    offer_id: str, req: StayRequest, stays: list[StayOffer], resumen: dict | None = None
) -> str:
    lines = [
        f"### Alojamiento en {req.city}",
        "",
        f"**{req.checkin} -> {req.checkout}** · {req.nights} noches · {req.adults} adultos",
        "",
        "| Precio total | Por noche | Sitio | Alojamiento |",
        "| ---: | ---: | --- | --- |",
    ]
    if resumen:
        lines[3:3] = [
            (
                f"**Escapada completa para {resumen['party']}: {resumen['total']:.0f} EUR** "
                f"({resumen['per_person']:.0f} EUR por persona) = vuelos {resumen['flights']:.0f} "
                f"+ alojamiento {resumen['stay']:.0f}"
            ),
            "",
        ]
    for s in stays[:15]:
        total = f"{s.price_total:.0f} €" if s.price_total else "—"
        night = f"{s.price_per_night:.0f} €" if s.price_per_night else "—"
        lines.append(f"| {total} | {night} | {s.provider} | [{s.name}]({s.url}) |")
    lines += ["", f"Ver en la web: {site_url()}/?offer={offer_id}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# interrail-stays
# --------------------------------------------------------------------------- #
# El Interrail pide cama en CADA parada de la ruta, y lo pide en un solo
# encargo por una razon de GitHub, no de gusto: los workflows que escriben en
# `data/` comparten cola, y GitHub solo guarda UNA ejecucion en espera por cola.
# Cinco encargos seguidos —uno por parada— dejaban correr el primero y el
# ultimo y cancelaban los del medio sin decir nada. Uno con todas las paradas
# no tiene ese problema.

MAX_PARADAS = 8
MAX_NOCHES_PARADA = 14
# Ruta, ciudad, dia de llegada, noches y cuantos vais: cambiar cualquiera de las
# cinco es otra cama y otro precio. Las noches van porque la ruta se puede
# personalizar: llegar el mismo dia y quedarse una noche mas es otra reserva.
# Con la ruta delante (`ir-centro-PRG-…`) era el formato de antes; ahora la cama
# no depende de la ruta (`ir-PRG-…`): Praga del 3 al 5 es la misma venga uno de
# donde venga. Se aceptan los dos para no romper lo ya guardado.
ID_PARADA = re.compile(r"^ir-(?:[a-z]{3,12}-)?[A-Z]{3}-\d{4}-\d{2}-\d{2}-\d{1,2}n-[1-8]$")
# Origen, ciudad, dia y sentido. Sin personas: la tarifa es por persona.
ID_VUELO = re.compile(r"^ir-vuelo-[A-Z]{3}-[A-Z]{3}-\d{4}-\d{2}-\d{2}-(ida|vuelta)$")
MAX_AEROPUERTOS = 4


def _texto_corto(valor: Any, campo: str, largo: int = 60, vacio: bool = False) -> str:
    texto = str(valor or "").strip()
    if not texto and not vacio:
        raise ValueError(f"falta {campo}")
    if len(texto) > largo or any(ord(c) < 32 for c in texto):
        raise ValueError(f"{campo} no vale: {texto[:20]!r}")
    return texto


# Lo lejos del centro que puede quedar una cama: unos treinta minutos andando.
# Lo mismo que `MAX_KM` en `web/js/interrail.js`. Vale para todo el
# alojamiento, no solo el del Interrail: mas lejos, «empieza a fastidiar».
RADIO_KM = 2.5


def paradas_interrail(crudo: str) -> list[dict[str, Any]]:
    """Valida lo que manda la web. Viene de un navegador, asi que no se da
    nada por bueno: el identificador acaba siendo un nombre de fichero y la
    ciudad acaba en una URL de Airbnb."""
    try:
        datos = json.loads(crudo)
    except json.JSONDecodeError as exc:
        raise ValueError(f"las paradas no son JSON: {exc}") from exc
    if not isinstance(datos, list) or not 1 <= len(datos) <= MAX_PARADAS:
        raise ValueError(f"hacen falta entre 1 y {MAX_PARADAS} paradas")

    limpias = []
    for p in datos:
        if not isinstance(p, dict):
            raise ValueError("cada parada es un objeto")
        ident = _texto_corto(p.get("offer_id"), "offer_id", 40)
        if not ID_PARADA.match(ident):
            raise ValueError(f"offer_id no vale: {ident!r}")
        iata = _texto_corto(p.get("iata"), "iata", 3, vacio=True).upper()
        if iata and not re.fullmatch(r"[A-Z]{3}", iata):
            raise ValueError(f"iata no vale: {iata!r}")
        try:
            entra = date.fromisoformat(str(p.get("checkin")))
            sale = date.fromisoformat(str(p.get("checkout")))
        except ValueError as exc:
            raise ValueError(f"fechas no validas en {ident}") from exc
        if not 1 <= (sale - entra).days <= MAX_NOCHES_PARADA:
            raise ValueError(f"{ident}: la salida tiene que ir de 1 a {MAX_NOCHES_PARADA} noches despues")
        limpias.append(
            {
                "offer_id": ident,
                "city": _texto_corto(p.get("city"), "city"),
                "country": _texto_corto(p.get("country"), "country", vacio=True),
                "iata": iata,
                "checkin": entra.isoformat(),
                "checkout": sale.isoformat(),
                "centro": _centro(p.get("lat"), p.get("lon"), ident),
            }
        )
    return limpias


def _centro(lat: Any, lon: Any, ident: str) -> tuple[float, float] | None:
    """El centro de la parada, si viene. Opcional: sin el se busca por nombre,
    como antes; con el, en un recuadro alrededor."""
    if lat is None and lon is None:
        return None
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"centro no valido en {ident}") from exc
    if not (-90 <= la <= 90 and -180 <= lo <= 180):
        raise ValueError(f"centro fuera del mapa en {ident}")
    return (round(la, 5), round(lo, 5))


def vuelos_interrail(crudo: str) -> list[dict[str, Any]]:
    """Los vuelos de entrada y salida de la ruta, validados como las paradas."""
    try:
        datos = json.loads(crudo or "[]")
    except json.JSONDecodeError as exc:
        raise ValueError(f"los vuelos no son JSON: {exc}") from exc
    if not isinstance(datos, list) or len(datos) > 4:
        raise ValueError("como mucho cuatro vuelos")
    limpios = []
    for v in datos:
        if not isinstance(v, dict):
            raise ValueError("cada vuelo es un objeto")
        ident = _texto_corto(v.get("id"), "id", 50)
        if not ID_VUELO.match(ident):
            raise ValueError(f"id de vuelo no vale: {ident!r}")
        origen = _texto_corto(v.get("origen"), "origen", 3).upper()
        if not re.fullmatch(r"[A-Z]{3}", origen):
            raise ValueError(f"origen no vale: {origen!r}")
        aeropuertos = v.get("aeropuertos")
        if (
            not isinstance(aeropuertos, list)
            or not 1 <= len(aeropuertos) <= MAX_AEROPUERTOS
            or not all(isinstance(a, str) and re.fullmatch(r"[A-Z]{3}", a) for a in aeropuertos)
        ):
            raise ValueError(f"aeropuertos no validos en {ident}")
        sentido = v.get("sentido")
        if sentido not in ("ida", "vuelta") or not ident.endswith(sentido):
            raise ValueError(f"sentido no vale en {ident}")
        try:
            dia = date.fromisoformat(str(v.get("fecha")))
        except ValueError as exc:
            raise ValueError(f"fecha no valida en {ident}") from exc
        limpios.append(
            {
                "id": ident,
                "origen": origen,
                "aeropuertos": aeropuertos,
                "fecha": dia.isoformat(),
                "sentido": sentido,
            }
        )
    return limpios


def buscar_vuelo_interrail(v: dict[str, Any], cfg: Config) -> dict[str, Any]:
    """El vuelo mas barato de ese dia, de ida sola, entre los aeropuertos de la
    ciudad.

    Solo Ryanair: es el unico proveedor del proyecto que busca IDA SOLA, y un
    Interrail entra por una ciudad y sale por otra. Google Flights aqui solo
    sabe de ida y vuelta. Por eso cada ciudad lleva varios aeropuertos —Ryanair
    no vuela a Amsterdam pero si a Eindhoven, ni a Paris-CDG pero si a
    Beauvais—: sin ellos casi ninguna ruta tendria precio de vuelo.
    """
    from dataclasses import asdict

    proveedores = [p for p in build_providers(["ryanair"], cfg.search) if hasattr(p, "search_oneway")]
    dia = date.fromisoformat(v["fecha"])
    ruta = Route(origin=v["origen"], origin_name="")
    tramos = []
    for p in proveedores:
        try:
            if v["sentido"] == "ida":
                tramos += p.search_oneway(ruta, dia, destinations=v["aeropuertos"])
            else:
                tramos += p.search_oneway(ruta, dia, inbound=True, destinations=v["aeropuertos"])
        except Exception as exc:  # noqa: BLE001 - sin vuelo, la ruta sigue
            log.warning("Vuelo %s: %s", v["id"], exc)
    tramos = sorted((t for t in tramos if t.price and t.currency == "EUR"), key=lambda t: t.price)
    legs = [asdict(t) for t in tramos[:5]]

    # LOS DIAS DE ALREDEDOR. Un dia antes o despues el mismo vuelo puede costar
    # la mitad, o existir cuando ese dia no hay. Se guarda el mas barato de cada
    # dia de la semana que rodea la fecha, de Ryanair y de Wizz, para que la web
    # proponga moverse si sale a cuenta.
    dias = calendario_interrail(v, cfg)
    # Si Wizz tiene el dia exacto mas barato que Ryanair (o Ryanair no vuela),
    # entra tambien como opcion de ese dia.
    exacto = dias.get(v["fecha"])
    if exacto and exacto["airline"] != "Ryanair" and (not legs or exacto["price"] < legs[0]["price"]):
        legs.insert(0, {**exacto, "provider": "wizzair", "date": v["fecha"], "currency": "EUR"})
    return {
        **v,
        "generated_at": date.today().isoformat(),
        # Los cinco mas baratos: el primero es el que suma, los otros son para
        # quien prefiera otra hora.
        "legs": legs[:5],
        "dias": dias,
    }


# Cuantos dias a cada lado de la fecha se miran.
DIAS_ALREDEDOR = 3


def calendario_interrail(v: dict[str, Any], cfg: Config) -> dict[str, dict]:
    """{dia: el vuelo mas barato de ese dia} entre fecha-3 y fecha+3, de todos
    los aeropuertos de la ciudad, en el sentido del vuelo. Nunca antes de
    mañana: no se propone salir ayer."""
    from .providers import ryanair, wizzair

    dia = date.fromisoformat(v["fecha"])
    desde = max(date.today() + timedelta(days=1), dia - timedelta(days=DIAS_ALREDEDOR))
    hasta = dia + timedelta(days=DIAS_ALREDEDOR)
    if desde > hasta:
        return {}
    intervalo = float((cfg.search or {}).get("min_interval_seconds", 2))
    mejores: dict[str, dict] = {}
    for aeropuerto in v["aeropuertos"]:
        origen, destino = (
            (v["origen"], aeropuerto) if v["sentido"] == "ida" else (aeropuerto, v["origen"])
        )
        fuentes = []
        try:
            fuentes.append(ryanair.precios_por_dia(origen, destino, desde, hasta, intervalo))
        except Exception as exc:  # noqa: BLE001
            log.debug("Calendario Ryanair %s-%s: %s", origen, destino, exc)
        try:
            fuentes.append(wizzair.precios_por_dia(origen, destino, desde, hasta, cfg.search))
        except Exception as exc:  # noqa: BLE001
            log.debug("Calendario Wizz %s-%s: %s", origen, destino, exc)
        for precios in fuentes:
            for d, vuelo in precios.items():
                if d not in mejores or vuelo["price"] < mejores[d]["price"]:
                    mejores[d] = vuelo
    return dict(sorted(mejores.items()))


def cmd_interrail_stays(args: argparse.Namespace) -> int:
    try:
        paradas = paradas_interrail(args.paradas)
        vuelos = vuelos_interrail(getattr(args, "vuelos", "") or "[]")
    except ValueError as exc:
        log.error("Peticion de Interrail rechazada: %s", exc)
        return 2
    adultos = max(1, min(8, int(args.adults or 2)))

    # Los vuelos primero: son dos llamadas rapidas, y si el alojamiento tarda o
    # se cuelga, al menos el precio del vuelo ya esta.
    if vuelos:
        cfg: Config = load_config(args.config)
        store = Store()
        for v in vuelos:
            res = buscar_vuelo_interrail(v, cfg)
            if not args.dry_run:
                store.save_vuelo_interrail(res)
            mejor = res["legs"][0] if res["legs"] else None
            if mejor:
                print(f"Vuelo {v['id']}: {mejor['price']:.0f} EUR {mejor['origin']}->{mejor['destination']}")
            else:
                print(f"Vuelo {v['id']}: sin vuelo")
        if not args.dry_run:
            store.save_indice_interrail()

    fallidas = []
    for p in paradas:
        ns = argparse.Namespace(
            config=args.config,
            offer_id=p["offer_id"],
            city=p["city"],
            country=p["country"],
            iata=p["iata"],
            checkin=p["checkin"],
            checkout=p["checkout"],
            adults=adultos,
            max_total=None,
            summary_out=None,
            dry_run=args.dry_run,
            solo_enteros=True,
            centro=p.get("centro"),
        )
        # Una parada que falla no tumba las demas: media ruta con cama es mejor
        # que ninguna, y la web dice cual falta.
        try:
            codigo = cmd_scan_stays(ns)
        except Exception as exc:  # noqa: BLE001
            log.warning("Parada %s: %s", p["offer_id"], exc)
            codigo = 1
        if codigo:
            fallidas.append(p["offer_id"])

    print(f"\nInterrail: {len(paradas) - len(fallidas)} de {len(paradas)} paradas con cama.")
    return 1 if len(fallidas) == len(paradas) else 0


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #
def cmd_search(args: argparse.Namespace) -> int:
    from .search import SearchRequest, run_search

    cfg: Config = load_config(args.config)
    store = Store()

    noches = str(args.nights or "2-3")
    if "-" in noches:
        nmin, nmax = (int(x) for x in noches.split("-", 1))
    else:
        nmin = nmax = int(noches)

    req = SearchRequest(
        destination=args.dest,
        origin=args.origin or "MAD",
        label=args.label or "",
        max_price=args.max_price,
        nights_min=nmin,
        nights_max=nmax,
        months=args.months,
        weekend_only=not args.any_day,
        adults=args.adults or cfg.party_size,
        depart=args.depart or "",
        return_date=getattr(args, "return") or "",
        desde=args.desde or "",
        hasta=args.hasta or "",
        dias=getattr(args, "dias", "") or "",
        horas=getattr(args, "horas", "") or "",
        solo=getattr(args, "solo", "") or "",
        sin=getattr(args, "sin", "") or "",
        owner=primer_dueno(args.owner),
        owner_name=args.owner_name or "",
    )

    try:
        resultado = run_search(req, cfg, store.load_history())
    except ValueError as exc:
        # Un destino que no se reconoce es un aviso para el usuario, no un
        # fallo del sistema: se guarda con el motivo y la web lo enseña.
        log.warning("%s", exc)
        store.save_search(
            {
                "slug": req.slug,
                "label": req.label or args.dest,
                "request": req.to_dict(),
                "generated_at": date.today().isoformat(),
                "errors": [str(exc)],
                "count": 0,
                "owner": req.owner,
                "owner_name": req.owner_name,
                "offers": [],
            }
        )
        print(f"\n{exc}")
        _publicar_busqueda(
            getattr(args, "clave", ""), {"label": req.label, "errors": [str(exc)], "offers": []}
        )
        return 0

    print(f"\n{req.label or req.destination}: {len(resultado.offers)} viajes")
    for o in resultado.offers[:12]:
        print(
            f"  {o.price:7.2f}EUR  {o.depart_date} {o.depart_time}>{o.return_time} "
            f"{o.nights}n  {o.useful_hours:5.1f}h utiles  {o.destination_name}"
        )
    if not resultado.offers:
        print("  Nada dentro de ese presupuesto. Prueba a subirlo o ampliar meses.")

    rutas_vacias.guardar()
    if args.dry_run:
        return 0

    ruta = store.save_search(resultado.to_dict())
    print(f"\nGuardado en {ruta}")
    _publicar_busqueda(getattr(args, "clave", ""), resultado.to_dict())
    if args.summary_out:
        with open(args.summary_out, "w", encoding="utf-8") as fh:
            fh.write(_search_markdown(resultado))
    return 0


def _publicar_busqueda(clave: str, datos: dict) -> None:
    """La búsqueda de un HOP, también en Firestore (`resultados/busqueda-<clave>`).

    El grupo la está esperando con la página abierta: así la ve en cuanto acaba
    el scraper, sin esperar al despliegue de Pages. La clave la pone la web y
    es lo único que sabe de antemano (el nombre del fichero sale aquí)."""
    if not clave or not re.fullmatch(r"[a-z0-9-]{1,80}", clave):
        return
    from . import nube

    if nube.hay_firebase():
        nube.publicar_resultado(f"busqueda-{clave}", datos)


def _search_markdown(resultado) -> str:
    req = resultado.request
    lines = [
        f"### {req.label or req.destination}",
        "",
        (
            f"Del {req.desde} al {req.hasta}"
            if req.desde and req.hasta
            else f"Desde el {req.desde}"
            if req.desde
            else f"Hasta {req.months} meses vista"
        )
        + f" · {req.nights_min}-{req.nights_max} noches"
        + (f" · maximo {req.max_price:.0f} €" if req.max_price else "")
        + (" · solo findes" if req.weekend_only else ""),
        "",
    ]
    if not resultado.offers:
        lines.append("**Nada dentro de ese presupuesto.** Sube el tope o amplia el horizonte.")
        return "\n".join(lines)

    lines += ["| Precio | Fechas | Horario | Viaje real |", "| ---: | --- | --- | ---: |"]
    for o in resultado.offers[:15]:
        lines.append(
            f"| **{o.price:.0f} €** | {o.depart_date} → {o.return_date} ({o.nights}n) | "
            f"{o.depart_time}–{o.return_time} | {o.useful_hours:.0f} h |"
        )
    lines += ["", f"Ver en la web: {site_url()}/?search={req.slug}"]
    return "\n".join(lines)


def cmd_reindex(args: argparse.Namespace) -> int:
    """Rehace data/searches/index.json a partir de los ficheros que haya.

    Con varias busquedas a la vez, dos runs tocan el indice y el rebase choca.
    En vez de resolver el conflicto a mano, se regenera: el indice es un
    derivado, nunca la fuente de la verdad.
    """
    import json as _json

    store = Store()
    ficheros = [f for f in store.searches_dir.glob("*.json") if f.name != "index.json"]
    if ficheros:
        store.save_search(_json.loads(ficheros[0].read_text(encoding="utf-8")))
    else:
        (store.searches_dir / "index.json").write_text(
            _json.dumps({"searches": []}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    # Y los derivados del alojamiento, que tambien son derivados y tambien se
    # pierden al rehacer el arbol: `data/stays/index.json` (que vuelos tienen
    # cama buscada) y `data/camas.json` (lo que cuesta dormir en cada sitio).
    # Los dos salen de recorrer `data/stays/*.json`, asi que no hay nada que
    # conservar: se vuelven a destilar.
    camas = store.save_beds()
    store.save_indice_interrail()
    print(
        f"Indice rehecho con {len(ficheros)} busquedas "
        f"y {len(camas.get('destinos', {}))} destinos con precio de cama."
    )
    return 0


# --------------------------------------------------------------------------- #
# watch
# --------------------------------------------------------------------------- #
def _origen(valor: str | None) -> str:
    """Normaliza el `--source` de un seguimiento.

    Llega desde un `client_payload`, o sea de fuera: se queda en minusculas, sin
    nada que no sea letra, digito, guion o barra baja, y con 24 caracteres como
    mucho. No es una etiqueta que el usuario escriba, es una de las tres o
    cuatro puertas de entrada que tiene el sistema."""
    limpio = "".join(c for c in (valor or "").strip().lower() if c.isalnum() or c in "-_")
    return limpio[:24]


def cmd_watch(args: argparse.Namespace) -> int:
    from . import watch as W

    cfg: Config = load_config(args.config)

    if args.accion == "list":
        seguimientos = W.listar(incluir_caducados=True)
        print(f"\n{len(seguimientos)} seguimientos")
        for w in seguimientos:
            estado = "caducado" if w.caducado else "activo"
            print(
                f"  [{estado:8}] {w.id}: {w.label or w.destination or 'donde sea'} "
                f"{w.depart or f'proximos {w.months} meses'} "
                f"{'<= ' + str(int(w.max_price)) + ' EUR' if w.max_price else ''} "
                f"{'(mejor visto ' + str(int(w.best_price)) + ')' if w.best_price else ''}"
                f"{' · via ' + w.source if w.source else ''}"
            )
        # Para lo que existe el campo: saber si el test de destinos trae gente
        # o si todo el mundo acaba usando el formulario (#13).
        from collections import Counter

        origenes = Counter(w.source or "sin marcar" for w in seguimientos)
        if len(origenes) > 1 or "sin marcar" not in origenes:
            print("  de donde vienen: " + ", ".join(f"{n} {k}" for k, n in origenes.most_common()))
        return 0

    if args.accion == "add":
        # El id lleva la cuenta dentro: sin eso, dos personas siguiendo "Roma
        # en marzo" comparten id y la segunda pisa el seguimiento de la primera.
        sufijo = f"-{primer_dueno(args.owner).replace('u-', '')}" if args.owner else ""
        # Y lo que lo distingue de otro al mismo sitio: la ventana, los dias y
        # el origen, solo cuando los hay (los de siempre conservan su id).
        extra = "".join(
            f"-{v}"
            for v in (
                (args.desde or "").replace("-", ""),
                f"d{args.dias.replace('-', '')}" if args.dias else "",
                f"h{re.sub(r'[^0-9]+', '', args.horas.replace(',', 'x'))}" if args.horas else "",
                (args.origin or "").lower() if (args.origin or "MAD").upper() != "MAD" else "",
            )
            if v
        )
        ident = args.id or (
            f"{(args.dest or 'todos').lower()}-{args.depart or args.months}{extra}{sufijo}"
        )
        W.anadir(
            W.Watch(
                id=ident,
                label=args.label or args.dest or "Donde sea",
                destination=args.dest or "",
                depart=args.depart or "",
                return_date=getattr(args, "return") or "",
                origin=(args.origin or "MAD").upper(),
                desde=args.desde or "",
                hasta=args.hasta or "",
                dias=args.dias or "",
                horas=args.horas or "",
                months=args.months,
                nights=args.nights or "2-3",
                weekend_only=not args.any_day,
                adults=args.adults or cfg.party_size,
                max_price=args.max_price,
                source=_origen(args.source),
                owner=primer_dueno(args.owner),
                owner_name=args.owner_name or "",
            )
        )
        print(f"Seguimiento '{ident}' guardado.")
        return 0

    if args.accion == "remove":
        borrado = W.borrar(args.id or "", args.owner or "")
        print("Borrado." if borrado else "No existe ese seguimiento (o no es tuyo).")
        return 0

    if args.accion == "remove-search":
        borrada = Store().delete_search(args.id or "", args.owner or "")
        print("Busqueda borrada." if borrada else "No existe esa busqueda (o no es tuya).")
        return 0

    # run: lo que ejecuta el cron cada dia
    store = Store()
    caducados = W.limpiar_caducados()
    if caducados:
        print(f"{caducados} seguimientos caducados retirados.")

    # revisar_todos devuelve el estado de TODOS: los que traen algo y los que no.
    estado = W.revisar_todos(cfg, store.load_history())
    hallazgos = [(w, ofertas) for w, ofertas in estado if ofertas]
    print(f"\n{len(estado)} seguimientos revisados, {len(hallazgos)} con novedades")
    for w, ofertas in hallazgos:
        print(f"  {w.label or w.id}:")
        for o in ofertas:
            print(
                f"     {o.price:7.2f}EUR  {o.depart_date} {o.depart_time or ''} "
                f"{o.destination_name} ({o.airline})"
            )

    # El parte va siempre que haya algo que seguir: saber que se ha mirado y
    # no hay nada es informacion, y ademas confirma que el sistema sigue vivo.
    #
    # Un parte por destinatario: si Ana sigue Roma y tu sigues Praga, a Ana no
    # le interesa Praga ni tiene por que enterarse de lo que sigues tu. Los
    # seguimientos sin cuenta (o de una cuenta sin email) van al buzon de
    # siempre, que es como funcionaba esto antes de que hubiera cuentas.
    rutas_vacias.guardar()

    if estado and not args.no_email:
        hoy = date.today().isoformat()
        state = store.load_state()
        for destino, parte in _partes_por_dueno(estado, cfg, state).items():
            if _mandar_parte(cfg, parte, destino):
                state.setdefault("watch_digest", {})[clave_buzon(destino)] = hoy
        from .notify import push

        if push.configurado():
            for uid, parte in _partes_push(estado, state).items():
                n = push.avisar(uid, push.datos_seguimientos(parte))
                if n:
                    state.setdefault("watch_digest", {})[clave_aparato(uid)] = hoy
                    print(f"Notificacion de seguimientos a {n} aparato(s) de una cuenta.")
        store.save_state(state)
    return 0


def _cuentas_con_aviso() -> tuple[list, dict[str, str]]:
    """Quien recibe avisos: Firestore si esta configurado y, si no, el fichero de
    siempre. Ver `nube.cuentas_para_avisos`."""
    from . import nube

    if nube.hay_firebase():
        return nube.cuentas_para_avisos()
    from . import users as U

    return U.listar(incluir_inactivos=False), {}


def _partes_por_dueno(estado: list, cfg: Config, state: dict | None = None) -> dict[str, list]:
    """Reparte los seguimientos revisados entre los buzones a los que van.

    Cada cuenta dice cada cuanto quiere el parte y si lo quiere tambien los dias
    en que no hay nada. Lo que no tiene dueño (o cuya cuenta no tiene email) va
    al buzon de la configuracion, como antes de que hubiera cuentas.
    """
    ultimos = (state or {}).get("watch_digest", {})
    cuentas, alias = _cuentas_con_aviso()
    por_cuenta = {u.id: u for u in cuentas}
    # Los seguimientos de antes de Firebase llevan el id de la cuenta antigua como
    # dueño: con la cuenta nueva vinculada, el parte le llega a ella.
    for viejo, nuevo in alias.items():
        if nuevo in por_cuenta:
            por_cuenta.setdefault(viejo, por_cuenta[nuevo])
    defecto = (cfg.notify.get("to") or "").strip() if cfg.notify.get("buzon_fijo") else ""
    partes: dict[str, list] = {}
    for w, ofertas in estado:
        cuenta = por_cuenta.get(getattr(w, "owner", "") or "")
        # Con cuenta y email, manda lo que esa cuenta haya encendido (o nada).
        if cuenta and cuenta.email:
            if not cuenta.prefs.get("avisos") or cuenta.prefs.get("canal") == "app":
                continue
            destino, prefs = cuenta.email.strip(), cuenta.prefs
        else:
            destino, prefs = defecto, {}
        if not destino:
            continue
        ultimo = ultimos.get(clave_buzon(destino)) or ultimos.get(destino, "")
        if not _cada_cuanto(str(prefs.get("seguimientos", "diario")), ultimo, prefs):
            continue
        partes.setdefault(destino, []).append((w, ofertas))

    # "Solo cuando haya algo": el parte de "he mirado y no hay nada" confirma que
    # el sistema esta vivo, pero no todo el mundo quiere ese correo cada dia.
    for cuenta in {id(c): c for c in por_cuenta.values()}.values():
        correo = (cuenta.email or "").strip()
        if not correo or correo not in partes:
            continue
        if cuenta.prefs.get("seguimientos_solo_novedades") and not any(
            ofertas for _, ofertas in partes[correo]
        ):
            del partes[correo]
    return partes


def _partes_push(estado: list, state: dict | None = None) -> dict[str, list]:
    """Los seguimientos con novedad de cada cuenta que los quiere en el aparato.

    En el movil solo se avisa si hay algo: el «he mirado y no hay nada» tiene
    sentido como correo diario, no como notificacion."""
    ultimos = (state or {}).get("watch_digest", {})
    cuentas, alias = _cuentas_con_aviso()
    por_cuenta = {u.id: u for u in cuentas}
    for viejo, nuevo in alias.items():
        if nuevo in por_cuenta:
            por_cuenta.setdefault(viejo, por_cuenta[nuevo])
    partes: dict[str, list] = {}
    for w, ofertas in estado:
        cuenta = por_cuenta.get(getattr(w, "owner", "") or "")
        if not cuenta or not cuenta.prefs.get("avisos") or cuenta.prefs.get("canal") not in ("app", "ambos"):
            continue
        ultimo = ultimos.get(clave_aparato(cuenta.id), "")
        if not _cada_cuanto(str(cuenta.prefs.get("seguimientos", "diario")), ultimo, cuenta.prefs):
            continue
        partes.setdefault(cuenta.id, []).append((w, ofertas))
    return {uid: p for uid, p in partes.items() if any(o for _, o in p)}


def _mandar_parte(cfg: Config, estado: list, destinatario: str) -> bool:
    """Manda un parte diario, probando los transportes hasta que uno pase."""
    from .notify import _configured, render

    asunto = render.subject_watch_digest(estado)
    cuerpo = render.render_watch_digest(estado)
    # El elegido primero y los demas detras, SIN REPETIR: esta lista estaba
    # escrita a mano y con `method: smtp` quedaba [smtp, resend, smtp, ...], asi
    # que un SMTP roto se intentaba dos veces y se esperaba dos timeouts.
    from .notify import ORDER

    elegido = cfg.notify.get("method", "resend")
    for candidato in [elegido, *(m for m in ORDER if m != elegido)]:
        try:
            if not _configured(candidato):
                continue
            if candidato == "resend":
                from .notify import resend

                resend.send(asunto, cuerpo, destinatario)
            else:
                from .notify import smtp

                smtp.send_email(asunto, cuerpo, destinatario)
            print(
                f"Parte diario enviado por {candidato} a "
                f"{tapar_correos(destinatario) if destinatario else 'el buzon de siempre'}."
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Parte diario por %s fallo: %s", candidato, exc)
    log.error("No se pudo mandar el parte diario de seguimientos a %s", destinatario)
    return False


# --------------------------------------------------------------------------- #
# skiplag
# --------------------------------------------------------------------------- #
def cmd_skiplag(args: argparse.Namespace) -> int:
    from .search import resolve_destination
    from .skiplag import find_hidden_city

    cfg: Config = load_config(args.config)
    store = Store()
    try:
        iata, ciudad, pais = resolve_destination(args.dest, cfg)
    except ValueError as exc:
        log.error("%s", exc)
        return 1

    dia = date.fromisoformat(args.depart)
    directo = args.direct_price
    if directo is None:
        # Referencia: lo mas barato que tengamos guardado para ese dia y destino
        mismos = [
            o.price for o in store.load_offers()
            if o.destination == iata and o.depart_date == args.depart
        ]
        directo = min(mismos) if mismos else None

    hallazgos = find_hidden_city(iata, dia, cfg, directo)
    print(f"\n{ciudad} el {args.depart}: {len(hallazgos)} billetes con escala ahi")
    if directo:
        print(f"  (referencia directa: {directo:.0f} EUR)")
    for h in hallazgos[:10]:
        print(
            f"  {h.price:7.2f}EUR  billete a {h.ticket_to}  sale {h.depart_time}  "
            f"escala de {h.layover_hours} en {h.destination}  {h.airline}"
        )
    if hallazgos:
        print("\n  OJO: solo ida, sin equipaje facturado, y la vuelta del billete se cancela.")

    if args.dry_run or not hallazgos:
        return 0

    ofertas = [h.to_offer(ciudad, pais) for h in hallazgos]
    payload = {
        "slug": f"skiplag-{iata.lower()}-{args.depart.replace('-', '')}",
        "label": f"Bajarse en la escala · {ciudad} · {args.depart}",
        "request": {"destination": iata, "depart": args.depart, "hidden_city": True},
        "generated_at": date.today().isoformat(),
        "errors": [],
        "count": len(ofertas),
        "offers": [o.to_dict() for o in ofertas],
    }
    print(f"\nGuardado en {store.save_search(payload)}")
    return 0


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# nocturno
# --------------------------------------------------------------------------- #
def toca_nocturno(
    ahora: datetime | None = None,
    state: dict | None = None,
    manual: bool = False,
) -> tuple[bool, str]:
    """Si el barrido de madrugada tiene que correr AHORA. Devuelve (si, porque).

    Hay dos cron para la misma ventana —uno para el horario de verano y otro
    para el de invierno— porque Actions programa en UTC y no sabe de cambios de
    hora. De los dos, solo trabaja el que cae dentro de la ventana peninsular,
    y asi en marzo y en octubre no hay que tocar nada.

    Encima va un cerrojo semanal, porque el planificador de GitHub se retrasa:
    si el cron de las 00:17 UTC se demora hasta la hora del de las 01:17, los
    dos se verian dentro de la ventana y correrian los dos.
    """
    from zoneinfo import ZoneInfo

    ahora = ahora or datetime.now(ZoneInfo("Europe/Madrid"))
    semana = "{}-W{:02d}".format(*ahora.isocalendar()[:2])
    hecha = (state or {}).get("nocturno_semana", "")

    if hecha == semana:
        return False, f"el barrido de la semana {semana} ya esta hecho"
    if manual:
        return True, "lanzado a mano"
    if ahora.hour not in (2, 3):
        return False, f"son las {ahora:%H:%M} peninsulares, fuera de la ventana 02:00-03:59"
    return True, f"{ahora:%H:%M} peninsulares, semana {semana}"


def cmd_nocturno(args: argparse.Namespace) -> int:
    """El guardian del barrido de madrugada. Lo llama el workflow antes de nada."""
    from zoneinfo import ZoneInfo

    store = Store()
    state = store.load_state()
    ahora = datetime.now(ZoneInfo("Europe/Madrid"))
    si, porque = toca_nocturno(ahora, state, manual=args.manual)

    print(f"{'SI' if si else 'NO'} toca: {porque}")
    if si and args.marcar:
        # Se marca ANTES de buscar, no despues. `data/state.json` solo se
        # commitea si el job llega al final, asi que una tanda que se cae deja
        # la marca sin guardar y la semana que viene se puede reintentar; una
        # que termina la deja puesta y el segundo cron no la repite.
        state["nocturno_semana"] = "{}-W{:02d}".format(*ahora.isocalendar()[:2])
        store.save_state(state)

    salida = os.environ.get("GITHUB_OUTPUT")
    if salida:
        with open(salida, "a", encoding="utf-8") as fh:
            fh.write(f"toca={'si' if si else 'no'}\n")
    return 0


def cmd_vapid(args: argparse.Namespace) -> int:
    """Un par de claves nuevo para las notificaciones. Cambiarlo deja muertas las
    suscripciones que ya haya: cada aparato tiene que volver a activarlas."""
    from .notify import push

    privada, publica = push.claves_nuevas()
    print(f"Publica (web/js/notificaciones.js, CLAVE_PUBLICA):\n  {publica}")
    print(f"Privada (secreto VAPID_PRIVATE_KEY del repositorio, no la publiques):\n  {privada}")
    return 0


def cmd_test_email(args: argparse.Namespace) -> int:
    from .config import load_config
    from .notify import notify_offers

    cfg = load_config(args.config)

    demo = FlightOffer(
        provider="ryanair",
        origin="MAD",
        destination="FCO",
        origin_name="Madrid",
        destination_name="Roma",
        depart_date=(date.today() + timedelta(days=30)).isoformat(),
        return_date=(date.today() + timedelta(days=34)).isoformat(),
        nights=4,
        price=38.0,
        baseline=110.0,
        discount_pct=65.5,
        score=92,
        airline="Ryanair",
        deep_link="https://www.ryanair.com",
    )
    # Esto lo lee quien acaba de pegar unos secretos en GitHub, no quien escribio
    # el codigo: una traza de Python no le dice si le falta un secreto o si Gmail
    # le ha dicho que no.
    metodo = args.method or cfg.notify.get("method", "smtp")
    destino = args.to or cfg.notify.get("to", "")

    # PROBAR ES PROBAR ESE. Sin `--solo`, un `--method smtp` que falla lo rescata
    # la cadena —resend, y si no, abrir una issue— y el comando dice "enviado":
    # justo lo contrario de lo que se le ha preguntado. Para un boton que existe
    # para saber si las credenciales estan bien, eso es mentir con exito.
    try:
        used = notify_offers([demo], to=destino, method=metodo, solo=args.solo)
    except RuntimeError as exc:
        print(f"No salio: {exc}")
        return 1
    print(f"Aviso de prueba enviado por {used}.")
    return 0


# --------------------------------------------------------------------------- #
# cuentas
# --------------------------------------------------------------------------- #
def cmd_users(args: argparse.Namespace) -> int:
    """Altas y bajas de cuentas. Lo usa el panel a traves de users.yml."""
    from . import users as U

    # El panel manda la sal y el hash ya calculados por el navegador: la
    # contrasena en claro no viaja nunca. Desde la terminal se pasa --password.
    credencial = (
        {"salt": args.salt, "hash": args.hash, "iterations": args.iterations}
        if args.salt and args.hash
        else None
    )
    # El sobre y las preferencias vienen como JSON porque son varias cosas y las
    # arma el navegador. El sobre es una caja opaca: aqui solo se guarda.
    sobre = _json_arg(args.sobre, "sobre")
    prefs = _json_arg(args.prefs, "prefs")

    if args.accion == "list":
        cuentas = U.listar()
        print(f"\n{len(cuentas)} cuentas" + ("" if U.hay_admin() else " · el panel aun no tiene contrasena"))
        for u in cuentas:
            print(
                f"  [{'activa  ' if u.active else 'inactiva'}] {u.id}  {u.user:<16} "
                f"{u.name}{'  <' + u.email + '>' if u.email else ''}"
            )
        return 0

    if args.accion == "add":
        try:
            u = U.anadir(
                user=args.user or "",
                name=args.name or "",
                password=args.password or "",
                email=args.email or "",
                credencial=credencial,
                sobre=sobre,
                prefs=prefs,
                uid=args.id or "",
            )
        except ValueError as exc:
            print(f"No se pudo crear la cuenta: {exc}")
            return 1
        print(f"Cuenta '{u.user}' creada con id {u.id}.")
        return 0

    if args.accion == "remove":
        print("Cuenta borrada." if U.borrar(args.user or args.id or "") else "No existe esa cuenta.")
        return 0

    if args.accion in ("enable", "disable"):
        ok = U.activar(args.user or args.id or "", args.accion == "enable")
        print("Hecho." if ok else "No existe esa cuenta.")
        return 0

    if args.accion == "passwd":
        if not credencial and not args.password:
            print("Hace falta --password (o --salt/--hash desde el panel).")
            return 1
        ok = U.cambiar_password(
            args.user or args.id or "", args.password or "", credencial, sobre
        )
        print("Contrasena cambiada." if ok else "No existe esa cuenta.")
        return 0

    if args.accion == "prefs":
        ok = U.cambiar_prefs(
            args.user or args.id or "", prefs or {}, args.email or None
        )
        print("Preferencias guardadas." if ok else "No existe esa cuenta.")
        return 0

    if args.accion == "publish":
        # Lo que sube a Pages: lo mismo menos las direcciones de correo.
        destino = Path(args.out or "users.public.json")
        destino.parent.mkdir(parents=True, exist_ok=True)
        destino.write_text(
            json.dumps(U.para_publicar(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"Escrito {destino} sin emails.")
        return 0

    if args.accion == "buzon":
        # La publica en claro y la privada cifrada con la clave maestra: aqui
        # nunca hay nada que se pueda abrir, igual que con el token del sitio.
        caja = _json_arg(args.buzon, "buzon")
        if not caja or not caja.get("pub") or not (caja.get("priv") or {}).get("data"):
            print("Hace falta --buzon con la clave publica y la privada cifrada.")
            return 1
        U.set_buzon(caja)
        print("Buzon de peticiones guardado.")
        return 0

    if args.accion == "site-token":
        # Lo que llega es el token ya cifrado por el navegador con la clave
        # maestra. Ni este proceso ni el log de Actions lo ven en claro.
        cifrado = _json_arg(args.token, "token")
        if not cifrado or not cifrado.get("data"):
            print("Hace falta --token con el token ya cifrado.")
            return 1
        U.set_site_token(cifrado, sobre)
        print("Token del sitio guardado (cifrado).")
        return 0

    # set-admin: la contrasena que abre el panel
    if not credencial and not args.password:
        print("Hace falta --password (o --salt/--hash desde el panel).")
        return 1
    U.set_admin(args.password or "", credencial, sobre)
    print("Contrasena del panel guardada.")
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    """Le pone dueño a lo que no lo tiene. Lo lanza el panel."""
    from . import watch as W

    if not args.owner:
        print("Hace falta --owner.")
        return 1
    seguimientos = W.reclamar(args.owner, args.owner_name or "")
    busquedas = Store().claim_searches(args.owner, args.owner_name or "")
    print(
        f"Asignados a {args.owner_name or args.owner}: "
        f"{seguimientos} seguimientos y {busquedas} busquedas."
    )
    return 0


def cmd_encargos(args: argparse.Namespace) -> int:
    """Recoge los encargos que la web ha apuntado en Firestore y los manda a GitHub.

    Sin la cuenta de servicio no hace nada y sale en verde: el workflow corre
    cada pocos minutos y no puede ponerse rojo mientras Firebase no esta listo.
    """
    from . import nube

    if not (os.environ.get("FIREBASE_SERVICE_ACCOUNT") or os.environ.get("FIRESTORE_EMULATOR_HOST")):
        print("Firebase sin configurar: no hay encargos que recoger.")
        return 0
    db = nube.abrir_firestore()
    cuenta = nube.procesar(nube.AlmacenFirestore(db))
    try:
        viejos = nube.borrar_resultados_viejos(db)
        if viejos:
            print(f"Resultados de más de tres días borrados de Firestore: {viejos}.")
    except Exception as exc:  # noqa: BLE001 - limpiar no puede tumbar la cola
        print(f"No se pudieron limpiar los resultados viejos ({type(exc).__name__}).")
    try:
        hops = nube.limpiar_hops(db)
        if hops:
            print(f"HOP con la fecha pasada, borrados con lo de dentro: {hops}.")
    except Exception as exc:  # noqa: BLE001 - lo mismo: la cola va primero
        print(f"No se pudieron limpiar los HOP ({type(exc).__name__}).")
    # Las ilustraciones subidas desde el panel: si hay alguna esperando, se
    # levanta el workflow que las escribe en el repo y las publica.
    try:
        from .ilustraciones import COLECCION

        if list(db.collection(COLECCION).select([]).limit(1).stream()):
            nube.despachar_github("ilustraciones", {})
            print("Hay ilustraciones subidas desde el panel: se publican.")
    except Exception as exc:  # noqa: BLE001 - la cola va primero
        print(f"No se pudieron mirar las ilustraciones subidas ({type(exc).__name__}).")
    print(
        f"Encargos: {cuenta['enviado']} enviados, {cuenta['rechazado']} rechazados, "
        f"{cuenta['error']} con error, {cuenta['atascado']} atascados, "
        f"{cuenta['borrado']} viejos borrados, {cuenta['abiertas']} cuentas pendientes abiertas."
    )
    return 0


def cmd_ilustraciones(args: argparse.Namespace) -> int:
    """Pasa `ilustraciones/` a la web (WebP e indice). Con --recoger, antes
    escribe lo subido desde el panel; con --borrar, lo quita de Firestore
    (despues de publicarlo: si el push falla, sigue ahi para la proxima)."""
    from . import ilustraciones as I

    pendientes = I.RAIZ / ".ilustraciones-recogidas"
    hay_nube = bool(os.environ.get("FIREBASE_SERVICE_ACCOUNT") or os.environ.get("FIRESTORE_EMULATOR_HOST"))
    if args.borrar:
        if hay_nube and pendientes.exists():
            from . import nube

            ids = [x for x in pendientes.read_text(encoding="utf-8").split() if x]
            I.borrar(nube.abrir_firestore(), ids)
            print(f"{len(ids)} subidas borradas de Firestore.")
        pendientes.unlink(missing_ok=True)
        return 0
    if args.recoger and hay_nube:
        from . import nube

        ids = I.recoger(nube.abrir_firestore())
        pendientes.write_text("\n".join(ids), encoding="utf-8")
        print(f"{len(ids)} subidas recogidas del panel.")
    indice = I.construir()
    sin = [c["ruta"] for c in indice["ciudades"] if not c["aeropuertos"]]
    print(f"{len(indice['ciudades'])} ciudades con ilustracion, {len(indice['por_iata'])} aeropuertos.")
    if sin:
        print("Sin aeropuerto (pon un aeropuertos.txt): " + ", ".join(sin))
    return 0


def cmd_migrar_issues(args: argparse.Namespace) -> int:
    """Pasa las issues a Firestore. Sin --escribir solo cuenta y comprueba la conexion.

    Solo imprime recuentos: el log de un workflow de un repo publico lo lee cualquiera
    y una peticion de cuenta lleva un nombre y un usuario.
    """
    from . import issues_a_nube

    r = issues_a_nube.ejecutar(escribir=args.escribir)
    por_tipo = ", ".join(f"{n} {t}" for t, n in r["por_tipo"].items()) or "ninguna"
    print(f"Issues leidas: {r['issues']} ({por_tipo}), con {r['comentarios']} comentarios.")
    if "firestore" in r:
        print(f"Firestore: {r['firestore']}, {r['ya_guardadas']} issues ya guardadas.")
    if not args.escribir:
        print("Simulacro: no se ha escrito nada. Repite con --escribir para guardarlas.")
        return 0
    guardado = ", ".join(f"{n} {t}" for t, n in r["guardado_por_tipo"].items())
    print(f"Escritas: {r['escritas']}. En Firestore ahora: {guardado}.")
    if not r["ok"]:
        print("ERROR: lo guardado no cuadra con lo enviado.")
        return 1
    print("Comprobado: lo guardado cuadra con lo enviado.")
    return 0


def cmd_migrar_cuentas(args: argparse.Namespace) -> int:
    """Copia las cuentas de data/users.json a Firestore. Sin --escribir, solo cuenta.

    Solo imprime recuentos: el log de un workflow de un repo publico lo lee cualquiera.
    """
    from . import cuentas_a_nube, nube
    from . import users as U

    cuentas = U.listar()
    almacen = None
    if args.escribir or nube.hay_firebase():
        almacen = cuentas_a_nube.AlmacenFirestore(nube.abrir_firestore())
    r = cuentas_a_nube.migrar(cuentas, almacen, args.escribir)
    print(f"Cuentas leidas: {r['cuentas']} ({r['con_correo']} con correo, {r['activas']} activas).")
    if not args.escribir:
        if almacen is not None:
            print(f"Firestore: accesible, {almacen.contar().get('total', 0)} cuentas antiguas ya guardadas.")
        print("Simulacro: no se ha escrito nada. Repite con --escribir para copiarlas.")
        return 0
    print(f"Escritas: {r['escritas']}. En Firestore ahora: {r['guardado'].get('total', 0)} cuentas antiguas.")
    if not r["ok"]:
        print("ERROR: lo guardado no cuadra con lo enviado.")
        return 1
    print("Comprobado: lo guardado cuadra con lo enviado.")
    return 0


def _json_arg(crudo: str | None, que: str) -> dict | None:
    """Un argumento que viaja como JSON. Si viene roto, se dice y se sigue."""
    if not crudo:
        return None
    try:
        valor = json.loads(crudo)
    except json.JSONDecodeError as exc:
        log.warning("El %s no es JSON valido (%s); se ignora", que, exc)
        return None
    return valor if isinstance(valor, dict) else None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tripfinder", description="Buscador de chollos de vuelo.")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--config", help="Ruta a watchlist.yml")
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("scan-flights", help="Busca vuelos, guarda resultados y notifica")
    f.add_argument("--dry-run", action="store_true", help="No escribe ni envia email")
    f.add_argument("--no-email", action="store_true")
    f.add_argument("--limit", type=int, default=120, help="Ofertas maximas a publicar en la web")
    f.add_argument(
        "--diferir-avisos",
        action="store_true",
        help="No escribe a nadie ahora: aparca los avisos para el siguiente scan",
    )
    f.add_argument(
        "--nocturno",
        action="store_true",
        help="Marca lo encontrado como salido del barrido de madrugada",
    )
    f.set_defaults(func=cmd_scan_flights)

    es = sub.add_parser("scan-escalas", help="Viajes con escala propia por un aeropuerto puente")
    es.add_argument("--dry-run", action="store_true")
    es.add_argument("--puentes", default="", help="Puentes concretos, separados por comas")
    es.set_defaults(func=cmd_scan_escalas)

    og = sub.add_parser("scan-origenes", help="El tablon de otras ciudades de salida")
    og.add_argument("--dry-run", action="store_true")
    og.add_argument("--origenes", default="", help="Origenes concretos, separados por comas")
    og.set_defaults(func=cmd_scan_origenes)

    n = sub.add_parser(
        "nocturno", help="Dice si toca el barrido de madrugada (lo usa scan-nocturno.yml)"
    )
    n.add_argument("--manual", action="store_true", help="Salta la ventana horaria (dispatch)")
    n.add_argument("--marcar", action="store_true", help="Apunta la semana si toca")
    n.set_defaults(func=cmd_nocturno)

    s = sub.add_parser("scan-stays", help="Busca alojamiento para una oferta concreta")
    s.add_argument("--offer-id", required=True)
    s.add_argument("--city", help="Fuerza la ciudad si la oferta no esta en offers.json")
    s.add_argument("--iata")
    s.add_argument("--country", help="Pais del destino (desambigua la ciudad)")
    s.add_argument("--checkin")
    s.add_argument("--checkout")
    s.add_argument("--adults", type=int)
    s.add_argument("--max-total", type=float, dest="max_total")
    s.add_argument("--summary-out", help="Escribe un resumen en markdown en este fichero")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument(
        "--solo-enteros",
        action="store_true",
        help="Solo pisos y casas enteras: nada de habitaciones",
    )
    s.set_defaults(func=cmd_scan_stays)

    ir = sub.add_parser(
        "interrail-stays",
        help="Busca alojamiento entero en cada parada de una ruta de Interrail",
    )
    ir.add_argument("--paradas", required=True, help="JSON con la lista de paradas")
    ir.add_argument("--vuelos", default="[]", help="JSON con los vuelos de entrada y salida")
    ir.add_argument("--adults", type=int, default=2)
    ir.add_argument("--dry-run", action="store_true")
    ir.set_defaults(func=cmd_interrail_stays)

    b = sub.add_parser("search", help="Busqueda personalizada a un destino concreto")
    b.add_argument("--dest", default="", help="IATA (FCO) o ciudad (Roma). Vacio = a cualquier sitio")
    b.add_argument("--origin", default="", help="IATA de salida (MAD, BCN, AGP...). Vacio = MAD")
    b.add_argument("--label", help="Nombre de la busqueda para la web")
    b.add_argument("--max-price", type=float, dest="max_price")
    b.add_argument("--nights", help="2, o un rango como 2-4")
    b.add_argument("--months", type=int, default=12, help="Hasta cuantos meses buscar")
    b.add_argument("--any-day", action="store_true", help="No limitarse a fines de semana")
    b.add_argument("--depart", help="Fecha exacta de ida (YYYY-MM-DD)")
    b.add_argument("--return", dest="return", help="Fecha exacta de vuelta (YYYY-MM-DD)")
    # El termino medio entre saber la fecha y no tener ni idea: "en marzo", "la
    # semana del 3". Dentro del tramo se busca el mejor dia, que es lo que se
    # quiere decir con fechas flexibles.
    b.add_argument("--desde", help="Primer dia del tramo en que puedes viajar (YYYY-MM-DD)")
    b.add_argument("--hasta", help="Ultimo dia del tramo (YYYY-MM-DD)")
    b.add_argument("--dias", default="", help="Dias de ida y vuelta, 0=lunes: 0-3 es de lunes a jueves")
    b.add_argument(
        "--clave",
        default="",
        help="Una clave corta (a-z, 0-9, -) para dejar el resultado tambien en Firestore: la usa el modo HOP",
    )
    b.add_argument(
        "--horas",
        default="",
        help="Franjas: salida ida, llegada ida, salida vuelta, llegada vuelta. '6-12,,16-24,'",
    )
    b.add_argument("--solo", default="", help="Solo estos destinos, en codigos IATA: 'OPOLISFAO' u 'OPO,LIS'")
    b.add_argument("--sin", default="", help="Ninguno de estos destinos, en codigos IATA")
    b.add_argument("--adults", type=int)
    b.add_argument("--summary-out")
    b.add_argument("--owner", default="", help="Id de la cuenta que la pide")
    b.add_argument("--owner-name", dest="owner_name", default="")
    b.add_argument("--dry-run", action="store_true")
    b.set_defaults(func=cmd_search)

    k = sub.add_parser(
        "skiplag", help="Billetes que hacen escala en tu destino y salen mas baratos"
    )
    k.add_argument("--dest", required=True, help="Donde quieres bajarte (IATA o ciudad)")
    k.add_argument("--depart", required=True, help="Fecha de ida (YYYY-MM-DD)")
    k.add_argument("--direct-price", type=float, dest="direct_price",
                   help="Precio del vuelo directo con el que comparar")
    k.add_argument("--dry-run", action="store_true")
    k.set_defaults(func=cmd_skiplag)

    v = sub.add_parser("watch", help="Seguimientos: viajes que se vigilan a diario")
    v.add_argument("accion", choices=["add", "list", "remove", "remove-search", "run"])
    v.add_argument("--id")
    v.add_argument("--dest", default="")
    v.add_argument("--label")
    v.add_argument("--depart")
    v.add_argument("--return", dest="return")
    v.add_argument("--origin", default="", help="IATA de salida (por defecto, Madrid)")
    v.add_argument("--desde", default="", help="Ventana: primer dia en que se puede salir")
    v.add_argument("--hasta", default="", help="Ventana: ultimo dia")
    v.add_argument("--dias", default="", help="Dos dias de la semana, '0-3' = lunes a jueves")
    v.add_argument("--horas", default="", help="Las franjas horarias, como en `search --horas`")
    v.add_argument("--nights")
    v.add_argument("--months", type=int, default=6)
    v.add_argument("--adults", type=int)
    v.add_argument("--max-price", type=float, dest="max_price")
    v.add_argument("--any-day", action="store_true")
    v.add_argument(
        "--source",
        default="",
        help="De donde sale el seguimiento: 'formulario', 'test'... (queda guardado)",
    )
    v.add_argument("--owner", default="", help="Id de la cuenta a la que pertenece")
    v.add_argument("--owner-name", dest="owner_name", default="")
    v.add_argument("--no-email", action="store_true")
    v.set_defaults(func=cmd_watch)

    c = sub.add_parser("users", help="Cuentas de la web: quien entra y de quien es cada cosa")
    c.add_argument(
        "accion",
        choices=[
            "add", "list", "remove", "passwd", "prefs",
            "enable", "disable", "set-admin", "site-token", "buzon", "publish",
        ],
    )
    c.add_argument("--out", help="publish: donde escribir el users.json sin emails")
    c.add_argument("--user", help="Nombre con el que entra (o el id)")
    c.add_argument("--id", help="Id de la cuenta, si se quiere fijar")
    c.add_argument("--name", help="Como se le llama en la web")
    c.add_argument("--email", default="")
    c.add_argument("--password", help="Solo para uso local: se hashea aqui mismo")
    c.add_argument("--salt", help="Sal en base64 (la calcula el panel)")
    c.add_argument("--hash", help="PBKDF2-SHA256 en base64 (lo calcula el panel)")
    c.add_argument("--iterations", type=int, default=0)
    c.add_argument("--sobre", help="JSON: la clave maestra cifrada con su contrasena")
    c.add_argument("--prefs", help="JSON: que correos quiere y cada cuanto")
    c.add_argument("--token", help="JSON: el token del sitio, ya cifrado por el navegador")
    c.add_argument("--buzon", help="JSON: el buzon de peticiones (publica + privada cifrada)")
    c.set_defaults(func=cmd_users)

    cl = sub.add_parser("claim", help="Asigna a una cuenta lo que no tiene dueño")
    cl.add_argument("--owner", required=True, help="Id de la cuenta")
    cl.add_argument("--owner-name", dest="owner_name", default="")
    cl.set_defaults(func=cmd_claim)

    sub.add_parser(
        "encargos", help="Recoge los encargos de Firestore y levanta el workflow de cada uno"
    ).set_defaults(func=cmd_encargos)

    mc = sub.add_parser("migrar-cuentas", help="Copia las cuentas de antes a Firestore (cuenta)")
    mc.add_argument("--escribir", action="store_true", help="Guarda de verdad en Firestore")
    mc.set_defaults(func=cmd_migrar_cuentas)

    mi = sub.add_parser("migrar-issues", help="Pasa las issues a Firestore (sin escribir, cuenta)")
    mi.add_argument("--escribir", action="store_true", help="Guarda de verdad en Firestore")
    mi.set_defaults(func=cmd_migrar_issues)

    sub.add_parser("reindex", help="Rehace el indice de busquedas").set_defaults(func=cmd_reindex)

    rh = sub.add_parser("revisar-hops", help="Mira si siguen en pie los vuelos guardados en los HOP")
    rh.set_defaults(func=cmd_revisar_hops)

    t = sub.add_parser("test-email", help="Envia un aviso de ejemplo")
    t.add_argument("--to")
    t.add_argument("--method", choices=["resend", "smtp"])
    t.add_argument(
        "--solo",
        action="store_true",
        help="Probar SOLO ese transporte, sin la cadena de respaldo",
    )
    t.set_defaults(func=cmd_test_email)

    il = sub.add_parser("ilustraciones", help="Pasa las ilustraciones de cada ciudad a la web")
    il.add_argument("--recoger", action="store_true", help="Antes, escribe lo subido desde el panel")
    il.add_argument("--borrar", action="store_true", help="Quita de Firestore lo ya publicado")
    il.set_defaults(func=cmd_ilustraciones)

    v = sub.add_parser("vapid", help="Genera las claves de las notificaciones push")
    v.set_defaults(func=cmd_vapid)
    return p


def cmd_revisar_hops(args: argparse.Namespace) -> int:
    """¿Sigue en pie cada vuelo guardado en un HOP? Lo apunta en la propuesta."""
    from . import nube, revisar_hop

    if not nube.hay_firebase():
        print("Sin FIREBASE_SERVICE_ACCOUNT: no hay HOP que revisar.")
        return 0
    cuenta = revisar_hop.revisar(nube.abrir_firestore())
    print("HOP: " + ", ".join(f"{k} {v}" for k, v in cuenta.items()))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args))
