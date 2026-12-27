"""Órdenes reales en BingX: abre con stop y objetivo, vigila la posición y aplica límites."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import quote

import aiohttp
from yarl import URL

log = logging.getLogger("trader")


def num(x, decimales, modo=ROUND_HALF_UP):
    return format(Decimal(str(x)).quantize(Decimal(1).scaleb(-decimales), rounding=modo), "f")


class BingX:
    def __init__(self, sesion, limite, base_url, key, secret):
        self.s, self.limite, self.url, self.key, self.secret = sesion, limite, base_url, key, secret
        self.hedge = True

    async def pedir(self, metodo, ruta, params=None):
        """Peticiones firmadas. Solo se reintentan las lecturas: repetir una orden la duplicaría."""
        error = None
        for intento in range(3 if metodo == "GET" else 1):
            await self.limite.esperar()
            p = dict(params or {}, timestamp=int(time.time() * 1000), recvWindow=5000)
            crudo = "&".join(f"{k}={p[k]}" for k in sorted(p))
            firma = hmac.new(self.secret.encode(), crudo.encode(), hashlib.sha256).hexdigest()
            consulta = "&".join(f"{k}={quote(str(p[k]), safe='')}" for k in sorted(p)) + f"&signature={firma}"
            try:
                async with self.s.request(metodo, URL(f"{self.url}{ruta}?{consulta}", encoded=True),
                                          headers={"X-BX-APIKEY": self.key}) as resp:
                    d = await resp.json(content_type=None)
                if resp.status == 200 and d.get("code") == 0:
                    return d.get("data")
                error = f"HTTP {resp.status}, code {d.get('code')}: {d.get('msg')}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                error = type(e).__name__  # sin URL: lleva la firma
            await asyncio.sleep(2 ** intento)
        raise RuntimeError(f"{ruta}: {error}")

    async def capital(self):
        d = await self.pedir("GET", "/openApi/swap/v3/user/balance")
        usdt = next(x for x in d if x["asset"] == "USDT")
        return float(usdt["equity"]), float(usdt["availableMargin"])

    async def precio(self, simbolo):
        d = await self.pedir("GET", "/openApi/swap/v2/quote/premiumIndex", {"symbol": simbolo})
        return float((d[0] if isinstance(d, list) else d)["markPrice"])

    async def contrato(self, simbolo):
        d = await self.pedir("GET", "/openApi/swap/v2/quote/contracts")
        return next(x for x in d if x["symbol"] == simbolo)

    async def posiciones(self):
        out = {}
        for p in await self.pedir("GET", "/openApi/swap/v2/user/positions") or []:
            amt = float(p.get("positionAmt") or 0)
            if amt:
                lado = p.get("positionSide")
                if lado not in ("LONG", "SHORT"):
                    lado = "LONG" if amt > 0 else "SHORT"
                out[(p["symbol"], lado)] = abs(amt)
        return out

    def orden(self, simbolo, lado, qty, abrir):
        compra = (lado == "LONG") == abrir
        p = {"symbol": simbolo, "side": "BUY" if compra else "SELL",
             "positionSide": lado if self.hedge else "BOTH", "quantity": qty}
        if not self.hedge and not abrir:
            p["reduceOnly"] = "true"
        return p

    async def protecciones(self, simbolo, lado):
        """Órdenes de stop y objetivo vivas que cierran esa posición."""
        d = await self.pedir("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": simbolo})
        cierre = "SELL" if lado == "LONG" else "BUY"
        return [o for o in (d or {}).get("orders", [])
                if o.get("type") in ("STOP_MARKET", "TAKE_PROFIT_MARKET") and o.get("side") == cierre
                and o.get("positionSide") in (lado, "BOTH")]


class Trader:
    def __init__(self, ex, avisar, revisar, ruta, cfg):
        """revisar(senal) devuelve el motivo para descartarla, o None."""
        self.ex, self.avisar, self.revisar, self.cfg = ex, avisar, revisar, cfg
        self.ruta = Path(ruta)
        self.lock = asyncio.Lock()
        self.e = {"pos": {}, "dia": "", "capital_dia": 0.0, "ops": 0, "pausado": False, "enfriar": {}}
        if self.ruta.exists():  # si está corrupto, mejor parar que operar a ciegas
            self.e.update(json.loads(self.ruta.read_text(encoding="utf-8")))

    def guardar(self):
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ruta.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.e), encoding="utf-8")
        os.replace(tmp, self.ruta)

    async def iniciar(self):
        d = await self.ex.pedir("GET", "/openApi/swap/v1/positionSide/dual")
        self.ex.hedge = str(d["dualSidePosition"]).lower() == "true"
        equity, _ = await self.ex.capital()  # falla aquí si las claves no valen
        self.guardar()
        await self.vigilar()
        return equity

    async def _motivo(self, simbolo):
        if self.e["pausado"]:
            return "bot en pausa"
        if not simbolo.endswith("-USDT"):
            return "solo se opera margen USDT"
        if len(self.e["pos"]) >= self.cfg["max_posiciones"]:
            return "máximo de posiciones"
        if time.time() < self.e["enfriar"].get(simbolo, 0):
            return "enfriamiento"
        if any(s == simbolo for s, _ in await self.ex.posiciones()):
            return "ya hay posición en esa moneda"
        equity, disponible = await self.ex.capital()
        hoy = datetime.now(timezone.utc).date().isoformat()
        if self.e["dia"] != hoy:
            self.e.update(dia=hoy, capital_dia=equity, ops=0)
            self.guardar()
        if self.e["capital_dia"] - equity >= self.cfg["max_perdida_dia"]:
            return "límite de pérdida diaria"
        if self.e["ops"] >= self.cfg["max_ops_dia"]:
            return "máximo de operaciones del día"
        if disponible < self.cfg["margen"] * 1.05:
            return "saldo disponible insuficiente"
        return None

    async def abrir(self, simbolo, x):
        async with self.lock:
            motivo = await self._motivo(simbolo)
            if motivo:
                log.info("%s no se abre: %s", simbolo, motivo)
                return
            lado, d = x["lado"], 1 if x["lado"] == "LONG" else -1
            precio = await self.ex.precio(simbolo)
            c = await self.ex.contrato(simbolo)
            dec = int(c["pricePrecision"])
            stop, objetivo = num(x["stop"], dec), num(x["objetivo"], dec)
            if d * (precio - x["entrada"]) / x["entrada"] > self.cfg["max_desliz"]:
                motivo = "el precio se ha ido, no se persigue"
            elif not d * float(stop) < d * precio < d * float(objetivo):
                motivo = "el precio ya no está entre el stop y el objetivo"
            else:
                motivo = self.revisar(dict(x, entrada=precio))
            qty = num(self.cfg["margen"] * self.cfg["apalancamiento"] / precio,
                      int(c["quantityPrecision"]), ROUND_DOWN)
            if not motivo and (float(qty) <= 0 or float(qty) < float(c.get("tradeMinQuantity") or 0)
                               or float(qty) * precio < float(c.get("tradeMinUSDT") or 2)):
                motivo = "tamaño por debajo del mínimo"
            if motivo:
                log.info("%s no se abre: %s", simbolo, motivo)
                return

            # margen aislado y apalancamiento: si alguno falla, no se abre
            await self.ex.pedir("POST", "/openApi/swap/v2/trade/marginType",
                                {"symbol": simbolo, "marginType": "ISOLATED"})
            await self.ex.pedir("POST", "/openApi/swap/v2/trade/leverage",
                                {"symbol": simbolo, "side": lado if self.ex.hedge else "BOTH",
                                 "leverage": self.cfg["apalancamiento"]})
            p = self.ex.orden(simbolo, lado, qty, True)
            p["type"] = "MARKET"
            for campo, tipo, valor in (("stopLoss", "STOP_MARKET", stop), ("takeProfit", "TAKE_PROFIT_MARKET", objetivo)):
                p[campo] = json.dumps({"type": tipo, "stopPrice": float(valor), "workingType": "MARK_PRICE"},
                                      separators=(",", ":"))
            clave = f"{simbolo}|{lado}"
            self.e["pos"][clave] = dict(simbolo=simbolo, lado=lado, stop=stop, objetivo=objetivo, creada=time.time())
            self.e["ops"] += 1
            self.guardar()  # antes de enviar: si el bot muere aquí, se recupera al arrancar
            try:
                await self.ex.pedir("POST", "/openApi/swap/v2/trade/order", p)
            except Exception as e:
                await self.avisar(f"⚠️ {simbolo}: respuesta dudosa al abrir ({e}). Compruébalo en BingX.")
                return
            await self.avisar(f"💵 ORDEN REAL {lado} {simbolo} · cantidad {qty}\nStop {stop} · Objetivo {objetivo}")
            await asyncio.sleep(2)
            await self._proteger(clave, await self.ex.posiciones())

    async def _cerrar(self, simbolo, lado, qty):
        p = self.ex.orden(simbolo, lado, format(Decimal(str(qty)), "f"), False)
        p["type"] = "MARKET"
        await self.ex.pedir("POST", "/openApi/swap/v2/trade/order", p)

    async def _quitar_ordenes(self, p):
        for o in await self.ex.protecciones(p["simbolo"], p["lado"]):
            try:
                await self.ex.pedir("DELETE", "/openApi/swap/v2/trade/order",
                                    {"symbol": p["simbolo"], "orderId": str(o["orderId"])})
            except Exception as e:
                log.info("%s: orden no cancelada (%s)", p["simbolo"], e)

    async def _proteger(self, clave, posiciones):
        """Si la posición cerró, limpia. Si sigue abierta, asegura stop y objetivo."""
        p = self.e["pos"][clave]
        qty = posiciones.get((p["simbolo"], p["lado"]))
        if not qty:
            if time.time() - p["creada"] < 30:
                return
            await self._quitar_ordenes(p)
            del self.e["pos"][clave]
            self.e["enfriar"][p["simbolo"]] = time.time() + 3600
            self.guardar()
            equity, _ = await self.ex.capital()
            await self.avisar(f"🏁 Cerrada {p['lado']} {p['simbolo']} (stop, objetivo o manual). "
                              f"Capital: {equity:.2f} USDT")
            return
        vivas = {o["type"] for o in await self.ex.protecciones(p["simbolo"], p["lado"])}
        for tipo, precio in (("STOP_MARKET", p["stop"]), ("TAKE_PROFIT_MARKET", p["objetivo"])):
            if tipo in vivas:
                continue
            orden = self.ex.orden(p["simbolo"], p["lado"], format(Decimal(str(qty)), "f"), False)
            orden.update(type=tipo, stopPrice=precio, workingType="MARK_PRICE")
            try:
                await self.ex.pedir("POST", "/openApi/swap/v2/trade/order", orden)
            except Exception as e:
                if tipo == "STOP_MARKET":
                    await self.avisar(f"🚨 {p['simbolo']}: no se pudo poner el stop ({e}). Cierro.")
                    await self._cerrar(p["simbolo"], p["lado"], qty)
                    return
                log.warning("%s: sin objetivo (%s)", p["simbolo"], e)

    async def vigilar(self):
        async with self.lock:
            if not self.e["pos"]:
                return
            posiciones = await self.ex.posiciones()
            for clave in list(self.e["pos"]):
                try:
                    await self._proteger(clave, posiciones)
                except Exception:
                    log.exception("Vigilando %s", clave)

    async def comando(self, texto):
        if texto in ("/pausa", "/reanudar"):
            self.e["pausado"] = texto == "/pausa"
            self.guardar()
            await self.avisar("⏸ Sin entradas nuevas." if self.e["pausado"] else "▶️ Entradas activadas.")
        elif texto == "/estado":
            equity, _ = await self.ex.capital()
            lineas = [f"Capital {equity:.2f} USDT" + (" · PAUSADO" if self.e["pausado"] else ""),
                      f"Entradas del día: {self.e['ops']}"]
            lineas += [f"{p['lado']} {p['simbolo']} · stop {p['stop']} · objetivo {p['objetivo']}"
                       for p in self.e["pos"].values()]
            await self.avisar("\n".join(lineas))
        elif texto == "/cerrar_todo":
            async with self.lock:
                self.e["pausado"] = True
                self.guardar()
                posiciones = await self.ex.posiciones()
                for p in self.e["pos"].values():  # solo las que abrió el bot
                    qty = posiciones.get((p["simbolo"], p["lado"]))
                    try:
                        if qty:
                            await self._cerrar(p["simbolo"], p["lado"], qty)
                        await self._quitar_ordenes(p)
                        p["creada"] = 0
                    except Exception as e:
                        await self.avisar(f"🚨 {p['simbolo']}: no se pudo cerrar ({e}). Revisa BingX.")
            await asyncio.sleep(2)
            await self.vigilar()
            await self.avisar("Bot en pausa. /reanudar para volver. Comprueba en BingX que no queda nada abierto.")
