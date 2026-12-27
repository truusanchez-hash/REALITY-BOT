"""Escáner de futuros perpetuos de BingX: avisos a Telegram y, con OPERAR_REAL=true, órdenes reales."""
import asyncio
import html
import json
import logging
import os
import statistics
import time
from pathlib import Path

import aiohttp

from backtest import resumen, simular
from estrategia import Config, analizar_retoque, analizar_trampa
from trader import BingX, Trader

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

MINUTOS = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240}
ROOT = Path(__file__).resolve().parent


def cargar_env():
    """Lee el .env de esta carpeta sin pisar las variables que ya vienen de Railway."""
    ruta = ROOT / ".env"
    if not ruta.exists():
        return
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip('"').strip("'"))


cargar_env()


def env(nombre, defecto, tipo=float):
    valor = os.getenv(nombre, "").strip()
    return tipo(valor) if valor else defecto


def si(nombre, defecto="true"):
    return env(nombre, defecto, str).lower() == "true"


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
BASE_URL = env("BINGX_URL", "https://open-api.bingx.com", str)
TF = env("TIMEFRAME", "5m", str)
RPS = env("PETICIONES_POR_SEGUNDO", 5.0)
MIN_VOL_24H = env("MIN_VOLUMEN_24H_USDT", 1_000_000.0)
MAX_SENALES = env("MAX_SENALES_POR_CICLO", 15, int)
SOLO_CRIPTO = si("SOLO_CRIPTO")

ESTRATEGIA = env("ESTRATEGIA", "retoque", str).lower()  # retoque | trampa | ambas
MODO = env("MODO", "toque", str).lower()                # toque | confirmado
EN_VIVO = ESTRATEGIA != "trampa" and MODO == "toque"

BACKTEST = si("BACKTEST")
BACKTEST_MONEDAS = env("BACKTEST_MONEDAS", 40, int)
BACKTEST_PAGINAS = env("BACKTEST_PAGINAS", 3, int)
COMISION = env("COMISION_PCT", 0.05)
DESLIZAMIENTO = env("DESLIZAMIENTO_PCT", 0.02)

MARGEN = env("MARGEN_USDT", 20.0)                  # lo que metes en cada operación
APALANCAMIENTO = env("APALANCAMIENTO", 2.0)
MMR = env("MARGEN_MANTENIMIENTO_PCT", 1.0) / 100   # para estimar la liquidación

CONFIRMACIONES = env("CONFIRMACIONES_TOQUE", 2, int)
MAX_POR_LADO = env("MAX_POR_LADO", 3, int)
LATIDO_HORAS = env("LATIDO_HORAS", 24.0)
ESTADO_PATH = Path(env("ESTADO_PATH", str(ROOT / "estado.json"), str))

REAL = si("OPERAR_REAL", "false")
API_KEY = os.getenv("BINGX_API_KEY", "").strip()
API_SECRET = os.getenv("BINGX_API_SECRET", "").strip()
LIMITES = dict(margen=MARGEN, apalancamiento=int(APALANCAMIENTO),
               max_posiciones=env("MAX_POSICIONES", 1, int), max_ops_dia=env("MAX_OPERACIONES_DIA", 3, int),
               max_perdida_dia=env("MAX_PERDIDA_DIA_USDT", 3.0),
               max_desliz=env("MAX_DESLIZAMIENTO_PCT", 0.3) / 100)
operador = None  # solo existe en modo real

CFG = Config(
    ema_len=env("EMA_LEN", 55, int),
    multiplicador=env("MULTIPLICADOR_BANDA", 4.0),
    min_rb=env("MIN_RB", 1.0),
    confirmar=MODO == "confirmado",
    velas_confirmacion=env("VELAS_CONFIRMACION", 5, int),
    max_velas_patron=env("MAX_VELAS_PATRON", 150, int),
    stop_atr_retoque=env("STOP_ATR_RETOQUE", 1.0),
    vol_pico=env("VOLUMEN_PICO", 2.0),
    calidad_min=env("CALIDAD_MIN", 1, int),
    desviacion_min=env("DESVIACION_MIN", 4.0),
    ventana_trampa=env("VENTANA_TRAMPA", 10, int),
    separacion=env("SEPARACION_SENALES", 10, int),
    rsi_long=env("RSI_LONG", 30.0),
    rsi_short=env("RSI_SHORT", 70.0),
    stop_atr=env("STOP_ATR", 0.5),
    vol_min=env("VOLUMEN_MIN_X", 0.0),
)


def clave(simbolo, tipo, lado):
    return f"{simbolo}|{tipo}|{lado}"


def cargar_estado():
    try:
        datos = json.loads(ESTADO_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, 0.0
    enviadas = {}
    for k, v in datos.get("enviadas", {}).items():
        try:
            enviadas[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return enviadas, float(datos.get("latido") or 0)


def guardar_estado(enviadas, latido):
    limite = time.time() * 1000 - 7 * 86_400_000
    enviadas = {k: v for k, v in enviadas.items() if v >= limite}
    ESTADO_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ESTADO_PATH.with_suffix(ESTADO_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps({"enviadas": enviadas, "latido": latido}, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(ESTADO_PATH)
    return enviadas


class Limitador:
    def __init__(self, por_segundo):
        self.paso = 1 / por_segundo
        self.siguiente = 0.0
        self.lock = asyncio.Lock()

    async def esperar(self):
        async with self.lock:
            ahora = time.monotonic()
            turno = max(ahora, self.siguiente)
            self.siguiente = turno + self.paso
        await asyncio.sleep(turno - ahora)


limite = Limitador(RPS)


async def pedir(s, ruta, params=None):
    error = None
    for intento in range(3):
        await limite.esperar()
        try:
            async with s.get(BASE_URL + ruta, params=params) as resp:
                datos = await resp.json(content_type=None)
            if resp.status == 200 and datos.get("code") == 0:
                return datos["data"]
            error = f"HTTP {resp.status}, code {datos.get('code')}: {datos.get('msg')}"
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            error = repr(e)
        await asyncio.sleep(2 ** intento)
    raise RuntimeError(f"{ruta}: {error}")


async def simbolos(s):
    contratos = await pedir(s, "/openApi/swap/v2/quote/contracts")
    lista = [x["symbol"] for x in contratos
             if str(x.get("status")) == "1" and x["symbol"].endswith(("-USDT", "-USDC"))]
    if SOLO_CRIPTO:  # los contratos NC* son acciones, índices, divisas y materias primas
        lista = [x for x in lista if not x.startswith("NC")]
    if MIN_VOL_24H > 0:
        tickers = await pedir(s, "/openApi/swap/v2/quote/ticker")
        liquidos = {t["symbol"] for t in tickers if float(t.get("quoteVolume") or 0) >= MIN_VOL_24H}
        lista = [x for x in lista if x in liquidos]
    return lista


async def velas(s, simbolo, cuantas=500, hasta=None):
    """Velas ordenadas, antiguas primero. La última puede estar aún en formación."""
    params = {"symbol": simbolo, "interval": TF, "limit": cuantas}
    if hasta:
        params["endTime"] = hasta
    datos = await pedir(s, "/openApi/swap/v3/quote/klines", params)
    out = [{"time": int(k["time"]), **{c: float(k[c]) for c in ("open", "high", "low", "close", "volume")}}
           for k in datos or []]
    out.sort(key=lambda k: k["time"])
    return out


def cerradas(k):
    dur = MINUTOS[TF] * 60_000
    ahora = time.time() * 1000
    return [x for x in k if x["time"] + dur <= ahora]


async def historial(s, simbolo):
    todas, hasta = {}, None
    for _ in range(BACKTEST_PAGINAS):
        nuevas = {k["time"]: k for k in await velas(s, simbolo, 1440, hasta) if k["time"] not in todas}
        if not nuevas:
            break
        todas.update(nuevas)
        hasta = min(todas) - 1
    return cerradas([todas[t] for t in sorted(todas)])


async def funding(s):
    """Mark y funding de todos los contratos. Si falla, los avisos salen igual."""
    try:
        datos = await pedir(s, "/openApi/swap/v2/quote/premiumIndex")
    except Exception as e:
        log.warning("Sin funding: %s", e)
        return {}
    filas = datos if isinstance(datos, list) else [datos]
    return {f["symbol"]: f for f in filas if f.get("symbol")}


async def telegram(s, texto):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    cuerpo = {"chat_id": CHAT_ID, "text": texto[:4000], "parse_mode": "HTML",
              "disable_web_page_preview": True}
    for _ in range(3):
        try:
            async with s.post(url, json=cuerpo) as resp:
                datos = await resp.json(content_type=None)
            if datos.get("ok"):
                return True
            log.error("Telegram: %s", datos.get("description"))
            await asyncio.sleep(datos.get("parameters", {}).get("retry_after", 3))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.error("Telegram: %s", type(e).__name__)  # sin URL: contiene el token
            await asyncio.sleep(3)
    return False


def precio(x):
    return f"{x:.10f}".rstrip("0").rstrip(".") if x < 1 else f"{x:.6g}" if x < 1000 else f"{x:.2f}"


def liquidacion(entrada, lado):
    """Precio de liquidación más cercano entre la fórmula de BingX y la lineal.

    Quedarse con la más cercana al precio evita avisar un stop que no llegarías a ver.
    """
    d = 1 if lado == "LONG" else -1
    f = COMISION / 100
    candidatas = []
    den = 1 - d * (MMR + f)
    if den > 0:
        candidatas.append(entrada * (1 - d / APALANCAMIENTO) / den)
    candidatas.append(entrada * (1 - d * (1 / APALANCAMIENTO - MMR - f)))
    candidatas = [p for p in candidatas if p > 0]
    return max(candidatas) if d == 1 else min(candidatas)


def cifras(x):
    """Números del aviso ya descontando comisión y el deslizamiento previsto."""
    d = 1 if x["lado"] == "LONG" else -1
    entrada, stop, objetivo = x["entrada"], x["stop"], x["objetivo"]
    coste = 2 * COMISION / 100 + DESLIZAMIENTO / 100
    premio = d * (objetivo - entrada) / entrada - coste
    riesgo = d * (entrada - stop) / entrada + coste
    rb_neto = premio / riesgo if riesgo > 0 else None
    return d, premio, riesgo, rb_neto


def motivo_descarte(x):
    entrada, stop = x["entrada"], x["stop"]
    if entrada <= 0 or stop <= 0:
        return "precio no válido"
    d, premio, riesgo, rb_neto = cifras(x)
    if d * (entrada - stop) <= 0:
        return "el stop no queda del lado correcto"
    if premio <= 0:
        return "el objetivo no cubre comisiones y deslizamiento"
    if rb_neto is None or rb_neto < CFG.min_rb:
        return "después de costes el beneficio/riesgo baja del mínimo"
    if d * (liquidacion(entrada, x["lado"]) - stop) >= 0:
        return "el apalancamiento liquida antes del stop"
    return None


def cuentas(x, fondo=None):
    """USDT que ganas o pierdes con margen aislado, comisiones incluidas."""
    d, premio, riesgo, rb_neto = cifras(x)
    entrada, stop = x["entrada"], x["stop"]
    f = COMISION / 100
    posicion = MARGEN * APALANCAMIENTO

    def neto(salida):
        return posicion * (d * (salida - entrada) / entrada - f * (1 + salida / entrada))

    liq = liquidacion(entrada, x["lado"])
    lineas = [f"💰 Con {MARGEN:g} USDT a {APALANCAMIENTO:g}x (posición {posicion:g} USDT, margen aislado)"]
    lineas.append(f"Si salta el stop: {neto(stop):+.2f} USDT")
    lineas.append(f"Si llega al objetivo: {neto(x['objetivo']):+.2f} USDT")
    if rb_neto is not None:
        lineas.append(f"Beneficio/riesgo después de costes: {rb_neto:.1f}")
    distancia = d * (entrada - liq) / entrada
    if liq > 0 and distancia > 0:
        lineas.append(f"Liquidación aprox.: <code>{precio(liq)}</code> ({distancia:.1%} en contra)")
    if fondo:
        try:
            rate = float(fondo.get("lastFundingRate") or 0)
            horas = int(float(fondo.get("fundingIntervalHours") or 8))
            pago = posicion * rate * d
            lineas.append(f"Funding ahora: {rate:+.3%} cada {horas}h "
                          f"({pago:+.2f} USDT; positivo = lo pagas tú)")
            marca = float(fondo.get("markPrice") or 0)
        except (TypeError, ValueError):
            marca = 0.0
        if marca:
            sep = (marca - entrada) / entrada
            if abs(sep) >= 0.003:
                lineas.append(f"El mark ({precio(marca)}) está a {sep:+.2%} del último. "
                              "No entres mientras sigan separados.")
    return "\n".join(lineas)


def _stop_txt(x):
    entrada, atr = x["entrada"], x.get("atr") or 0
    pct = abs(entrada - x["stop"]) / entrada
    if atr:
        return f" ({pct:.2%} · {abs(entrada - x['stop']) / atr:.1f} ATR)"
    return f" ({pct:.2%})"


def pie():
    return ("Modo real: el bot intentará abrirla si cumple los límites." if REAL
            else "Solo es un aviso. La orden la pones tú, con el stop, o no la pones.")


def mensaje_retoque(simbolo, x, fondo=None):
    icono = "🟢 LONG" if x["lado"] == "LONG" else "🔴 SHORT"
    linea = "verde (abajo)" if x["lado"] == "LONG" else "roja (arriba)"
    extra = " + vela de confirmación" if x["confirmada"] else ""

    def marca(ok):
        return "✅" if ok else "❌"

    return (f"{icono} <b>{html.escape(simbolo)}</b> · {TF}\n"
            f"2º toque de la línea {linea}{extra}\n\n"
            f"Precio: <code>{precio(x['entrada'])}</code>\n"
            f"Línea tocada: <code>{precio(x['banda'])}</code>\n"
            f"Stop: <code>{precio(x['stop'])}</code>{_stop_txt(x)}\n"
            f"Objetivo (línea media): <code>{precio(x['objetivo'])}</code>\n"
            f"Beneficio/riesgo sin comisiones: {x['rb']:.1f}\n\n"
            f"{cuentas(x, fondo)}\n\n"
            f"Calidad {'★' * x['calidad']}{'☆' * (3 - x['calidad'])}\n"
            f"{marca(x['divergencia'])} Divergencia RSI ({x['rsi1']:.0f} → {x['rsi2']:.0f})\n"
            f"{marca(x['media_favor'])} Línea media sin tendencia en contra\n"
            f"{marca(x['pico'])} Pico de volumen ({x['vol_x']:.1f}x)\n\n"
            + pie())


def mensaje_trampa(simbolo, x, fondo=None):
    icono = "🟢 LONG" if x["lado"] == "LONG" else "🔴 SHORT"
    return (f"{icono} <b>{html.escape(simbolo)}</b> · {TF}\n"
            f"Reversión desde desviación extrema\n\n"
            f"Entrada: <code>{precio(x['entrada'])}</code>\n"
            f"Stop: <code>{precio(x['stop'])}</code>{_stop_txt(x)}\n"
            f"Objetivo (base): <code>{precio(x['objetivo'])}</code>\n\n"
            f"Desviación: {x['desviacion']:.1f} ATR · RSI: {x['rsi']:.0f}\n"
            f"Volumen: {x['vol_x']:.1f}x · B/R: {x['rb']:.1f}\n\n"
            f"{cuentas(x, fondo)}\n\n"
            + pie())


def limitar_lado(halladas):
    """Varias monedas del mismo lado son una sola apuesta. Se quedan las mejores."""
    grupos = {"LONG": [], "SHORT": []}
    for item in halladas:
        grupos[item[2]["lado"]].append(item)
    avisos, salida = [], []
    for lado, grupo in grupos.items():
        grupo.sort(key=lambda p: (p[2].get("calidad", 0), p[2]["rb"]), reverse=True)
        if len(grupo) > MAX_POR_LADO:
            avisos.append((lado, len(grupo)))
            grupo = grupo[:MAX_POR_LADO]
        salida.extend(grupo)
    salida.sort(key=lambda p: (p[2].get("calidad", 0), p[2]["rb"]), reverse=True)
    return salida[:MAX_SENALES], avisos


async def informe(s):
    """Prueba la señal con el historial de las monedas con más volumen y lo manda a Telegram."""
    tickers = await pedir(s, "/openApi/swap/v2/quote/ticker")
    volumen = {t["symbol"]: float(t.get("quoteVolume") or 0) for t in tickers}
    lista = sorted(await simbolos(s), key=lambda x: volumen.get(x, 0), reverse=True)[:BACKTEST_MONEDAS]
    ops, dias = [], []
    for simbolo in lista:
        try:
            k = await historial(s, simbolo)
            if len(k) > 1:
                ops += simular(k, CFG, COMISION, DESLIZAMIENTO)
                dias.append((k[-1]["time"] - k[0]["time"]) / 86_400_000)
        except Exception as e:
            log.warning("Prueba histórica %s: %s", simbolo, e)
    if dias:
        texto = resumen(ops, len(dias), statistics.median(dias), TF, COMISION, DESLIZAMIENTO)
        log.info(texto)
        await telegram(s, texto)


async def ciclo(s, enviadas, vistos, descartes, vuelta):
    inicio = time.time()
    lista = await simbolos(s)
    fondos = await funding(s)
    dur = MINUTOS[TF] * 60_000
    halladas, errores = [], []
    nuevos_descartes = 0
    sem = asyncio.Semaphore(10)
    necesarias = CONFIRMACIONES if EN_VIVO else 1

    async def revisar(simbolo):
        nonlocal nuevos_descartes
        async with sem:
            try:
                k = await velas(s, simbolo)
                # ignora monedas sin vela reciente (sin actividad o suspendidas)
                if not k or time.time() * 1000 - k[-1]["time"] > 3 * dur:
                    return
                senales = []
                if ESTRATEGIA != "trampa":
                    # al toque se mira la vela en formación y la anterior; si no, solo cerradas
                    x = analizar_retoque(cerradas(k), CFG) if CFG.confirmar else analizar_retoque(k, CFG, 2)
                    senales.append(("retoque", x))
                if ESTRATEGIA != "retoque":
                    senales.append(("trampa", analizar_trampa(cerradas(k), CFG)))
                for tipo, x in senales:
                    if not x:
                        continue
                    llave = clave(simbolo, tipo, x["lado"])
                    if enviadas.get(llave) == x["time"]:
                        continue
                    motivo = motivo_descarte(x)
                    if motivo:
                        if descartes.get(llave) != x["time"]:
                            descartes[llave] = x["time"]
                            nuevos_descartes += 1
                            log.info("Descarto %s %s: %s", simbolo, x["lado"], motivo)
                        continue
                    previo = vistos.get(llave)
                    if previo and previo["time"] == x["time"]:
                        previo["n"] += 1
                    else:
                        vistos[llave] = {"time": x["time"], "n": 1, "vivo": True}
                    vistos[llave]["vivo"] = True
                    if vistos[llave]["n"] >= necesarias:
                        halladas.append((simbolo, tipo, x))
            except Exception as e:
                errores.append(f"{simbolo}: {e}")

    await asyncio.gather(*(revisar(x) for x in lista))
    for llave in list(vistos):
        if not vistos[llave].pop("vivo", False):
            del vistos[llave]

    elegidas, avisos = limitar_lado(halladas)
    for lado, cuantas in avisos:
        await telegram(
            s, f"⚠️ {cuantas} señales {lado} a la vez. Es la misma apuesta en varias monedas. "
               f"Solo mando las {MAX_POR_LADO} mejores. No las abras todas.")
        await asyncio.sleep(1.1)

    enviados = 0
    for simbolo, tipo, x in elegidas:
        if operador:  # primero la orden, para no perder precio
            try:
                await operador.abrir(simbolo, x)
            except Exception as e:
                log.error("No se pudo operar %s: %s", simbolo, e)
                await telegram(s, f"⚠️ No se pudo operar {html.escape(simbolo)}: {html.escape(str(e))}")
        fondo = fondos.get(simbolo)
        texto = mensaje_retoque(simbolo, x, fondo) if tipo == "retoque" else mensaje_trampa(simbolo, x, fondo)
        if await telegram(s, texto):
            enviadas[clave(simbolo, tipo, x["lado"])] = x["time"]
            enviados += 1
        await asyncio.sleep(1.1)

    tardado = time.time() - inicio
    vuelta.update(monedas=len(lista), senales=len(halladas), enviadas=enviados,
                  descartes=nuevos_descartes, errores=len(errores), segundos=tardado)
    log.info("Revisadas %d monedas en %.0fs · listas %d · enviadas %d · descartes %d · errores %d",
             len(lista), tardado, len(halladas), enviados, nuevos_descartes, len(errores))
    if errores:
        log.warning("Ejemplo de error: %s", errores[0])
    if tardado > MINUTOS[TF] * 60:
        log.warning("El escaneo tarda más que una vela: sube TIMEFRAME o MIN_VOLUMEN_24H_USDT")
    return enviados


def texto_arranque():
    volumen = f"{MIN_VOL_24H:,.0f} USDT" if MIN_VOL_24H else "sin filtro"
    toques = f"{CONFIRMACIONES} vueltas" if EN_VIVO else "al cierre"
    return (f"🤖 Bot activo. {'Abre órdenes REALES.' if REAL else 'Solo avisos: no abre operaciones.'}\n"
            f"{TF} · {ESTRATEGIA} · {MODO} · banda {CFG.multiplicador:g} ATR\n"
            f"{MARGEN:g} USDT a {APALANCAMIENTO:g}x · calidad ≥ {CFG.calidad_min} · "
            f"volumen ≥ {volumen}\n"
            f"Un toque tiene que seguir ahí {toques} · máximo {MAX_POR_LADO} avisos por lado")


def texto_latido(vuelta):
    return (f"Sigo activo · {TF} · {ESTRATEGIA}\n"
            f"Última vuelta: {vuelta['monedas']} monedas en {vuelta['segundos']:.0f}s · "
            f"{vuelta['enviadas']} avisos · {vuelta['descartes']} descartes · "
            f"{vuelta['errores']} errores")


async def vigilancia():
    while True:
        try:
            await operador.vigilar()
        except Exception:
            log.exception("Fallo vigilando")
        await asyncio.sleep(10)


async def comandos(s):
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    offset, primera = 0, True
    while True:
        try:
            async with s.get(url, params={"offset": -1 if primera else offset, "timeout": 10}) as resp:
                updates = (await resp.json(content_type=None)).get("result", [])
            for u in updates:
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                texto = m.get("text", "")
                # los mensajes anteriores al arranque se descartan
                if not primera and str(m.get("chat", {}).get("id")) == CHAT_ID and texto.startswith("/"):
                    await operador.comando(texto.split()[0].split("@")[0])
            primera = False
        except Exception as e:
            log.error("Comandos: %s", type(e).__name__)
        await asyncio.sleep(2)


async def main():
    global operador
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Faltan TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID")
    if TF not in MINUTOS:
        raise SystemExit(f"TIMEFRAME no válido: {TF}. Opciones: {', '.join(MINUTOS)}")
    if ESTRATEGIA not in ("retoque", "trampa", "ambas"):
        raise SystemExit("ESTRATEGIA debe ser retoque, trampa o ambas")
    if MODO not in ("toque", "confirmado"):
        raise SystemExit("MODO debe ser toque o confirmado")
    if MARGEN <= 0 or APALANCAMIENTO < 1:
        raise SystemExit("MARGEN_USDT debe ser mayor que 0 y APALANCAMIENTO al menos 1")
    if CONFIRMACIONES < 1 or MAX_POR_LADO < 1:
        raise SystemExit("CONFIRMACIONES_TOQUE y MAX_POR_LADO tienen que ser al menos 1")
    if CFG.calidad_min < 0 or CFG.calidad_min > 3:
        raise SystemExit("CALIDAD_MIN tiene que estar entre 0 y 3")

    enviadas, latido = cargar_estado()
    if latido <= 0:
        latido = time.time()
    vistos, descartes = {}, {}
    vuelta = {"monedas": 0, "senales": 0, "enviadas": 0, "descartes": 0, "errores": 0, "segundos": 0}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        if REAL:
            if not (API_KEY and API_SECRET):
                raise SystemExit("OPERAR_REAL=true necesita BINGX_API_KEY y BINGX_API_SECRET")
            if APALANCAMIENTO != int(APALANCAMIENTO):
                raise SystemExit("En real, APALANCAMIENTO debe ser un número entero")

            async def avisar(texto):
                log.info(texto.replace("\n", " | "))
                await telegram(s, html.escape(texto))

            ruta = env("ESTADO_REAL_PATH", str(ESTADO_PATH.with_name("estado_real.json")), str)
            operador = Trader(BingX(s, limite, BASE_URL, API_KEY, API_SECRET), avisar, motivo_descarte, ruta, LIMITES)
            capital = await operador.iniciar()
            tareas = [asyncio.create_task(vigilancia()), asyncio.create_task(comandos(s))]
            await avisar(f"🔴 DINERO REAL · capital {capital:.2f} USDT · máx. {LIMITES['max_posiciones']} posición(es), "
                         f"{LIMITES['max_ops_dia']} al día, pérdida diaria {LIMITES['max_perdida_dia']:g} USDT\n"
                         "/estado /pausa /reanudar /cerrar_todo")
        await telegram(s, texto_arranque())
        if BACKTEST and ESTRATEGIA != "trampa":
            try:
                await informe(s)
            except Exception:
                log.exception("Fallo en la prueba histórica")
        while True:
            inicio = time.time()
            try:
                enviados = await ciclo(s, enviadas, vistos, descartes, vuelta)
                if enviados:
                    enviadas = guardar_estado(enviadas, latido)
            except Exception:
                log.exception("Fallo en el ciclo")
            if time.time() - latido >= LATIDO_HORAS * 3600 and vuelta["monedas"]:
                if await telegram(s, texto_latido(vuelta)):
                    latido = time.time()
                    enviadas = guardar_estado(enviadas, latido)
            if EN_VIVO:  # escaneo continuo para avisar cerca del momento del toque
                await asyncio.sleep(max(5, 30 - (time.time() - inicio)))
            else:
                dur = MINUTOS[TF] * 60
                await asyncio.sleep(dur - time.time() % dur + 3)  # 3 s tras el cierre de vela


if __name__ == "__main__":
    asyncio.run(main())
