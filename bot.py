"""Escáner y operador de futuros perpetuos de BingX con control por Telegram.

MODO=avisos (no opera) · demo (dinero virtual VST) · real (dinero real)."""
import asyncio
import html
import logging
import os
import time

import aiohttp

from bingx import BingX
from estrategia import Config, analizar
from operador import Operador
from salidas import Salida

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

MINUTOS = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240}


def env(nombre, defecto, tipo=float):
    valor = os.getenv(nombre, "").strip()
    return tipo(valor) if valor else defecto


TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
BASE_URL = env("BINGX_URL", "https://open-api.bingx.com", str)
TF = env("TIMEFRAME", "5m", str)
RPS = env("PETICIONES_POR_SEGUNDO", 5.0)
MODO = env("MODO", "avisos", str).lower()
MIN_VOL_24H = env("MIN_VOLUMEN_24H_USDT", 5_000_000.0)
MAX_SENALES = env("MAX_SENALES_POR_CICLO", 15, int)
SOLO_CRIPTO = env("SOLO_CRIPTO", "true", str).lower() == "true"

CFG = Config(
    ema_len=env("EMA_LEN", 55, int),
    multiplicador=env("MULTIPLICADOR_BANDA", 4.0),
    desviacion_min=env("DESVIACION_MIN", 4.0),
    ventana_trampa=env("VENTANA_TRAMPA", 10, int),
    separacion=env("SEPARACION_SENALES", 10, int),
    rsi_long=env("RSI_LONG", 30.0),
    rsi_short=env("RSI_SHORT", 70.0),
    stop_atr=env("STOP_ATR", 0.5),
    min_rb=env("MIN_RB", 1.0),
    vol_min=env("VOLUMEN_MIN_X", 0.0),
    puntos_min=env("PUNTOS_VOLUMEN_MIN", 0, int),
)
SALIDA = Salida(
    parcial_pct=env("PARCIAL_PCT", 50.0), parcial_r=env("PARCIAL_R", 1.0),
    trail_atr=env("TRAIL_ATR", 3.0), trail_atr_final=env("TRAIL_ATR_FINAL", 1.2),
    banda_salida=env("BANDA_SALIDA_ATR", 3.0), comision=env("COMISION_PCT", 0.05) / 100,
)
RIESGO = dict(
    riesgo_pct=env("RIESGO_PCT", 0.5), apalancamiento=env("APALANCAMIENTO", 3, int),
    max_posiciones=env("MAX_POSICIONES", 2, int), max_perdida_dia_pct=env("MAX_PERDIDA_DIA_PCT", 3.0),
    max_stop_pct=env("MAX_STOP_PCT", 5.0), max_nocional_x=env("MAX_NOCIONAL_X", 1.0),
    enfriar_min=env("ENFRIAMIENTO_MIN", 60.0), comision=SALIDA.comision,
)


async def simbolos(api, op):
    contratos = await api.publico("/openApi/swap/v2/quote/contracts")
    if op:
        op.contratos = {x["symbol"]: x for x in contratos if x["symbol"].endswith("-USDT")
                        and str(x.get("apiStateOpen", "true")).lower() == "true"}
    lista = [x["symbol"] for x in contratos
             if str(x.get("status")) == "1" and x["symbol"].endswith(("-USDT", "-USDC"))]
    if SOLO_CRIPTO:  # los contratos NC* son acciones, índices, divisas y materias primas
        lista = [x for x in lista if not x.startswith("NC")]
    if MIN_VOL_24H > 0:
        tickers = await api.publico("/openApi/swap/v2/quote/ticker")
        liquidos = {t["symbol"] for t in tickers if float(t.get("quoteVolume") or 0) >= MIN_VOL_24H}
        lista = [x for x in lista if x in liquidos]
    return lista


async def velas(api, simbolo):
    datos = await api.publico("/openApi/swap/v3/quote/klines",
                              {"symbol": simbolo, "interval": TF, "limit": 500})
    dur = MINUTOS[TF] * 60_000
    ahora = time.time() * 1000
    out = [{"time": int(k["time"]), **{c: float(k[c]) for c in ("open", "high", "low", "close", "volume")}}
           for k in datos]
    out.sort(key=lambda k: k["time"])
    return [k for k in out if k["time"] + dur <= ahora]  # solo velas cerradas


async def telegram(s, texto):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    cuerpo = {"chat_id": CHAT_ID, "text": texto, "parse_mode": "HTML", "disable_web_page_preview": True}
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


def mensaje(simbolo, x):
    icono = "🟢 LONG" if x["lado"] == "LONG" else "🔴 SHORT"
    return (f"{icono} <b>{html.escape(simbolo)}</b> · {TF}\n"
            f"Reversión desde desviación extrema\n\n"
            f"Entrada: <code>{precio(x['entrada'])}</code>\n"
            f"Stop: <code>{precio(x['stop'])}</code>\n"
            f"Objetivo (base): <code>{precio(x['objetivo'])}</code>\n\n"
            f"Desviación: {x['desviacion']:.1f} ATR · RSI: {x['rsi']:.0f}\n"
            f"Volumen: {x['vol_x']:.1f}x · Puntos vol: {x['puntos']}/3 · B/R: {x['rb']:.1f}")


async def ciclo(s, api, op, enviadas):
    inicio = time.time()
    lista = await simbolos(api, op)
    dur = MINUTOS[TF] * 60_000
    total, errores = [], []
    sem = asyncio.Semaphore(10)

    async def revisar(simbolo):
        async with sem:
            try:
                k = await velas(api, simbolo)
                # ignora monedas sin vela reciente (sin actividad o suspendidas)
                if not k or time.time() * 1000 - k[-1]["time"] > 3 * dur:
                    return
                x = analizar(k, CFG)
                if not x or enviadas.get((simbolo, x["lado"])) == x["time"]:
                    return
                enviadas[(simbolo, x["lado"])] = x["time"]
                total.append(simbolo)
                # se actúa al momento, sin esperar a terminar el escaneo
                mostrada = len(total) <= MAX_SENALES
                if mostrada:
                    await telegram(s, mensaje(simbolo, x))
                if op:
                    motivo = await op.abrir(simbolo, x)
                    if motivo:
                        log.info("%s sin operación: %s", simbolo, motivo)
                        if mostrada:
                            await telegram(s, f"ℹ️ {html.escape(simbolo)}: sin operación · {motivo}")
            except Exception as e:
                errores.append(f"{simbolo}: {e}")

    await asyncio.gather(*(revisar(x) for x in lista))
    tardado = time.time() - inicio
    log.info("Revisadas %d monedas en %.0fs · señales %d · errores %d",
             len(lista), tardado, len(total), len(errores))
    if errores:
        log.warning("Ejemplo de error: %s", errores[0])
    if tardado > MINUTOS[TF] * 60:
        log.warning("El escaneo tarda más que una vela: sube TIMEFRAME o MIN_VOLUMEN_24H_USDT")


async def vigilar(op):
    while True:
        try:
            await op.gestionar()
        except Exception as e:
            log.error("Gestión: %s", e)
        await asyncio.sleep(15)


async def comandos(s, op):
    """/estado /pausa /seguir /cerrartodo, solo desde TELEGRAM_CHAT_ID."""
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    desde, arranque = 0, time.time()
    while True:
        try:
            async with s.get(url, params={"offset": desde, "timeout": 10}) as r:
                datos = await r.json(content_type=None)
            for u in datos.get("result", []):
                desde = u["update_id"] + 1
                m = u.get("message") or {}
                if str(m.get("chat", {}).get("id")) != CHAT_ID or m.get("date", 0) < arranque:
                    continue
                orden = (m.get("text") or "").strip().lower()
                if orden in ("/pausa", "/seguir"):
                    op.estado["pausa"] = orden == "/pausa"
                    op.guardar()
                    await telegram(s, "⏸ Sin nuevas entradas" if op.estado["pausa"] else "▶️ Operando")
                elif orden == "/cerrartodo":
                    await op.cerrar_todo()
                    await telegram(s, "Bot en pausa. Usa /seguir para reanudar.")
                elif orden == "/estado":
                    capital, _ = await op.capital()
                    filas = [f"{k.replace('|', ' ')} · entrada {p['entrada']:g} · stop {p['stop']:g}"
                             for k, p in op.posiciones.items()]
                    await telegram(s, html.escape(f"Capital: {capital:.2f} {op.activo} · "
                                   f"{'PAUSA' if op.estado['pausa'] else 'activo'}\n" +
                                   ("\n".join(filas) or "Sin posiciones")))
        except Exception as e:
            log.error("Comandos: %s", type(e).__name__)
        await asyncio.sleep(2)


async def main():
    if not TOKEN or not CHAT_ID:
        raise SystemExit("Faltan TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID")
    if TF not in MINUTOS:
        raise SystemExit(f"TIMEFRAME no válido: {TF}. Opciones: {', '.join(MINUTOS)}")
    if MODO not in ("avisos", "demo", "real"):
        raise SystemExit("MODO debe ser avisos, demo o real")
    clave = os.getenv("BINGX_API_KEY", "").strip()
    secreto = os.getenv("BINGX_SECRET_KEY", "").strip()
    if MODO != "avisos" and not (clave and secreto):
        raise SystemExit("Faltan BINGX_API_KEY y BINGX_SECRET_KEY")
    if MODO == "real" and os.getenv("CONFIRMO_DINERO_REAL", "").strip() != "SI":
        raise SystemExit("Para operar en real pon CONFIRMO_DINERO_REAL=SI")
    enviadas = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        privada = "https://open-api-vst.bingx.com" if MODO == "demo" else BASE_URL
        api = BingX(s, BASE_URL, privada, clave, secreto, RPS)
        op = None
        if MODO != "avisos":
            carpeta = env("CARPETA_DATOS", "datos", str)
            os.makedirs(carpeta, exist_ok=True)

            async def avisar(texto):
                log.info(texto)
                await telegram(s, html.escape(texto))

            op = Operador(api, avisar, SALIDA, RIESGO, "VST" if MODO == "demo" else "USDT", TF,
                          lambda simbolo: velas(api, simbolo), f"{carpeta}/estado_{MODO}.json")
            await simbolos(api, op)
            await op.comprobar_cuenta()
        await telegram(s, f"🤖 Bot activo · MODO {MODO.upper()} · {TF}")
        tareas = [asyncio.create_task(vigilar(op)), asyncio.create_task(comandos(s, op))] if op else []
        while True:
            try:
                await ciclo(s, api, op, enviadas)
            except Exception:
                log.exception("Fallo en el ciclo")
            dur = MINUTOS[TF] * 60
            await asyncio.sleep(dur - time.time() % dur + 3)  # 3 s tras el cierre de vela


if __name__ == "__main__":
    asyncio.run(main())
