"""Lógica de salida. La usan igual el bot y el backtest.

1) Stop inicial fijo en el exchange.
2) Al llegar a la línea base (o a PARCIAL_R): cierre parcial y stop a la entrada.
3) Stop dinámico: extremo alcanzado -/+ TRAIL_ATR x ATR.
4) Al tocar la banda contraria se ciñe a TRAIL_ATR_FINAL x ATR.
5) Agotamiento: tras tocar la banda, vela que vuelve a entrar en ella (o RSI extremo
   con vela contraria) -> se cierra todo a mercado.
"""
from dataclasses import dataclass

from estrategia import ema, rma, rsi


@dataclass
class Salida:
    parcial_pct: float = 50.0     # 0 = sin cierre parcial
    parcial_r: float = 1.0        # parcial al ganar estas R, o antes al tocar la base
    trail_atr: float = 3.0
    trail_atr_final: float = 1.2
    banda_salida: float = 3.0     # zona de agotamiento: EMA +/- esto x ATR
    rsi_long: float = 70.0        # RSI de agotamiento de un LONG
    rsi_short: float = 30.0       # RSI de agotamiento de un SHORT
    comision: float = 0.0005      # por lado


def indicadores(velas, ema_len=55, rsi_len=20):
    h, l, c = ([k[x] for k in velas] for x in ("high", "low", "close"))
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                          for i in range(1, len(c))]
    return dict(base=ema(c, ema_len)[-1], atr=rma(tr, ema_len)[-1], rsi=rsi(c, rsi_len)[-1])


def signo(pos):
    return 1 if pos["lado"] == "LONG" else -1


def nivel_parcial(pos, base):
    """Precio de la parte parcial: lo primero que llegue entre PARCIAL_R y la línea base."""
    d = signo(pos)
    por_r = pos["entrada"] + d * pos["r"] * pos["parcial_r"]
    if base is None or (base - pos["entrada"]) * d < 0.5 * pos["r"]:
        return por_r
    return min(por_r, base) if d == 1 else max(por_r, base)


def stop_entrada(pos, cfg):
    """Break-even contando las dos comisiones."""
    return pos["entrada"] * (1 + signo(pos) * 2 * cfg.comision)


def mejor_stop(pos, nuevo):
    """El stop solo se mueve a favor."""
    return max(pos["stop"], nuevo) if pos["lado"] == "LONG" else min(pos["stop"], nuevo)


def revisar_vela(pos, vela, ind, cfg):
    """Con una vela CERRADA: actualiza extremo y stop. Devuelve True si hay agotamiento."""
    d = signo(pos)
    largo = d == 1
    pos["extremo"] = max(pos["extremo"], vela["high"]) if largo else min(pos["extremo"], vela["low"])
    banda = ind["base"] + d * cfg.banda_salida * ind["atr"]
    if (vela["high"] >= banda) if largo else (vela["low"] <= banda):
        pos["en_banda"] = True
    contraria = (vela["close"] - vela["open"]) * d < 0
    if pos["en_banda"] and contraria:
        dentro = (banda - vela["close"]) * d > 0
        rsi_ext = ind["rsi"] >= cfg.rsi_long if largo else ind["rsi"] <= cfg.rsi_short
        if dentro or rsi_ext:
            return True
    if pos["parcial_hecho"] or pos["en_banda"]:
        k = cfg.trail_atr_final if pos["en_banda"] else cfg.trail_atr
        pos["stop"] = mejor_stop(pos, pos["extremo"] - d * k * ind["atr"])
    return False


def nueva_posicion(lado, entrada, stop, cantidad, cfg, time):
    return dict(lado=lado, entrada=entrada, stop=stop, r=abs(entrada - stop), cantidad=cantidad,
                extremo=entrada, en_banda=False, parcial_hecho=False, parcial_r=cfg.parcial_r,
                ultima_vela=time, abierta=time)
