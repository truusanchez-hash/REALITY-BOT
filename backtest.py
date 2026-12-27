"""Prueba la señal de retoque con velas pasadas (misma lógica que los avisos)."""
from estrategia import retoques


def simular(velas, cfg, comision_pct=0.05, deslizamiento_pct=0.02):
    """Operaciones cerradas: entra en cada señal y sale en el stop o en el objetivo.

    La entrada empeora `deslizamiento_pct` (un long entra más caro). El stop y el
    objetivo no se mueven. La comisión se paga al abrir y al cerrar.
    """
    ops = []
    desl = deslizamiento_pct / 100
    for x in retoques(velas, cfg):
        d = 1 if x["lado"] == "LONG" else -1
        entrada = x["entrada"] * (1 + d * desl)
        stop, objetivo = x["stop"], x["objetivo"]
        riesgo = d * (entrada - stop)
        if riesgo <= 0 or d * (objetivo - entrada) / riesgo < cfg.min_rb:
            continue
        # al toque, el stop puede saltar en la misma vela; con confirmación se entra al cierre
        for j in range(x["i"] + 1 if cfg.confirmar else x["i"], len(velas)):
            k = velas[j]
            if d * (k["low" if d == 1 else "high"] - stop) <= 0:
                # si la vela ya abre más allá del stop, se sale peor
                salida = d * min(d * k["open"], d * stop) if j > x["i"] else stop
                break
            # en la vela del toque no se sabe el orden, así que no se da el objetivo
            if j > x["i"] and d * (k["high" if d == 1 else "low"] - objetivo) >= 0:
                salida = objetivo
                break
        else:
            continue  # sigue abierta: no se cuenta
        coste = (entrada + salida) * comision_pct / 100
        r = (d * (salida - entrada) - coste) / riesgo
        ops.append(dict(lado=x["lado"], calidad=x["calidad"], r=r, time=x["time"]))
    return ops


def _linea(ops):
    n = len(ops)
    aciertos = sum(o["r"] > 0 for o in ops)
    return f"{n} op · {100 * aciertos / n:.0f}% aciertos · media {sum(o['r'] for o in ops) / n:+.2f} R"


def _racha(ops):
    racha = peor = 0
    for o in ops:
        if o["r"] <= 0:
            racha += 1
            peor = max(peor, racha)
        else:
            racha = 0
    return peor


def resumen(ops, monedas, dias, tf, comision_pct, deslizamiento_pct=0.02):
    if not ops:
        return "📊 Prueba histórica: no hubo operaciones cerradas."
    ops = sorted(ops, key=lambda o: o["time"])
    texto = [f"📊 <b>Prueba histórica del 2º toque</b> · {tf}",
             f"{monedas} monedas · ~{dias:.0f} días · comisión {comision_pct}% por lado · "
             f"deslizamiento {deslizamiento_pct}% en la entrada",
             "No incluye funding ni liquidaciones.", ""]
    media = sum(o["r"] for o in ops) / len(ops)
    texto.append(f"Total: {_linea(ops)}")
    if dias > 0:
        texto.append(f"Entre todas, unos {len(ops) / dias:.1f} cierres por día")
    ganan = [o["r"] for o in ops if o["r"] > 0]
    pierden = [-o["r"] for o in ops if o["r"] <= 0]
    if ganan and pierden:
        g, p = sum(ganan) / len(ganan), sum(pierden) / len(pierden)
        factor = sum(ganan) / sum(pierden)
        texto.append(f"Para no perder hacía falta un {100 * p / (g + p):.0f}% de aciertos")
        texto.append(f"Lo ganado / lo perdido: {factor:.2f}. Por encima de 1, el conjunto gana.")
    peor = _racha(ops)
    texto.append(f"Racha máxima de pérdidas: {peor}. "
                 "Si no puedes encajar esos stops seguidos, el tamaño es demasiado grande.")
    mitad = len(ops) // 2
    if mitad:
        antes, despues = ops[:mitad], ops[mitad:]
        m1 = sum(o["r"] for o in antes) / len(antes)
        m2 = sum(o["r"] for o in despues) / len(despues)
        texto.append(f"Primera mitad: {m1:+.2f} R · Segunda mitad: {m2:+.2f} R")
        if m1 > 0 >= m2:
            texto.append("La segunda mitad no gana: el resultado no se sostuvo. No subas el tamaño.")
    for lado in ("LONG", "SHORT"):
        sub = [o for o in ops if o["lado"] == lado]
        if sub:
            texto.append(f"{lado}: {_linea(sub)}")
    for n in range(4):
        sub = [o for o in ops if o["calidad"] == n]
        if sub:
            texto.append(f"{'★' * n}{'☆' * (3 - n)}: {_linea(sub)}")
    texto.append("")
    if media <= 0:
        texto.append("La media no es positiva. No uses dinero real.")
    else:
        texto.append("1 R es lo que arriesgas en cada operación. Una media positiva en unos días "
                     "no basta para subir el tamaño.")
    texto.append("El pasado no garantiza nada.")
    return "\n".join(texto)
