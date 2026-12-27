"""Compara todas las entradas, una a una, con y sin costes sobre los mismos datos.

Uso: python comparar.py BTC-USDT ETH-USDT SOL-USDT ... --velas 30000
"""
import argparse
import asyncio

import aiohttp

import backtest as B
import config as C
from estrategia import niveles_serie, senales
from exchange import BingX

INICIO = 1439  # mismo punto de partida para todas
COSTE = B.COSTE_LADO


def media(r):
    return sum(r) / len(r) if r else 0.0


def evaluar(datos):
    """{estrategia: (resultados netos, sin costes, 1ª mitad, 2ª mitad)}"""
    original = C.CFG.entrada
    niveles = [niveles_serie(v, C.CFG) for v in datos]
    out = {}
    for nombre in C.PERFILES:
        C.usar(nombre)
        neto, bruto, mitades = [], [], ([], [])
        for velas, niv in zip(datos, niveles):
            lista = [(i, x) for i, x in senales(velas, C.CFG) if i >= INICIO]
            corte = INICIO + (len(velas) - INICIO) // 2
            for k, (ini, fin) in enumerate(((INICIO, corte), (corte, len(velas)))):
                trozo = [(i, x) for i, x in lista if ini <= i < fin]
                B.COSTE_LADO = COSTE
                r = B.simular(velas[:fin], trozo, True, niv)
                mitades[k].extend(r)
                neto += r
                B.COSTE_LADO = 0.0
                bruto += B.simular(velas[:fin], trozo, True, niv)
        out[nombre] = (neto, bruto, *mitades)
    B.COSTE_LADO = COSTE
    C.usar(original)
    return out


def informe(resultados):
    print(f"\n{'Estrategia':<11}{'ops':>6}{'R/op neto':>11}{'R/op sin costes':>17}{'PF':>6}{'1ª mitad':>10}{'2ª mitad':>10}")
    pasan = []
    for nombre, (neto, bruto, m1, m2) in resultados.items():
        gana, pierde = sum(x for x in neto if x > 0), -sum(x for x in neto if x < 0)
        pf = gana / pierde if pierde else 0.0
        print(f"{nombre:<11}{len(neto):>6}{media(neto):>+11.3f}{media(bruto):>+17.3f}{pf:>6.2f}"
              f"{media(m1):>+10.3f}{media(m2):>+10.3f}")
        if len(neto) >= 100 and pf > 1.2 and media(m1) > 0 and media(m2) > 0:
            pasan.append(nombre)
    print("\nPasan (100+ ops, PF>1.2, dos mitades en positivo): " + (", ".join(pasan) or "NINGUNA"))


async def main():
    a = argparse.ArgumentParser()
    a.add_argument("simbolos", nargs="+")
    a.add_argument("--velas", type=int, default=30000)
    a = a.parse_args()
    datos = []
    async with aiohttp.ClientSession() as s:
        ex = BingX(s)
        for sim in a.simbolos:
            velas = await B.historico(ex, sim, a.velas)
            print(f"{sim}: {len(velas)} velas")
            if len(velas) > INICIO + 2000:
                datos.append(velas)
    if datos:
        print("Calculando…")
        informe(evaluar(datos))


if __name__ == "__main__":
    asyncio.run(main())
