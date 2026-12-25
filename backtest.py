"""Simulación con velas históricas:  python backtest.py BTC-USDT ETH-USDT --velas 6000

Usa las mismas señales y salidas que el bot. Resultado en R (1 R = lo arriesgado).
"""
import argparse
import asyncio

import aiohttp

from bingx import BingX
from bot import CFG, RIESGO, SALIDA, TF, BASE_URL, MINUTOS
from estrategia import analizar
from salidas import indicadores, mejor_stop, nivel_parcial, nueva_posicion, revisar_vela, signo, stop_entrada

DESLIZAMIENTO = 0.0003  # por lado


def simular(k):
    res, pos = [], None
    ind = None
    for i in range(500, len(k)):
        v = k[i]
        if pos:
            d = signo(pos)
            fin = None
            # pesimista: dentro de la vela primero el stop
            if (v["low"] <= pos["stop"]) if d == 1 else (v["high"] >= pos["stop"]):
                fin = min(v["open"], pos["stop"]) if d == 1 else max(v["open"], pos["stop"])
            else:
                if not pos["parcial_hecho"]:
                    n = nivel_parcial(pos, ind["base"])
                    if (v["high"] >= n) if d == 1 else (v["low"] <= n):
                        f = SALIDA.parcial_pct / 100
                        pos["cobrado"] = f * (n - pos["entrada"]) * d
                        pos["resto"] = 1 - f
                        pos["parcial_hecho"] = True
                        pos["stop"] = mejor_stop(pos, stop_entrada(pos, SALIDA))
                ind = indicadores(k[i - 499:i + 1])
                if revisar_vela(pos, v, ind, SALIDA) or (v["close"] - pos["stop"]) * d <= 0:
                    fin = v["close"]
            if fin is not None:
                coste = 2 * (SALIDA.comision + DESLIZAMIENTO) * pos["entrada"]
                res.append((pos["cobrado"] + pos["resto"] * (fin - pos["entrada"]) * d - coste) / pos["r"])
                pos = None
            continue
        x = analizar(k[i - 499:i + 1], CFG)
        if x:
            dist = abs(x["entrada"] - x["stop"]) / x["entrada"]
            if dist * 100 <= RIESGO["max_stop_pct"] and dist <= 0.6 / RIESGO["apalancamiento"]:
                pos = nueva_posicion(x["lado"], x["entrada"], x["stop"], 1, SALIDA, x["time"])
                pos.update(cobrado=0.0, resto=1.0)
                ind = indicadores(k[i - 499:i + 1])
    return res


def resumen(nombre, res):
    if not res:
        return f"{nombre:14} sin operaciones"
    gan, per = sum(r for r in res if r > 0), -sum(r for r in res if r <= 0)
    total = pico = caida = 0.0
    for r in res:
        total += r
        pico = max(pico, total)
        caida = max(caida, pico - total)
    return (f"{nombre:14} ops {len(res):4} · acierto {100 * sum(r > 0 for r in res) / len(res):3.0f}% · "
            f"total {total:+7.1f} R · media {total / len(res):+.2f} R · "
            f"factor {gan / per if per else float('inf'):.2f} · peor caída {caida:.1f} R")


async def historico(api, simbolo, cuantas):
    velas, fin = {}, None
    while len(velas) < cuantas:
        p = {"symbol": simbolo, "interval": TF, "limit": 1440}
        if fin:
            p["endTime"] = fin
        d = await api.publico("/openApi/swap/v3/quote/klines", p)
        antes = len(velas)
        for x in d:
            velas[int(x["time"])] = {"time": int(x["time"]), **{c: float(x[c]) for c in
                                     ("open", "high", "low", "close", "volume")}}
        if len(velas) == antes:
            break
        fin = min(velas) - 1
    return [velas[t] for t in sorted(velas)][-cuantas - 1:-1]


async def main():
    a = argparse.ArgumentParser()
    a.add_argument("simbolos", nargs="+")
    a.add_argument("--velas", type=int, default=6000)
    args = a.parse_args()
    todas = []
    async with aiohttp.ClientSession() as s:
        api = BingX(s, BASE_URL, BASE_URL)
        for simbolo in args.simbolos:
            r = simular(await historico(api, simbolo, args.velas))
            todas += r
            print(resumen(simbolo, r))
    print(resumen("TOTAL", todas))


if __name__ == "__main__":
    asyncio.run(main())
