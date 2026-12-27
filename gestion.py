"""Lógica de tamaño y salida. La usan el bot y el backtest: se prueba lo mismo que se opera."""
import config as C

COSTE = 0.0015  # margen sobre la entrada para que el "break even" cubra comisiones


def signo(lado):
    return 1 if lado == "LONG" else -1


def cantidad(equity, disponible, precio, stop):
    """Tamaño para perder RIESGO_PCT del capital si salta el stop, con topes."""
    por_unidad = abs(precio - stop) + precio * 0.0012  # comisiones y deslizamiento
    qty = equity * C.RIESGO_PCT / 100 / por_unidad
    tope = min(C.MAX_NOCIONAL, disponible * C.APALANCAMIENTO * 0.9)
    return max(min(qty, tope / precio), 0.0)


def precio_tp1(pos):
    """Línea base (u objetivo), pero nunca por debajo de tp1_r veces el riesgo."""
    s = signo(pos["lado"])
    minimo = pos["entrada"] + s * pos["tp1_r"] * abs(pos["entrada"] - pos["stop_ini"])
    return s * max(s * pos["base"], s * minimo)


def break_even(pos):
    s = signo(pos["lado"])
    return s * max(s * pos["stop"], s * pos["entrada"] * (1 + s * COSTE))


def al_cierre_de_vela(pos, vela, niv):
    """Actualiza pos con una vela cerrada. Devuelve (nuevo_stop, motivo_de_salida o None)."""
    s = signo(pos["lado"])
    pos["velas"] += 1
    pos["base"] = niv["base"]
    favorable = vela["high"] if s == 1 else vela["low"]
    pos["extremo"] = s * max(s * pos["extremo"], s * favorable)

    if not pos["parcial"]:
        if s * (vela["close"] - precio_tp1(pos)) >= 0:
            return pos["stop"], "parcial"
        riesgo = abs(pos["entrada"] - pos["stop_ini"])
        if (pos["sin_avance"] and pos["velas"] > pos["sin_avance"]
                and s * (vela["close"] - pos["entrada"]) < C.SIN_AVANCE_R * riesgo):
            return pos["stop"], "sin avance"
        if pos["max_velas"] and pos["velas"] >= pos["max_velas"]:
            return pos["stop"], "tiempo sin llegar a la base"
        return pos["stop"], None

    banda = niv["sup"] if s == 1 else niv["inf"]
    if s * (favorable - banda) >= 0:
        pos["toco_banda"] = True
    if pos["toco_banda"]:
        vela_en_contra = s * (vela["close"] - vela["open"]) < 0
        dentro = s * (vela["close"] - banda) < 0
        if vela_en_contra and dentro:
            return pos["stop"], "agotamiento en la banda contraria"

    k = C.TRAIL_ATR_EXTREMO if pos["toco_banda"] else C.TRAIL_ATR
    trail = pos["extremo"] - s * k * niv["atr"]
    nuevo = s * max(s * pos["stop"], s * trail)  # el stop solo avanza
    if s * (vela["close"] - nuevo) <= 0:
        return pos["stop"], "trailing"
    return nuevo, None
