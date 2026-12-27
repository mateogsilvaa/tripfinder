"""Escala propia: dos low cost por un puente, sin red.

Se le da a `Escalas` un falso buscador de Ryanair y un falso calendario, y se
mira que cuadre las horas, que no ofrezca lo que ya hay en directo y que la
oferta lleve sus cuatro tramos."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from tripfinder import cli, escalas
from tripfinder.escalas import Escalas, combinar, espera, salidas_de_finde
from tripfinder.models import Leg
from tripfinder.store import Store

VIERNES = date(2027, 3, 5)
DOMINGO = date(2027, 3, 7)


def _fare(dep, arr, dia, sale, llega, precio, ciudad=""):
    return {
        "outbound": {
            "departureAirport": {"iataCode": dep},
            "arrivalAirport": {"iataCode": arr, "city": {"name": ciudad or arr}, "countryName": "X"},
            "departureDate": f"{dia}T{sale}:00",
            "arrivalDate": f"{dia}T{llega}:00",
            "price": {"value": precio},
        }
    }


def _falso(respuestas):
    llamadas = []

    def consultar(url, params=None, **_):
        llamadas.append(params)
        clave = (params["departureAirportIataCode"], params.get("arrivalAirportIataCodes", ""),
                 params["outboundDepartureDateFrom"])
        fares = [f for f in respuestas.get(clave, [])
                 if f["outbound"]["departureDate"][11:16] >= params.get("outboundDepartureTimeFrom", "00:00")]
        return {"fares": fares}

    return consultar, llamadas


def _calendario(monkeypatch, ida, vuelta):
    def falso(origen, destino, desde, hasta, intervalo=2):
        return ida if origen == "MAD" else vuelta

    monkeypatch.setattr(escalas.ryanair, "precios_por_dia", falso)


def test_espera_cuenta_minutos_y_rechaza_lo_que_no_encaja():
    assert espera("10:00", "13:30") == 210
    assert espera("13:30", "10:00") is None
    assert espera("", "10:00") is None


def test_salidas_de_finde_son_viernes_desde_la_semana_que_viene():
    dias = salidas_de_finde(3, hoy=date(2027, 3, 1))
    assert [d.weekday() for d in dias] == [4, 4, 4]
    assert dias[0] >= date(2027, 3, 8)


def test_casa_ida_y_vuelta_por_el_puente_con_margen(monkeypatch):
    _calendario(
        monkeypatch,
        {VIERNES.isoformat(): {"price": 20, "time": "07:00", "arrive": "09:15"}},
        {DOMINGO.isoformat(): {"price": 25, "time": "20:00", "arrive": "22:10"}},
    )
    consultar, _ = _falso({
        # Desde Bergamo ese viernes: Tirana sin directo, Roma con directo.
        ("BGY", "", VIERNES.isoformat()): [
            _fare("BGY", "TIA", VIERNES, "13:00", "14:30", 15, "Tirana"),
            _fare("BGY", "FCO", VIERNES, "12:30", "13:30", 9, "Roma"),
        ],
        ("TIA", "BGY", DOMINGO.isoformat()): [_fare("TIA", "BGY", DOMINGO, "11:00", "12:40", 18)],
    })
    b = Escalas({"margen_horas": 3}, directos={"FCO", "BGY"}, consultar=consultar)
    ofertas = b.buscar("MAD", "Madrid", "BGY", [VIERNES], [2])
    assert [o.destination for o in ofertas] == ["TIA"]
    o = ofertas[0]
    assert o.via == "BGY" and o.via_name == "Bérgamo"
    assert o.price == 20 + 15 + 18 + 25
    assert o.stops == 1 and o.nights == 2
    assert o.escala_ida == 13 * 60 - (9 * 60 + 15)
    assert o.escala_vuelta == 20 * 60 - (12 * 60 + 40)
    assert [t["origin"] + t["destination"] for t in o.tramos] == ["MADBGY", "BGYTIA", "TIABGY", "BGYMAD"]
    assert o.depart_time == "07:00" and o.return_arrive_time == "22:10"


def test_sin_margen_en_el_puente_no_hay_viaje(monkeypatch):
    _calendario(
        monkeypatch,
        {VIERNES.isoformat(): {"price": 20, "time": "07:00", "arrive": "11:00"}},
        {DOMINGO.isoformat(): {"price": 25, "time": "20:00", "arrive": "22:10"}},
    )
    consultar, llamadas = _falso({
        # Sale a las 12:00: solo una hora despues de aterrizar.
        ("BGY", "", VIERNES.isoformat()): [_fare("BGY", "TIA", VIERNES, "12:00", "13:30", 15)],
    })
    b = Escalas({"margen_horas": 3}, directos=set(), consultar=consultar)
    assert b.buscar("MAD", "Madrid", "BGY", [VIERNES], [2]) == []
    # Y se le pregunta a Ryanair ya con la hora minima, no despues.
    assert llamadas[0]["outboundDepartureTimeFrom"] == "14:00"


def test_si_el_mas_barato_de_vuelta_sale_antes_busca_uno_que_cuadre(monkeypatch):
    _calendario(
        monkeypatch,
        {VIERNES.isoformat(): {"price": 20, "time": "07:00", "arrive": "09:00"}},
        # El mas barato del domingo sale a las 10:00, antes de llegar al puente.
        {DOMINGO.isoformat(): {"price": 10, "time": "10:00", "arrive": "12:00"}},
    )
    consultar, _ = _falso({
        ("BGY", "", VIERNES.isoformat()): [_fare("BGY", "RIX", VIERNES, "13:00", "17:00", 30)],
        ("RIX", "BGY", DOMINGO.isoformat()): [_fare("RIX", "BGY", DOMINGO, "08:00", "10:00", 30)],
        ("BGY", "MAD", DOMINGO.isoformat()): [_fare("BGY", "MAD", DOMINGO, "17:00", "19:10", 40)],
    })
    b = Escalas({"margen_horas": 3}, directos=set(), consultar=consultar)
    [o] = b.buscar("MAD", "Madrid", "BGY", [VIERNES], [2])
    assert o.tramos[3]["time"] == "17:00"
    assert o.price == 20 + 30 + 30 + 40


def test_pide_la_ventana_entera_para_que_el_mas_barato_no_oculte_una_conexion(monkeypatch):
    viernes, domingo = VIERNES.isoformat(), DOMINGO.isoformat()
    _calendario(monkeypatch, {viernes: {"price": 20, "time": "06:00", "arrive": "08:40"}},
                {domingo: {"price": 15, "time": "23:00", "arrive": "01:25"}})
    consultar, llamadas = _falso({
        ("STN", "", viernes): [_fare("STN", "ALC", VIERNES, "13:30", "17:00", 25)],
        ("ALC", "STN", domingo): [_fare("ALC", "STN", DOMINGO, "08:15", "10:00", 16)],
        ("STN", "MAD", domingo): [_fare("STN", "MAD", DOMINGO, "15:00", "18:20", 21)],
    })
    b = Escalas({}, directos=set(), consultar=consultar)
    [o] = b.buscar("MAD", "Madrid", "STN", [VIERNES], [2])
    assert o.escala_vuelta == 300 and o.price == 82
    assert llamadas[0]["outboundDepartureTimeFrom"] == "11:40"
    assert llamadas[0]["outboundDepartureTimeTo"] == "18:40"
    assert llamadas[-1]["outboundDepartureTimeFrom"] == "13:00"
    assert llamadas[-1]["outboundDepartureTimeTo"] == "20:00"


def test_combinar_rechaza_vuelta_antes_que_ida():
    def leg(o, d, dia, sale, llega):
        return Leg("ryanair", "Ryanair", o, d, dia, sale, 10, arrive=llega)

    assert combinar(
        leg("MAD", "BGY", "2027-03-05", "07:00", "09:00"),
        leg("BGY", "TIA", "2027-03-05", "13:00", "14:00"),
        leg("TIA", "BGY", "2027-03-05", "15:00", "16:00"),
        leg("BGY", "MAD", "2027-03-05", "20:00", "22:00"),
        origen_nombre="Madrid", via_nombre="Bérgamo",
    ) is None


def test_tope_de_consultas(monkeypatch):
    _calendario(monkeypatch, {}, {})
    consultar, llamadas = _falso({})
    b = Escalas({"max_consultas": 0}, directos=set(), consultar=consultar)
    assert b.desde("BGY", VIERNES, "10:00") == []
    assert llamadas == []


def test_cruce_de_medianoche_en_el_calendario(monkeypatch):
    viernes = VIERNES.isoformat()
    sabado = (VIERNES + timedelta(days=1)).isoformat()
    tarifa = {
        "day": viernes, "departureDate": f"{viernes}T21:35:00",
        "arrivalDate": f"{sabado}T00:15:00", "price": {"value": 20},
    }
    monkeypatch.setattr(escalas.ryanair, "get_json", lambda *a, **k: {"outbound": {"fares": [tarifa]}})
    dias = escalas.ryanair.precios_por_dia("MAD", "MLA", VIERNES, VIERNES)
    assert dias[viernes]["arrive_date"] == sabado


def test_no_conecta_con_un_vuelo_del_dia_anterior_y_busca_otra_ida(monkeypatch):
    viernes, domingo = VIERNES.isoformat(), DOMINGO.isoformat()
    _calendario(monkeypatch, {
        viernes: {"price": 20, "time": "21:35", "arrive": "00:15", "arrive_date": "2027-03-06"},
    }, {domingo: {"price": 25, "time": "21:45", "arrive": "00:40", "arrive_date": "2027-03-08"}})
    respuestas = {
        ("MLA", "", viernes): [_fare("MLA", "BCN", VIERNES, "06:55", "09:10", 15)],
        ("BCN", "MLA", domingo): [_fare("BCN", "MLA", DOMINGO, "16:30", "18:45", 18)],
    }
    consultar, llamadas = _falso(respuestas)
    b = Escalas({}, directos=set(), consultar=consultar)
    assert not b.buscar("MAD", "Madrid", "MLA", [VIERNES], [2])
    assert not any(c["departureAirportIataCode"] == "MLA" for c in llamadas)
    # Una alternativa de mañana permite viajar y la última llegada a casa
    # de madrugada no invalida ninguna conexión.
    respuestas[("MAD", "MLA", viernes)] = [_fare("MAD", "MLA", VIERNES, "07:00", "09:40", 35)]
    respuestas[("MLA", "", viernes)].append(_fare("MLA", "BCN", VIERNES, "13:45", "16:00", 30))
    [o] = b.buscar("MAD", "Madrid", "MLA", [VIERNES], [2])
    assert o.depart_time == "07:00" and o.price == 108
    assert o.tramos[-1]["arrive_date"] == "2027-03-08"
    assert o.nights == 2 and o.escala_vuelta == 180


def test_descarta_el_regreso_que_aterriza_despues_del_vuelo_a_casa(monkeypatch):
    viernes, domingo = VIERNES.isoformat(), DOMINGO.isoformat()
    _calendario(monkeypatch, {viernes: {"price": 20, "time": "07:00", "arrive": "09:00"}},
                {domingo: {"price": 15, "time": "09:45", "arrive": "13:15"}})
    tarde = _fare("ALC", "STN", DOMINGO, "23:10", "00:50", 8)
    tarde["outbound"]["arrivalDate"] = "2027-03-08T00:50:00"
    respuestas = {
        ("STN", "", viernes): [_fare("STN", "ALC", VIERNES, "13:30", "17:00", 25)],
        ("ALC", "STN", domingo): [tarde],
    }
    consultar, _ = _falso(respuestas)
    b = Escalas({}, directos=set(), consultar=consultar)
    assert not b.buscar("MAD", "Madrid", "STN", [VIERNES], [2])
    respuestas[("ALC", "STN", domingo)].append(_fare("ALC", "STN", DOMINGO, "05:00", "06:20", 16))
    [o] = b.buscar("MAD", "Madrid", "STN", [VIERNES], [2])
    assert o.return_time == "05:00" and o.escala_vuelta == 205 and o.price == 76


@pytest.mark.parametrize("posicion", [0, 2])
def test_el_barrido_no_hereda_escalas_imposibles_de_un_tablon_antiguo(tmp_path, posicion):
    ida = (date.today() + timedelta(days=8)).isoformat()
    vuelta = (date.today() + timedelta(days=10)).isoformat()
    tramos = [
        Leg("ryanair", "Ryanair", "MAD", "MLA", ida, "06:10", 10, arrive="09:00"),
        Leg("ryanair", "Ryanair", "MLA", "BCN", ida, "13:00", 11, arrive="15:20"),
        Leg("ryanair", "Ryanair", "BCN", "MLA", vuelta, "07:30", 12, arrive="10:00"),
        Leg("ryanair", "Ryanair", "MLA", "MAD", vuelta, "14:00", 13, arrive="16:30"),
    ]
    nombres = {"origen_nombre": "Madrid", "via_nombre": "Malta"}
    ok = combinar(*tramos, **nombres)
    store = Store(tmp_path)
    store.save_tablon("MAD", "Madrid", [ok])
    assert len(cli._escalas_vigentes(store, "MAD")) == 1
    ok.tramos[posicion].update(time="21:35", arrive="00:15")
    ok.tramos[posicion].pop("arrive_date", None)
    ok.tramos[posicion + 1]["time"] = "06:55"
    if posicion == 0:
        ok.escala_ida = 400
    else:
        ok.escala_vuelta = 400
    store.save_tablon("MAD", "Madrid", [ok])
    assert not cli._escalas_vigentes(store, "MAD")
    tramos[posicion].time = "21:35"
    tramos[posicion].arrive = "00:15"
    tramos[posicion + 1].time = "06:55"
    assert combinar(*tramos, **nombres) is None
