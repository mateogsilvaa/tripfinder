"""Casos de búsqueda que se perdían al agrupar por salida demasiado pronto."""

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tripfinder import cli, duraciones, mixtos, search
from tripfinder.config import Config, Route
from tripfinder.models import FlightOffer, Leg, StayOffer
from tripfinder.providers import ryanair, wizzair
from tripfinder.store import Store

RUTA = Route(origin="MAD", origin_name="Madrid", destinations=["PSA"])


def tramo(ida=True, **cambios):
    t = Leg(
        provider="ryanair" if ida else "wizzair",
        airline="Ryanair" if ida else "Wizz Air",
        origin="MAD" if ida else "PSA", destination="PSA" if ida else "MAD",
        date="2027-02-18" if ida else "2027-02-21",
        time="18:45" if ida else "21:25", price=19.99 if ida else 39.99,
        deep_link="https://example.com/ida" if ida else "https://example.com/vuelta",
        found_at="2027-01-15T12:00:00+00:00" if ida else "2027-01-15T11:00:00+00:00",
    )
    return replace(t, **cambios)


def test_dos_tramos_sin_pareja_sobreviven_a_la_segunda_agrupacion_y_al_disco(tmp_path):
    [o] = mixtos.mezclar([], sueltos=[tramo(), tramo(False), tramo(price=29.99)], origen="MAD")
    assert (o.price, o.nights, o.price_out, o.price_back) == (59.98, 3, 19.99, 39.99)
    assert (o.airline, o.airline_back) == ("Ryanair", "Wizz Air")
    assert (o.deep_link, o.deep_link_back) == (tramo().deep_link, tramo(False).deep_link)
    assert o.found_at == tramo(False).found_at

    # La ida de la mañana gana por precio. La de la tarde debe poder
    # elegirse al filtrar y el viaje de otra duración debe seguir disponible.
    barata = replace(o, provider="ryanair", airline_back="", price=55, depart_time="06:10",
                     price_out=15, price_back=40, deep_link_back="")
    regreso = replace(barata, return_date="2027-02-20", price=65, nights=2)
    primera = cli._dedupe([barata, regreso, o, replace(o, price=81)])
    assert not barata.alternatives
    [mejor] = primera
    assert len(mejor.alternatives) == 2
    assert mejor.alternatives[0]["price"] == 59.98
    assert mejor.alternatives[0]["deep_link_back"] == tramo(False).deep_link
    assert mejor.alternatives[1]["return_date"] == "2027-02-20"
    store = Store(tmp_path / "data")
    store.save_tablon("MAD", "Madrid", cli._dedupe(primera))
    [copia] = store.load_tablon("MAD")
    assert copia.alternatives == mejor.alternatives


@pytest.mark.parametrize("cambios", [
    {"currency": "PLN"}, {"adults": 2}, {"price": 0}, {"price": float("nan")},
    {"destination": "BCN"}, {"date": "2027-02-29"}, {"airline": "RYANAIR"},
    {"deep_link": ""}, {"date": "2027-02-26"},
])
def test_no_mezclar_tramos_incompatibles_o_sin_enlace(cambios):
    assert not mixtos.mezclar([], sueltos=[tramo(), tramo(False, **cambios)], origen="MAD")


def test_rotacion_del_calendario_cruza_de_mes_y_aisla_un_fallo(monkeypatch):
    anio = date.today().year + 1
    fecha = f"{anio}-01-31"
    consultadas = []

    def simular(desde, hasta, inicio, fin, intervalo):
        consultadas.append((desde, hasta, inicio, fin))
        if desde == "MAD":
            raise ValueError("Mes incompleto")
        return {f"{anio}-02-02": {
            "origin": "PSA", "destination": "MAD", "airline": "Ryanair", "time": "21:00",
            "price": 18, "deep_link": "https://example.com/vuelta",
        }}

    monkeypatch.setattr(ryanair, "precios_por_dia", simular)
    solo_ida = tramo(date=fecha, provider="wizzair", airline="Wizz Air")
    cfg = {"meses_mixtos": 1, "nights_min": 2, "nights_max": 3}
    [vuelta] = mixtos.completar_ryanair([], [solo_ida], "MAD", cfg, ["PSA"])
    assert len(consultadas) == 2
    assert all(c[2] == date(anio, 2, 1) and c[3].month == 2 for c in consultadas)
    [o] = mixtos.mezclar([], sueltos=[solo_ida, vuelta], origen="MAD")
    assert o.nights == 2 and o.price == 37.99


def test_se_miran_los_dias_intermedios_sin_pedir_meses_extra():
    ini = date(date.today().year + 1, 2, 1)
    fin = ini + timedelta(days=19)
    req = search.SearchRequest(destination="PSA", desde=str(ini), hasta=str(fin), weekend_only=False,
                               nights_min=2, nights_max=4)
    sondas = [(ini, ini + timedelta(days=2)), (ini + timedelta(days=15), ini + timedelta(days=17))]
    opciones = search._fechas_de_calendario(req, sondas)
    assert len(opciones) == 18 + 17 + 16
    assert (ini + timedelta(days=1), ini + timedelta(days=5)) in opciones
    assert all(ini <= a < b <= fin for a, b in opciones)
    for especifica in (replace(req, weekend_only=True), replace(req, dias="0-3"), replace(req, depart=str(ini))):
        assert search._fechas_de_calendario(especifica, sondas) == sondas


def test_mismo_vuelo_solo_la_combinacion_encaja_en_horas_y_presupuesto(monkeypatch):
    ida = date.today() + timedelta(days=12)
    regreso = ida + timedelta(days=5)
    base = FlightOffer(provider="ryanair", origin="MAD", destination="PSA", depart_date=str(ida),
                       return_date=str(regreso), nights=5, airline="Ryanair", price=50,
                       depart_time="06:30", return_time="08:30", price_out=20, price_back=30)
    tarde = replace(base, price=85, price_out=55, depart_time="18:45")
    wizz = replace(base, provider="wizzair", airline="Wizz Air", return_time="21:25",
                   price=93, price_out=72, price_back=21)
    ry = SimpleNamespace(name="ryanair", _base_params=lambda r: {}, _paginate=lambda *a: [base, tarde])
    wz = SimpleNamespace(name="wizzair", buscar_fechas=lambda *a: [wizz])
    monkeypatch.setattr(search, "build_providers", lambda *a: [ry, wz])
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    req = search.SearchRequest(destination="PSA", depart=str(ida), return_date=str(regreso), adults=1,
                               horas="17-22,,20-24,", max_price=80)
    [o] = search.run_search(req, Config(), {}, max_queries=1).offers
    assert o.mixed and o.price == 76 and o.nights == 5
    assert o.depart_time == "18:45" and o.return_time == "21:25"
    assert not search.run_search(replace(req, max_price=75), Config(), {}, max_queries=1).offers


def test_un_solo_proveedor_de_calendario_puede_encontrar_un_viaje(monkeypatch):
    ini = date(date.today().year + 1, 2, 1)
    ida, regreso = ini + timedelta(days=1), ini + timedelta(days=4)

    def calendario(*args):
        return ({str(ida): {"price": {"amount": 20, "currencyCode": "EUR"}}},
                {str(regreso): {"price": {"amount": 40, "currencyCode": "EUR"}}})

    proveedor = wizzair.WizzairProvider({"adults": 1})
    monkeypatch.setattr(search, "build_providers", lambda *a: [proveedor])
    monkeypatch.setattr(wizzair, "destinos_desde", lambda *a: ["PSA"])
    monkeypatch.setattr(proveedor, "_aprender_duraciones", lambda *a: None)
    monkeypatch.setattr(duraciones, "guardar", lambda: None)
    monkeypatch.setattr(proveedor, "_ventana", calendario)
    req = search.SearchRequest(destination="PSA", adults=1, weekend_only=False,
                               desde=str(ini), hasta=str(ini + timedelta(days=9)))
    [o] = search.run_search(req, Config(), {}, max_queries=1).offers
    assert (o.depart_date, o.return_date, o.price) == (str(ida), str(regreso), 60)


def test_una_tarifa_truncada_no_borra_la_pagina_y_llegar_de_madrugada_no_suma_noche(monkeypatch):
    bien = {
        "outbound": {"departureDate": "2027-03-05T06:00:00", "arrivalAirport": {"iataCode": "PSA"}},
        "inbound": {"departureDate": "2027-03-07T23:40:00", "arrivalDate": "2027-03-08T01:55:00"},
        "summary": {"price": {"value": 54.10}, "duration": 3},
    }
    tarifas = [None, {"outbound": 5}, {**bien, "summary": {"price": {"value": -12}}}, bien]
    monkeypatch.setattr(ryanair, "get_json", lambda *a, **k: {"fares": tarifas})
    [o] = ryanair.RyanairProvider({})._paginate({}, RUTA, 20)
    assert (o.price, o.nights, o.return_arrive_time) == (54.10, 2, "01:55")


def test_un_grupo_no_paga_dos_veces_los_mismos_vuelos():
    o = FlightOffer(provider="ryanair", origin="MAD", destination="PSA", depart_date="2027-03-05",
                    adults=2, price=126)
    cama = StayOffer(provider="prueba", name="Hotel", url="https://example.com", price_total=100)
    total = cli._trip_summary(o, [cama], party=2, req=SimpleNamespace(nights=2))
    assert total["total"] == 226 and total["per_person"] == 113


def test_wizz_no_confunde_limite_con_calendario_vacio_y_reanuda_en_otro_barrido(monkeypatch):
    monkeypatch.setattr(wizzair, "_cache", {})
    monkeypatch.setattr(wizzair, "throttle", lambda *a: None)
    vacia = SimpleNamespace(status_code=429)
    respuestas = [vacia, SimpleNamespace(
        status_code=200,
        json=lambda: {"outboundFlights": [
            None, {"price": {"amount": 20}},
            {"departureDate": "2027-02-25", "price": {"amount": "NaN", "currencyCode": "EUR"}},
            {"departureDate": "2027-02-18", "price": {"amount": 19.99, "currencyCode": "EUR"}},
        ], "returnFlights": []},
    )]
    monkeypatch.setattr(wizzair, "_post", lambda *a: respuestas.pop(0))
    p = wizzair.WizzairProvider({})
    for _ in range(2):
        assert p._ventana(RUTA, "PSA", "2027-02-01", "2027-02-28") == ({}, {})
    assert len(p.errores) == 1 and len(respuestas) == 1
    otro = wizzair.WizzairProvider({})
    ida, vuelta = otro._ventana(RUTA, "PSA", "2027-02-01", "2027-02-28")
    assert set(ida) == {"2027-02-18"} and not vuelta
    assert len(otro.errores) == 1  # también avisa de la fila sin fecha


def test_ryanair_ignora_dias_truncados_y_no_vende_la_ida_por_el_total(monkeypatch):
    def fila(dia, importe, **extra):
        return {"day": dia, "price": {"value": importe, "currencyCode": "EUR"}, **extra}

    fares = [None, {"day": "2027-02-18", "price": False}, fila("2027-02-12", False),
             fila("2027-02-12", float("inf")), fila("2027-02-18", 32.67),
             fila("2027-02-17", 11.99, soldOut=True), fila("2027-02-18", 44.12)]
    monkeypatch.setattr(ryanair, "get_json", lambda *a, **k: {"outbound": {"fares": fares}})
    dias = ryanair.precios_por_dia("MAD", "PSA", date(2027, 2, 1), date(2027, 2, 28))
    assert set(dias) == {"2027-02-18"} and dias["2027-02-18"]["price"] == 32.67
    solo_ida = {
        "outbound": {"departureDate": "2027-02-18T18:45:00", "arrivalAirport": {"iataCode": "PSA"}},
        "summary": {"price": {"value": 32.67}},
    }
    monkeypatch.setattr(ryanair, "get_json", lambda *a, **k: {"fares": [solo_ida]})
    assert not ryanair.RyanairProvider({})._paginate({}, RUTA, 20)


@pytest.mark.parametrize("fallo", ["red", "incompleta"])
def test_un_fallo_al_paginar_no_oculta_las_tarifas_anteriores(monkeypatch, fallo):
    def pedir(*args, params, **kwargs):
        if params["offset"]:
            if fallo == "red":
                raise TimeoutError("sin conexión")
            return {"status": "incompleta"}
        return {"fares": [
            {
                "outbound": {"departureDate": f"2027-03-{dia:02d}", "arrivalAirport": {"iataCode": "PSA"}},
                "inbound": {"departureDate": f"2027-03-{dia + 2:02d}"},
                "summary": {"price": {"value": 54.10}},
            }
            for dia in range(1, ryanair.PAGE_SIZE + 1)
        ]}

    monkeypatch.setattr(ryanair, "get_json", pedir)
    proveedor = ryanair.RyanairProvider({})
    for _ in range(2):
        fechas = {o.depart_date for o in proveedor._paginate({}, RUTA, 60)}
        assert len(fechas) == ryanair.PAGE_SIZE
    assert len(proveedor.errores) == 1
    assert "MAD" in proveedor.errores[0]


def test_una_vuelta_desde_otro_aeropuerto_no_se_ofrece_como_directa():
    tarifa = {
        "outbound": {"departureDate": "2027-03-05", "arrivalAirport": {"iataCode": "PSA"}},
        "inbound": {"departureDate": "2027-03-07", "departureAirport": {"iataCode": "FCO"}},
        "summary": {"price": {"value": 36.15}},
    }
    assert ryanair.RyanairProvider._parse(tarifa, RUTA, "EUR") is None
