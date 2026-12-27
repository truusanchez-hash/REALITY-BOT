"""Prueba combinaciones de filtros por tramos de tiempo.

Divide el histórico en 4 tramos. Una combinación debe cumplir los criterios en los 3
primeros; el 4º no se usa para elegir y sirve de comprobación final.
Optimiza por separado cada estrategia activa (ENTRADA), sin los límites de cartera.
Uso: python backtest_opt.py BTC-USDT ETH-USDT SOL-USDT --velas 30000
"""
import argparse
import asyncio
import itertools
import statistics
from dataclasses import replace

import aiohttp

import config as C
from backtest import historico, resumen, simular
from estrategia import senales
from exchange import BingX

REJILLA = dict(pendiente_max=[0.0, 0.02, 0.03], seguir_tendencia=[False, True], puntos_min=[0, 2],
               rsi_long=[25.0, 30.0], min_rb=[1.0, 1.2])
REJILLA_RETRO = dict(tp_r=[1.5, 2.0], stop_min_pct=[0.3, 0.5], velas_retroceso=[4, 8], vol_retroceso=[0.0, 1.0])
REJILLA_TEND = dict(adx_min=[20.0, 25.0, 30.0], stop_tend_atr=[1.5, 2.0, 3.0], tp_r=[2.0, 3.0])
REJILLA_TRAMPA = dict(trampa_velas=[24, 48, 96], tp_r=[1.5, 2.0], stop_min_pct=[0.3, 0.5], vol_min=[1.0, 1.5])
REJILLA_IMPULSO = dict(tp_r=[1.5, 2.0, 3.0], stop_min_pct=[0.3, 0.5], tendencia_dia=[True, False])
REJILLAS = {"reversion": REJILLA, "retroceso": REJILLA_RETRO, "tendencia": REJILLA_TEND,
            "trampa": REJILLA_TRAMPA, "impulso": REJILLA_IMPULSO}
TRAMOS = 4


def metricas(r):
    """(operaciones, profit factor, caída máx. en R, Sharpe por operación)."""
    gana, pierde = sum(x for x in r if x > 0), -sum(x for x in r if x < 0)
    acum = pico = caida = 0.0
    for x in r:
        acum += x
        pico = max(pico, acum)
        caida = max(caida, pico - acum)
    desv = statistics.pstdev(r) if len(r) > 1 else 0
    return (len(r), gana / pierde if pierde else (99.0 if gana else 0.0), caida,
            statistics.mean(r) / desv if desv else 0.0)


def cumple(r, min_ops):
    n, pf, caida, sharpe = metricas(r)
    return n >= min_ops and pf > 1.3 and caida < 8 and sharpe > 0.3


def evaluar(datos, cambios):
    """Resultados por tramo, sumando todas las monedas en orden temporal."""
    original = C.CFG
    if "rsi_long" in cambios:
        cambios = dict(cambios, rsi_short=100 - cambios["rsi_long"])
    C.CFG = replace(original, **cambios)
    try:
        tramos = [[] for _ in range(TRAMOS)]
        for velas, cache in datos:
            inicio = C.VENTANA - 1
            largo = (len(velas) - inicio) // TRAMOS
            lista = senales(velas, C.CFG)
            for t in range(TRAMOS):
                ini, fin = inicio + t * largo, inicio + (t + 1) * largo
                trozo = [(i, x) for i, x in lista if ini <= i < fin]
                tramos[t] += simular(velas[:fin], trozo, True, cache)
        return tramos
    finally:
        C.CFG = original


def informe(datos, min_ops):
    buenas, todas = [], []
    rejilla = REJILLAS[C.CFG.entrada]
    claves = list(rejilla)
    for valores in itertools.product(*rejilla.values()):
        cambios = dict(zip(claves, valores))
        tramos = evaluar(datos, cambios)
        elegir = [x for r in tramos[:-1] for x in r]  # el tramo final no interviene
        todas.append((sum(elegir) / len(elegir) if elegir else -99.0, cambios, elegir))
        if all(cumple(r, min_ops) for r in tramos[:-1]):
            buenas.append((min(metricas(r)[1] for r in tramos[:-1]), cambios, tramos[-1]))
    if not buenas:
        print("\nNinguna combinación cumple en los 3 tramos. No pases a real con estos datos.")
        print("Las 3 mejores por media en los tramos de selección:")
        for _, cambios, r in sorted(todas, key=lambda b: b[0], reverse=True)[:3]:
            print(f" {cambios}\n  " + resumen("Resultado", r))
        return
    buenas.sort(key=lambda b: b[0], reverse=True)
    for _, cambios, final in buenas[:5]:
        print(f"\n{cambios}\n " + resumen("Tramo final (no usado para elegir)", final)
              + ("\n CUMPLE" if cumple(final, min_ops) else "\n NO CUMPLE: descartar"))


async def main():
    a = argparse.ArgumentParser()
    a.add_argument("simbolos", nargs="+")
    a.add_argument("--velas", type=int, default=12000)
    a.add_argument("--min-ops", type=int, default=30)
    a = a.parse_args()
    datos = []
    async with aiohttp.ClientSession() as s:
        ex = BingX(s)
        for sim in a.simbolos:
            velas = await historico(ex, sim, a.velas)
            print(f"{sim}: {len(velas)} velas")
            if len(velas) > C.VENTANA + 1000:
                datos.append((velas, {}))
    for nombre in C.ENTRADAS:
        C.usar(nombre)
        print(f"\n=== {nombre} ===")
        informe(datos, a.min_ops)


if __name__ == "__main__":
    asyncio.run(main())
