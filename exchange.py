"""Cliente de BingX futuros perpetuos (real) y simulador (papel)."""
import asyncio
import hashlib
import hmac
import json
import logging
import time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from urllib.parse import quote

import aiohttp
from yarl import URL

import config as C

log = logging.getLogger("exchange")
MINUTOS = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240}


class Limitador:
    def __init__(self, por_segundo):
        self.paso, self.siguiente = 1 / por_segundo, 0.0
        self.lock = asyncio.Lock()

    async def esperar(self):
        async with self.lock:
            turno = max(time.monotonic(), self.siguiente)
            self.siguiente = turno + self.paso
        await asyncio.sleep(max(turno - time.monotonic(), 0))


def redondear(x, decimales, abajo=False):
    q = Decimal(1).scaleb(-decimales)
    return float(Decimal(str(x)).quantize(q, rounding=ROUND_DOWN if abajo else ROUND_HALF_UP))


def texto_num(x):
    return format(Decimal(str(x)), "f")


class BingX:
    def __init__(self, sesion):
        self.s = sesion
        self.limite = Limitador(C.RPS)
        self.contratos = {}
        self.hedge = True

    async def _enviar(self, metodo, ruta, params=None, firmado=False, reintentos=3):
        """Solo se reintentan las lecturas: repetir una orden podría duplicarla."""
        if metodo != "GET":
            reintentos = 1
        error = None
        for intento in range(reintentos):
            await self.limite.esperar()
            p = dict(params or {})
            cabeceras = {}
            if firmado:
                p["timestamp"] = int(time.time() * 1000)
                p["recvWindow"] = 5000
                crudo = "&".join(f"{k}={p[k]}" for k in sorted(p))
                firma = hmac.new(C.API_SECRET.encode(), crudo.encode(), hashlib.sha256).hexdigest()
                consulta = "&".join(f"{k}={quote(str(p[k]), safe='')}" for k in sorted(p)) + f"&signature={firma}"
                cabeceras["X-BX-APIKEY"] = C.API_KEY
            else:
                consulta = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in p.items())
            url = URL(C.BASE_URL + ruta + ("?" + consulta if consulta else ""), encoded=True)
            try:
                async with self.s.request(metodo, url, headers=cabeceras) as resp:
                    d = await resp.json(content_type=None)
                if resp.status == 200 and d.get("code") == 0:
                    return d.get("data")
                error = f"HTTP {resp.status}, code {d.get('code')}: {d.get('msg')}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                error = type(e).__name__  # sin URL: lleva la firma
            if intento < reintentos - 1:
                await asyncio.sleep(2 ** intento)
        raise RuntimeError(f"{ruta}: {error}")

    # ── Datos públicos
    async def simbolos(self):
        datos = await self._enviar("GET", "/openApi/swap/v2/quote/contracts")
        self.contratos = {x["symbol"]: x for x in datos}
        sufijos = ("-USDT",) if C.REAL else ("-USDT", "-USDC")  # en real, solo margen USDT
        lista = [x["symbol"] for x in datos
                 if str(x.get("status")) == "1" and str(x.get("apiStateOpen", "true")).lower() == "true"
                 and x["symbol"].endswith(sufijos)]
        if C.SOLO_CRIPTO:
            lista = [x for x in lista if not x.startswith("NC")]
        if C.MIN_VOL_24H > 0:
            tickers = await self._enviar("GET", "/openApi/swap/v2/quote/ticker")
            liquidos = {t["symbol"] for t in tickers if float(t.get("quoteVolume") or 0) >= C.MIN_VOL_24H}
            lista = [x for x in lista if x in liquidos]
        return lista

    async def velas(self, simbolo, limite=None, fin=None):
        params = {"symbol": simbolo, "interval": C.TF, "limit": limite or C.VENTANA}
        if fin:
            params["endTime"] = fin
        datos = await self._enviar("GET", "/openApi/swap/v3/quote/klines", params)
        dur, ahora = MINUTOS[C.TF] * 60_000, time.time() * 1000
        out = [{"time": int(k["time"]), **{c: float(k[c]) for c in ("open", "high", "low", "close", "volume")}}
               for k in datos]
        out.sort(key=lambda k: k["time"])
        return [k for k in out if k["time"] + dur <= ahora]

    async def precio(self, simbolo):
        d = await self._enviar("GET", "/openApi/swap/v2/quote/premiumIndex", {"symbol": simbolo})
        d = d[0] if isinstance(d, list) else d
        return float(d["markPrice"])

    async def funding(self, simbolo):
        """Funding actual en % (positivo: pagan los largos)."""
        d = await self._enviar("GET", "/openApi/swap/v2/quote/premiumIndex", {"symbol": simbolo})
        d = d[0] if isinstance(d, list) else d
        return float(d.get("lastFundingRate") or 0) * 100

    # ── Cuenta
    async def iniciar(self):
        d = await self._enviar("GET", "/openApi/swap/v1/positionSide/dual", firmado=True)
        self.hedge = str(d["dualSidePosition"]).lower() == "true"

    async def capital(self):
        d = await self._enviar("GET", "/openApi/swap/v3/user/balance", firmado=True)
        usdt = next(x for x in d if x["asset"] == "USDT")
        return float(usdt["equity"]), float(usdt["availableMargin"])

    async def posiciones(self):
        d = await self._enviar("GET", "/openApi/swap/v2/user/positions", firmado=True)
        out = {}
        for p in d or []:
            amt = float(p.get("positionAmt") or 0)
            if not amt:
                continue
            lado = p.get("positionSide")
            if lado not in ("LONG", "SHORT"):
                lado = "LONG" if amt > 0 else "SHORT"
            out[(p["symbol"], lado)] = {"qty": abs(amt), "entrada": float(p["avgPrice"])}
        return out

    async def preparar(self, simbolo, lado):
        try:
            await self._enviar("POST", "/openApi/swap/v2/trade/marginType",
                               {"symbol": simbolo, "marginType": "ISOLATED"}, True)
        except RuntimeError as e:
            log.warning("%s margen aislado: %s", simbolo, e)
        # si el apalancamiento no se puede fijar, no se abre
        await self._enviar("POST", "/openApi/swap/v2/trade/leverage",
                           {"symbol": simbolo, "side": lado if self.hedge else "BOTH",
                            "leverage": C.APALANCAMIENTO}, True)

    def _orden(self, simbolo, lado, qty, abrir):
        compra = (lado == "LONG") == abrir
        p = {"symbol": simbolo, "side": "BUY" if compra else "SELL",
             "positionSide": lado if self.hedge else "BOTH", "quantity": texto_num(qty)}
        if not self.hedge and not abrir:
            p["reduceOnly"] = "true"
        return p

    async def abrir(self, simbolo, lado, qty, stop):
        p = self._orden(simbolo, lado, qty, True)
        p["type"] = "MARKET"
        # el stop viaja con la entrada: la posición nunca está sin protección
        p["stopLoss"] = json.dumps({"type": "STOP_MARKET", "stopPrice": stop, "workingType": "MARK_PRICE"},
                                   separators=(",", ":"))
        await self._enviar("POST", "/openApi/swap/v2/trade/order", p, True)

    async def cerrar(self, simbolo, lado, qty):
        p = self._orden(simbolo, lado, qty, False)
        p["type"] = "MARKET"
        await self._enviar("POST", "/openApi/swap/v2/trade/order", p, True)

    async def poner_stop(self, simbolo, lado, qty, stop):
        p = self._orden(simbolo, lado, qty, False)
        p.update(type="STOP_MARKET", stopPrice=texto_num(stop), workingType="MARK_PRICE")
        d = await self._enviar("POST", "/openApi/swap/v2/trade/order", p, True)
        o = d["order"]
        return str(o.get("orderID") or o["orderId"])

    async def stops(self, simbolo, lado):
        """[(id, precio)] de los stops vivos que cierran esa posición."""
        d = await self._enviar("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": simbolo}, True)
        cierre = "SELL" if lado == "LONG" else "BUY"
        return [(str(o["orderId"]), float(o.get("stopPrice") or 0)) for o in d.get("orders", [])
                if o.get("type") == "STOP_MARKET" and o.get("side") == cierre
                and o.get("positionSide") in (lado, "BOTH")]

    async def cancelar(self, simbolo, orden_id):
        await self._enviar("DELETE", "/openApi/swap/v2/trade/order",
                           {"symbol": simbolo, "orderId": orden_id}, True)


class Papel(BingX):
    """Mismos datos reales, órdenes simuladas."""
    def __init__(self, sesion):
        super().__init__(sesion)
        self.saldo = C.PAPEL_CAPITAL
        self.pos, self.ordenes, self.n = {}, {}, 0

    async def iniciar(self):
        pass

    async def capital(self):
        return self.saldo, self.saldo

    async def preparar(self, simbolo, lado):
        pass

    async def posiciones(self):
        for (sim, lado), p in list(self.pos.items()):
            precio = await self.precio(sim)
            s = 1 if lado == "LONG" else -1
            for oid, (os_, ol, q, stop) in list(self.ordenes.items()):
                if (os_, ol) == (sim, lado) and s * (precio - stop) <= 0:
                    await self.cerrar(sim, lado, q)
                    self.ordenes.pop(oid, None)
                    break
        return {k: dict(v) for k, v in self.pos.items()}

    async def abrir(self, simbolo, lado, qty, stop):
        precio = await self.precio(simbolo)
        self.saldo -= qty * precio * 0.0005
        self.pos[(simbolo, lado)] = {"qty": qty, "entrada": precio}
        await self.poner_stop(simbolo, lado, qty, stop)

    async def cerrar(self, simbolo, lado, qty):
        p = self.pos[(simbolo, lado)]
        precio = await self.precio(simbolo)
        q = min(qty, p["qty"])
        s = 1 if lado == "LONG" else -1
        self.saldo += s * (precio - p["entrada"]) * q - q * precio * 0.0005
        p["qty"] -= q
        if p["qty"] <= 1e-12:
            del self.pos[(simbolo, lado)]

    async def poner_stop(self, simbolo, lado, qty, stop):
        self.n += 1
        oid = f"papel{int(time.time())}-{self.n}"
        self.ordenes[oid] = (simbolo, lado, qty, stop)
        return oid

    async def stops(self, simbolo, lado):
        return [(i, o[3]) for i, o in self.ordenes.items() if o[:2] == (simbolo, lado)]

    async def cancelar(self, simbolo, orden_id):
        self.ordenes.pop(orden_id, None)
