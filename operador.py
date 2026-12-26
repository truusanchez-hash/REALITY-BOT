"""Abre, protege y cierra posiciones reales (o demo) en BingX. Modo cobertura (hedge)."""
import asyncio
import json
import logging
import math
import os
import time
import uuid
from datetime import datetime, timezone

from bingx import Desconocido, ErrorBingX, numero
from salidas import indicadores, mejor_stop, nivel_parcial, nueva_posicion, revisar_vela, signo, stop_entrada

log = logging.getLogger("operador")
ORDEN = "/openApi/swap/v2/trade/order"
STOPS = ("STOP_MARKET", "STOP")


def abajo(x, decimales):
    f = 10 ** decimales
    return math.floor(x * f + 1e-9) / f


def calcular_cantidad(capital, entrada, stop, contrato, riesgo):
    """Cantidad tal que, si salta el stop, se pierde como mucho riesgo_pct del capital."""
    distancia = abs(entrada - stop)
    if capital <= 0 or distancia <= 0 or distancia / entrada * 100 > riesgo["max_stop_pct"]:
        return 0.0
    # con margen aislado, el stop debe saltar bastante antes de la liquidación
    if distancia / entrada > 0.6 / riesgo["apalancamiento"]:
        return 0.0
    perdida_unidad = distancia + 2 * riesgo["comision"] * entrada
    cantidad = capital * riesgo["riesgo_pct"] / 100 / perdida_unidad
    cantidad = min(cantidad, capital * riesgo["max_nocional_x"] / entrada)
    cantidad = abajo(cantidad, int(contrato["quantityPrecision"]))
    if cantidad < float(contrato.get("tradeMinQuantity") or 0):
        return 0.0
    if cantidad * entrada < float(contrato.get("tradeMinUSDT") or 2):
        return 0.0
    return cantidad


class Operador:
    def __init__(self, api, avisar, cfg_salida, riesgo, activo, tf, velas, fichero):
        self.api, self.avisar, self.cfg, self.riesgo = api, avisar, cfg_salida, riesgo
        self.activo, self.tf, self.velas, self.fichero = activo, tf, velas, fichero
        self.lock = asyncio.Lock()
        self.contratos = {}
        self.estado = {"posiciones": {}, "senales": {}, "dia": "", "capital_dia": 0, "pausa": False, "enfriar": {}}
        if os.path.exists(fichero):  # si está corrupto, mejor no arrancar
            with open(fichero) as f:
                self.estado.update(json.load(f))

    @property
    def posiciones(self):
        return self.estado["posiciones"]

    def guardar(self):
        with open(self.fichero + ".tmp", "w") as f:
            json.dump(self.estado, f)
        os.replace(self.fichero + ".tmp", self.fichero)

    # ---------- consultas ----------
    async def capital(self):
        d = await self.api.privado("GET", "/openApi/swap/v3/user/balance")
        for a in d:
            if a.get("asset") == self.activo:
                return float(a["equity"]), float(a["availableMargin"])
        return 0.0, 0.0

    async def abiertas(self):
        d = await self.api.privado("GET", "/openApi/swap/v2/user/positions") or []
        return {(p["symbol"], p["positionSide"]): p for p in d if float(p.get("positionAmt") or 0) != 0}

    async def stops(self, simbolo, lado):
        d = await self.api.privado("GET", "/openApi/swap/v2/trade/openOrders", symbol=simbolo)
        return [o for o in (d or {}).get("orders", [])
                if o.get("type") in STOPS and o.get("positionSide") == lado]

    async def precio(self, simbolo):
        d = await self.api.publico("/openApi/swap/v2/quote/premiumIndex", {"symbol": simbolo})
        d = d[0] if isinstance(d, list) else d
        return float(d["markPrice"])

    async def comprobar_cuenta(self):
        d = await self.api.privado("GET", "/openApi/swap/v1/positionSide/dual")
        if str(d.get("dualSidePosition")).lower() != "true":
            raise SystemExit("Activa el modo cobertura (Hedge Mode) en BingX antes de operar")
        capital, _ = await self.capital()
        if capital <= 0:
            raise SystemExit(f"No hay saldo {self.activo} en futuros perpetuos")
        ajenas = [f"{s} {l}" for s, l in await self.abiertas() if f"{s}|{l}" not in self.posiciones]
        if ajenas:
            await self.avisar("⚠️ Posiciones que el bot NO gestiona (revisa su stop): " + ", ".join(ajenas))
        return capital

    # ---------- órdenes ----------
    async def mercado(self, simbolo, lado, cantidad, cerrar, **extra):
        compra = (lado == "LONG") != cerrar
        return await self.api.privado("POST", ORDEN, symbol=simbolo, side="BUY" if compra else "SELL",
                                      positionSide=lado, type="MARKET", quantity=cantidad,
                                      clientOrderId="rev" + uuid.uuid4().hex[:20], **extra)

    def redondear(self, simbolo, p):
        return round(p, int(self.contratos[simbolo]["pricePrecision"]))

    async def poner_stop(self, simbolo, lado, cantidad, stop):
        await self.api.privado("POST", ORDEN, symbol=simbolo, side="SELL" if lado == "LONG" else "BUY",
                               positionSide=lado, type="STOP_MARKET", quantity=cantidad,
                               stopPrice=self.redondear(simbolo, stop), workingType="MARK_PRICE")

    async def cancelar(self, simbolo, ordenes):
        for o in ordenes:
            try:
                await self.api.privado("DELETE", ORDEN, symbol=simbolo, orderId=o["orderId"])
            except (ErrorBingX, Desconocido) as e:
                log.warning("No se pudo cancelar %s: %s", o["orderId"], e)

    async def cambiar_stop(self, simbolo, pos):
        """Primero pone el nuevo y después quita el viejo: nunca queda sin protección."""
        lado = pos["lado"]
        pos["stop_pendiente"] = True  # si algo falla, se reintenta en la próxima pasada
        viejos = await self.stops(simbolo, lado)
        p = await self.precio(simbolo)
        if (p - pos["stop"]) * signo(pos) <= 0:  # el precio ya ha cruzado el stop nuevo
            return await self.cerrar(simbolo, pos, "stop dinámico")
        try:
            await self.poner_stop(simbolo, lado, pos["cantidad"], pos["stop"])
        except ErrorBingX:
            # BingX puede no admitir dos stops a la vez: quitar y volver a poner
            await self.cancelar(simbolo, viejos)
            viejos = []
            try:
                await self.poner_stop(simbolo, lado, pos["cantidad"], pos["stop"])
            except (ErrorBingX, Desconocido) as e:
                await self.avisar(f"🚨 {simbolo}: no se puede poner el stop ({e}). Cierro.")
                return await self.cerrar(simbolo, pos, "sin stop")
        await self.cancelar(simbolo, viejos)
        pos["stop_pendiente"] = False

    async def cerrar(self, simbolo, pos, motivo):
        try:
            await self.mercado(simbolo, pos["lado"], pos["cantidad"], cerrar=True)
        except (ErrorBingX, Desconocido) as e:
            await asyncio.sleep(2)
            if (simbolo, pos["lado"]) in await self.abiertas():
                await self.avisar(f"🚨 NO se pudo cerrar {simbolo} {pos['lado']}: {e}. Revísalo en BingX.")
                return
        await self.finalizar(simbolo, pos, motivo)

    async def finalizar(self, simbolo, pos, motivo):
        await self.cancelar(simbolo, await self.stops(simbolo, pos["lado"]))
        self.posiciones.pop(f"{simbolo}|{pos['lado']}", None)
        self.estado["enfriar"][simbolo] = time.time() + self.riesgo["enfriar_min"] * 60
        self.guardar()
        await self.avisar(f"🏁 {simbolo} {pos['lado']} cerrada · {motivo}")

    # ---------- entrada ----------
    async def puede_abrir(self, simbolo):
        hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        capital, libre = await self.capital()
        if self.estado["dia"] != hoy:
            self.estado.update(dia=hoy, capital_dia=capital)
            self.guardar()
        if self.estado["pausa"]:
            return None, "bot en pausa"
        if capital <= self.estado["capital_dia"] * (1 - self.riesgo["max_perdida_dia_pct"] / 100):
            return None, "límite de pérdida diaria"
        if len(self.posiciones) >= self.riesgo["max_posiciones"]:
            return None, f"ya hay {len(self.posiciones)} posiciones abiertas (MAX_POSICIONES)"
        if time.time() < self.estado["enfriar"].get(simbolo, 0):
            return None, "moneda en enfriamiento"
        if any(s == simbolo for s, _ in await self.abiertas()):
            return None, "ya hay posición en la moneda"
        return (capital, libre), ""

    async def abrir(self, simbolo, x):
        """Devuelve el motivo si la señal no se opera (lo demás ya se avisa aquí)."""
        async with self.lock:
            clave = f"{simbolo}|{x['lado']}"
            if self.estado["senales"].get(clave) == x["time"]:
                return
            if simbolo not in self.contratos:
                return "no se puede operar por API (o es un contrato USDC)"
            saldo, motivo = await self.puede_abrir(simbolo)
            if not saldo:
                return motivo
            capital, libre = saldo
            lado, d = x["lado"], 1 if x["lado"] == "LONG" else -1
            p = await self.precio(simbolo)
            riesgo_senal = abs(x["entrada"] - x["stop"])
            if (p - x["stop"]) * d <= 0 or (p - x["entrada"]) * d > 0.3 * riesgo_senal:
                return "el precio ya se ha movido"
            stop = self.redondear(simbolo, x["stop"])
            cantidad = calcular_cantidad(capital, p, stop, self.contratos[simbolo], self.riesgo)
            lev = self.riesgo["apalancamiento"]
            if abs(p - stop) / p > min(self.riesgo["max_stop_pct"] / 100, 0.6 / lev):
                return "stop demasiado lejos"
            if not cantidad:
                return "tamaño por debajo del mínimo de BingX para tu capital y riesgo"
            if cantidad * p / lev > libre * 0.9:
                return "falta margen libre"
            try:
                try:
                    await self.api.privado("POST", "/openApi/swap/v2/trade/marginType",
                                           symbol=simbolo, marginType="ISOLATED")
                except ErrorBingX as e:
                    log.info("marginType %s: %s", simbolo, e)
                await self.api.privado("POST", "/openApi/swap/v2/trade/leverage",
                                       symbol=simbolo, side=lado, leverage=lev)
            except (ErrorBingX, Desconocido) as e:
                await self.avisar(f"⚠️ {simbolo}: no pude fijar el apalancamiento, no entro ({e})")
                return
            self.estado["senales"][clave] = x["time"]
            self.guardar()
            # a mano, para que las monedas baratas no salgan como 1.5e-05
            sl = f'{{"type":"STOP_MARKET","stopPrice":{numero(stop)},"workingType":"MARK_PRICE"}}'
            try:
                await self.mercado(simbolo, lado, cantidad, cerrar=False, stopLoss=sl)
            except ErrorBingX as e:
                await self.avisar(f"⚠️ {simbolo}: entrada rechazada ({e})")
                return
            except Desconocido as e:
                log.warning("Entrada sin confirmar, compruebo: %s", e)
            real = None
            for _ in range(5):
                await asyncio.sleep(1)
                try:
                    real = (await self.abiertas()).get((simbolo, lado))
                except (ErrorBingX, Desconocido) as e:
                    log.warning("Consulta de posición: %s", e)
                if real:
                    break
            if not real:
                await self.avisar(f"⚠️ {simbolo}: no aparece la posición tras la orden. Revisa BingX.")
                return
            pos = nueva_posicion(lado, float(real["avgPrice"]), stop, abs(float(real["positionAmt"])),
                                 self.cfg, x["time"])
            self.posiciones[clave] = pos
            self.guardar()
            await self.asegurar(simbolo, pos)
            if clave in self.posiciones:
                await self.avisar(f"✅ {lado} {simbolo} abierta\nEntrada {pos['entrada']:g} · Stop {stop:g}\n"
                                  f"Cantidad {pos['cantidad']:g} · Riesgo aprox. "
                                  f"{pos['r'] * pos['cantidad']:.2f} {self.activo}")

    async def asegurar(self, simbolo, pos):
        """Garantiza que hay un stop en el exchange; si no se puede, cierra."""
        if await self.stops(simbolo, pos["lado"]):
            return
        try:
            await self.poner_stop(simbolo, pos["lado"], pos["cantidad"], pos["stop"])
        except (ErrorBingX, Desconocido) as e:
            if await self.stops(simbolo, pos["lado"]):  # ya estaba (tardó en aparecer)
                return
            await self.avisar(f"🚨 {simbolo} sin stop ({e}). Cierro a mercado.")
            await self.cerrar(simbolo, pos, "sin stop")

    # ---------- gestión ----------
    async def gestionar(self):
        async with self.lock:
            if not self.posiciones:
                return
            reales = await self.abiertas()
            for clave, pos in list(self.posiciones.items()):
                try:
                    await self.gestionar_una(clave.split("|")[0], pos, reales)
                except Exception as e:
                    log.exception("Gestión %s", clave)
                    await self.avisar(f"⚠️ Error gestionando {clave}: {type(e).__name__}")

    async def gestionar_una(self, simbolo, pos, reales):
        real = reales.get((simbolo, pos["lado"]))
        if not real:
            return await self.finalizar(simbolo, pos, "saltó el stop o cierre manual")
        pos["cantidad"] = abs(float(real["positionAmt"]))
        await self.asegurar(simbolo, pos)
        if f"{simbolo}|{pos['lado']}" not in self.posiciones:
            return
        k = await self.velas(simbolo)
        ind = indicadores(k)
        antes = pos["stop"]
        for v in [v for v in k if v["time"] > pos["ultima_vela"]]:
            pos["ultima_vela"] = v["time"]
            if revisar_vela(pos, v, ind, self.cfg):
                return await self.cerrar(simbolo, pos, "agotamiento en la banda")
        cambiar = pos["stop"] != antes or pos.get("stop_pendiente", False)
        if not pos["parcial_hecho"]:
            p = await self.precio(simbolo)
            if (p - nivel_parcial(pos, ind["base"])) * signo(pos) >= 0:
                await self.parcial(simbolo, pos)
                cambiar = True
        self.guardar()
        if cambiar:
            await self.cambiar_stop(simbolo, pos)
            self.guardar()

    async def parcial(self, simbolo, pos):
        c = self.contratos[simbolo]
        parte = abajo(pos["cantidad"] * self.cfg.parcial_pct / 100, int(c["quantityPrecision"]))
        pos["parcial_hecho"] = True  # se marca antes: nunca repetir una venta parcial
        pos["stop"] = mejor_stop(pos, stop_entrada(pos, self.cfg))
        self.guardar()
        if parte <= 0 or parte >= pos["cantidad"] or parte < float(c.get("tradeMinQuantity") or 0):
            return
        try:
            await self.mercado(simbolo, pos["lado"], parte, cerrar=True)
        except (ErrorBingX, Desconocido) as e:
            await self.avisar(f"⚠️ {simbolo}: parcial sin confirmar ({e})")
        await asyncio.sleep(1)
        real = (await self.abiertas()).get((simbolo, pos["lado"]))
        if real:
            pos["cantidad"] = abs(float(real["positionAmt"]))
            await self.avisar(f"💰 {simbolo}: parcial cobrado, stop a la entrada, el resto corre")

    async def cerrar_todo(self):
        """Cierra solo las posiciones abiertas por el bot."""
        async with self.lock:
            self.estado["pausa"] = True
            self.guardar()
            reales = await self.abiertas()
            for clave, pos in list(self.posiciones.items()):
                simbolo = clave.split("|")[0]
                real = reales.get((simbolo, pos["lado"]))
                if real:
                    pos["cantidad"] = abs(float(real["positionAmt"]))
                    await self.cerrar(simbolo, pos, "orden /cerrartodo")
                else:
                    await self.finalizar(simbolo, pos, "ya estaba cerrada")
