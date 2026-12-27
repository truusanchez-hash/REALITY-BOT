"""Señales sobre la envolvente EMA 55 ± 4 ATR.

- retoque (principal): el precio toca la banda, vuelve a la línea media y toca otra vez la banda.
- trampa: adaptada de "Reversal Trap Probability Bands" © BigBeluga, licencia CC BY-NC-SA 4.0
  (https://creativecommons.org/licenses/by-nc-sa/4.0/). Uso no comercial.
  Cambios: portado a Python, añadidos filtros (desviación, RSI, color de vela, volumen,
  riesgo/beneficio) y la señal de retoque sobre las mismas bandas.
"""
from dataclasses import dataclass


@dataclass
class Config:
    ema_len: int = 55
    multiplicador: float = 4.0       # anchura de las bandas (x ATR)
    rsi_len: int = 20
    min_rb: float = 1.0              # beneficio/riesgo mínimo hasta la línea media
    # retoque
    confirmar: bool = False          # False: avisa al tocar. True: espera vela a favor
    velas_confirmacion: int = 5
    max_velas_patron: int = 150      # máximo de velas entre el 1er y el 2º toque
    stop_atr_retoque: float = 1.0    # stop más allá de la banda (x ATR 100)
    vol_pico: float = 2.0            # volumen vs media 20 para sumar una estrella
    calidad_min: int = 0             # estrellas mínimas (0 a 3)
    # trampa
    desviacion_min: float = 4.0      # la mecha debe alejarse al menos estos ATR de la base
    ventana_trampa: int = 10         # máximo de velas seguidas fuera de la banda
    separacion: int = 10             # velas mínimas entre señales
    rsi_long: float = 30.0
    rsi_short: float = 70.0
    stop_atr: float = 0.5            # margen del stop (x ATR 100)
    vol_min: float = 0.0             # volumen vs media 20 (0 = sin filtro)


def ema(v, n):
    out = [None] * len(v)
    if len(v) < n:
        return out
    prev = sum(v[:n]) / n
    out[n - 1] = prev
    a = 2 / (n + 1)
    for i in range(n, len(v)):
        prev = a * v[i] + (1 - a) * prev
        out[i] = prev
    return out


def rma(v, n):
    out = [None] * len(v)
    if len(v) < n:
        return out
    prev = sum(v[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(v)):
        prev = (prev * (n - 1) + v[i]) / n
        out[i] = prev
    return out


def _rsi(sube, baja):
    if baja == 0:
        return 100.0 if sube > 0 else 50.0
    return 100 - 100 / (1 + sube / baja)


def medias_rsi(c, n):
    """Medias de subidas y bajadas en cada vela (las que usa el RSI)."""
    sube = rma([max(c[i] - c[i - 1], 0) for i in range(1, len(c))], n)
    baja = rma([max(c[i - 1] - c[i], 0) for i in range(1, len(c))], n)
    return [None] + sube, [None] + baja


def preparar(velas, cfg):
    o, h, l, c, v = ([x[k] for x in velas] for k in ("open", "high", "low", "close", "volume"))
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                          for i in range(1, len(c))]
    return o, h, l, c, v, ema(c, cfg.ema_len), rma(tr, cfg.ema_len), rma(tr, 100)


# ───────────────────────── Señal de retoque (2º toque) ─────────────────────────

def beneficio_riesgo(x, entrada):
    d = 1 if x["lado"] == "LONG" else -1
    riesgo = d * (entrada - x["stop"])
    return d * (x["objetivo"] - entrada) / riesgo if riesgo > 0 else None


def retoques(velas, cfg: Config):
    """Todas las señales de retoque del historial, en orden.

    Las líneas de cada vela son las de la vela anterior ya cerrada: se conocen antes de
    tocarlas y no se mueven mientras la vela se forma (así no hay señales que "repintan").
    d = 1 es LONG (banda verde, abajo) y d = -1 es SHORT (banda roja, arriba).
    """
    if not velas:
        return []
    o, h, l, c, v, base, atr, atr100 = preparar(velas, cfg)
    sube, baja = medias_rsi(c, cfg.rsi_len)

    def rsi_en(i, precio):  # RSI en el momento en que el precio llega a `precio`
        n, dif = cfg.rsi_len, precio - c[i - 1]
        return _rsi((sube[i - 1] * (n - 1) + max(dif, 0)) / n,
                    (baja[i - 1] * (n - 1) + max(-dif, 0)) / n)

    primero = {"LONG": None, "SHORT": None}    # toque anterior y si ya volvió a la media
    pendiente = {"LONG": None, "SHORT": None}  # 2º toque esperando confirmación
    senales = []
    for i in range(max(cfg.ema_len, 100, cfg.rsi_len + 1) + 1, len(velas)):
        media, ancho = base[i - 1], cfg.multiplicador * atr[i - 1]
        if not ancho or atr100[i - 1] is None:
            continue
        # Una vela que recorre las dos bandas no es un toque: es un barrido.
        if h[i] - l[i] >= 2 * ancho:
            primero["LONG"] = primero["SHORT"] = None
            pendiente["LONG"] = pendiente["SHORT"] = None
            continue
        for lado, d in (("LONG", 1), ("SHORT", -1)):
            banda = media - d * ancho
            toca = d * (banda - (l[i] if d == 1 else h[i])) >= 0
            avance = d * ((h[i] if d == 1 else l[i]) - media)  # >= 0: llegó a la media
            uno = primero[lado]

            if toca:
                toque = d * min(d * o[i], d * banda)  # si abre ya fuera, el precio es la apertura
                rsi_ahora = rsi_en(i, toque)
                if uno and uno["volvio"]:
                    if i - uno["i"] <= cfg.max_velas_patron:
                        pendiente[lado] = (i, uno, rsi_ahora, toque)
                    uno = None  # este toque empieza un patrón nuevo
                if uno:
                    rsi_ahora = d * min(d * rsi_ahora, d * uno["rsi"])  # el más extremo
                primero[lado] = dict(i=i, rsi=rsi_ahora, media=media, volvio=False)
            elif avance >= ancho:  # llegó a la banda contraria: patrón roto
                primero[lado] = pendiente[lado] = None
            elif uno and avance >= 0:
                uno["volvio"] = True

            if not pendiente[lado]:
                continue
            i2, uno, rsi2, toque = pendiente[lado]
            if cfg.confirmar:
                if not (d * (c[i] - o[i]) > 0 and d * (c[i] - banda) > 0):
                    if i - i2 >= cfg.velas_confirmacion or (i > i2 and avance >= 0):
                        pendiente[lado] = None
                    continue
                entrada = c[i]
                referencia = min(l[i2:i + 1]) if d == 1 else max(h[i2:i + 1])
            else:
                entrada, referencia = toque, banda
            pendiente[lado] = None

            media_vol = sum(v[i2 - 22:i2 - 2]) / 20
            vol_x = max(v[i2 - 2], v[i2 - 1]) / media_vol if media_vol > 0 else 0.0
            divergencia = d * (rsi2 - uno["rsi"]) > 0
            media_favor = d * (base[i2 - 1] - uno["media"]) >= -atr[i2 - 1]
            pico = vol_x >= cfg.vol_pico
            calidad = divergencia + media_favor + pico
            if calidad >= cfg.calidad_min:
                senales.append(dict(
                    lado=lado, i=i, time=velas[i]["time"], banda=banda, entrada=entrada,
                    stop=referencia - d * cfg.stop_atr_retoque * atr100[i - 1], objetivo=media,
                    atr=atr100[i - 1], rsi1=uno["rsi"], rsi2=rsi2, vol_x=vol_x,
                    divergencia=divergencia, media_favor=media_favor, pico=pico,
                    calidad=calidad, confirmada=cfg.confirmar))
    return senales


def analizar_retoque(velas, cfg: Config, recientes=1):
    """Señal en las últimas `recientes` velas, con la entrada al precio actual, o None."""
    if len(velas) < max(cfg.ema_len * 3, 150):
        return None
    precio = velas[-1]["close"]
    for x in reversed(retoques(velas, cfg)):
        if x["i"] < len(velas) - recientes:
            break
        d = 1 if x["lado"] == "LONG" else -1
        despues = velas[x["i"] + 1:]
        if any(d * (k["low" if d == 1 else "high"] - x["stop"]) <= 0 or
               d * (k["high" if d == 1 else "low"] - x["objetivo"]) >= 0 for k in despues):
            continue  # ya saltó el stop o ya llegó al objetivo
        rb = beneficio_riesgo(x, precio)
        if rb is not None and rb >= cfg.min_rb:
            return dict(x, entrada=precio, rb=rb)
    return None


# ───────────────────────── Señal de trampa (la anterior) ─────────────────────────

def analizar_trampa(velas, cfg: Config):
    """velas: lista de velas CERRADAS [{time, open, high, low, close, volume}], antiguas primero.
    Devuelve la señal de la última vela o None."""
    n = len(velas)
    if n < max(cfg.ema_len * 3, 150):
        return None
    o, h, l, c, v, base, atr, atr100 = preparar(velas, cfg)
    sube, baja = medias_rsi(c, cfg.rsi_len)
    r = [None if u is None else _rsi(u, b) for u, b in zip(sube, baja)]

    arriba = abajo = 0
    ultima = -10**9
    senal = None
    for i in range(1, n):
        if base[i] is None or atr[i] is None or not atr[i]:
            continue
        sup = base[i] + cfg.multiplicador * atr[i]
        inf = base[i] - cfg.multiplicador * atr[i]
        prev_arriba, prev_abajo = arriba, abajo
        arriba = arriba + 1 if h[i] > sup else 0
        abajo = abajo + 1 if l[i] < inf else 0

        if atr100[i] is None or r[i - 2] is None or i - ultima < cfg.separacion:
            continue

        short = (c[i] < sup and c[i] < o[i] and prev_arriba <= cfg.ventana_trampa
                 and ((h[i] > sup and c[i - 1] < sup) or c[i - 1] > sup))
        long = (c[i] > inf and c[i] > o[i] and prev_abajo <= cfg.ventana_trampa
                and ((l[i] < inf and c[i - 1] > inf) or c[i - 1] < inf))

        for lado, activo, fuera in (("SHORT", short, prev_arriba), ("LONG", long, prev_abajo)):
            if not activo:
                continue
            tramo = range(max(i - max(fuera, 1), 0), i + 1)
            if lado == "SHORT":
                desv = max((h[j] - base[j]) / atr[j] for j in tramo if atr[j])
                rsi_ext = max(r[i - 2:i + 1])
                rsi_ok = rsi_ext >= cfg.rsi_short
                stop = max(h[i - 1], h[i]) + cfg.stop_atr * atr100[i]
                riesgo, premio = stop - c[i], c[i] - base[i]
            else:
                desv = max((base[j] - l[j]) / atr[j] for j in tramo if atr[j])
                rsi_ext = min(r[i - 2:i + 1])
                rsi_ok = rsi_ext <= cfg.rsi_long
                stop = min(l[i - 1], l[i]) - cfg.stop_atr * atr100[i]
                riesgo, premio = c[i] - stop, base[i] - c[i]

            media_vol = sum(v[i - 20:i]) / 20
            vol_x = max(v[i - 1], v[i]) / media_vol if media_vol > 0 else 0.0
            if desv < cfg.desviacion_min or not rsi_ok or vol_x < cfg.vol_min:
                continue
            if riesgo <= 0 or stop <= 0 or premio / riesgo < cfg.min_rb:
                continue
            ultima = i
            if i == n - 1:
                senal = dict(lado=lado, entrada=c[i], stop=stop, objetivo=base[i],
                             atr=atr100[i], rb=premio / riesgo, desviacion=desv, rsi=rsi_ext,
                             vol_x=vol_x, time=velas[i]["time"])
    return senal


def comprobar():
    """Serie artificial con un 2º toque largo. Falla si la lógica deja de verlo."""
    paso = 300_000
    velas = []
    for i in range(180):
        basep = 100 + ((i % 20) - 10) * 0.05
        o = basep
        c = basep + 0.02
        velas.append(dict(time=i * paso, open=o, high=max(o, c) + 0.4,
                          low=min(o, c) - 0.4, close=c, volume=100))
    cfg = Config(calidad_min=0, confirmar=False, min_rb=0.5, max_velas_patron=150)

    def banda_larga():
        *_, base, atr, _atr100 = preparar(velas, cfg)
        media, ancho = base[-1], cfg.multiplicador * atr[-1]
        return media, ancho, media - ancho

    media, ancho, banda = banda_larga()
    o = banda + ancho * 0.25
    velas.append(dict(time=len(velas) * paso, open=o, high=o, low=banda - ancho * 0.05,
                      close=banda + ancho * 0.02, volume=100))
    media, ancho, banda = banda_larga()
    o = banda + ancho * 0.35
    velas.append(dict(time=len(velas) * paso, open=o, high=media + ancho * 0.15,
                      low=banda + ancho * 0.2, close=media, volume=100))
    media, ancho, banda = banda_larga()
    o = banda + ancho * 0.2
    velas.append(dict(time=len(velas) * paso, open=o, high=o, low=banda - ancho * 0.04,
                      close=banda + ancho * 0.03, volume=260))
    senales = [x for x in retoques(velas, cfg) if x["lado"] == "LONG"]
    if not senales:
        raise SystemExit("comprobar: el 2º toque largo no apareció")
    x = senales[-1]
    if not (x["stop"] < x["entrada"] < x["objetivo"]):
        raise SystemExit("comprobar: el stop o el objetivo quedaron del lado equivocado")
    vivo = analizar_retoque(velas, cfg, 2)
    if not vivo or vivo["lado"] != "LONG":
        raise SystemExit("comprobar: el aviso en vivo no vio el toque recién formado")
    return x


if __name__ == "__main__":
    señal = comprobar()
    print(f"Lógica de retoque correcta: LONG a {señal['entrada']:.4f}, "
          f"stop {señal['stop']:.4f}, objetivo {señal['objetivo']:.4f}, "
          f"{señal['calidad']} estrellas")
