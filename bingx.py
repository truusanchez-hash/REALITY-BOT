"""Cliente mínimo de BingX (futuros perpetuos). Las órdenes NUNCA se reintentan a ciegas."""
import asyncio
import hashlib
import hmac
import time
from decimal import Decimal
from urllib.parse import quote, urlencode

import aiohttp
from yarl import URL


def numero(x):
    """Texto decimal sin notación científica (1.5e-05 -> 0.000015)."""
    t = format(Decimal(repr(x)), "f")
    return t.rstrip("0").rstrip(".") if "." in t else t


class ErrorBingX(Exception):
    """BingX ha rechazado la petición (no se ha ejecutado)."""


class Desconocido(Exception):
    """No sabemos si la petición llegó a ejecutarse: hay que comprobarlo."""


class Limitador:
    def __init__(self, por_segundo):
        self.paso = 1 / por_segundo
        self.siguiente = 0.0

    async def esperar(self):
        ahora = time.monotonic()
        turno = max(ahora, self.siguiente)
        self.siguiente = turno + self.paso
        await asyncio.sleep(turno - ahora)


class BingX:
    def __init__(self, sesion, url_datos, url_privada, clave="", secreto="", rps=5.0):
        self.s, self.url_datos, self.url_privada = sesion, url_datos, url_privada
        self.clave, self.secreto = clave, secreto
        self.limite = Limitador(rps)

    async def publico(self, ruta, params=None):
        error = None
        for intento in range(3):
            await self.limite.esperar()
            try:
                async with self.s.get(self.url_datos + ruta, params=params) as r:
                    d = await r.json(content_type=None)
                if r.status == 200 and d.get("code") == 0:
                    return d["data"]
                error = f"HTTP {r.status}, code {d.get('code')}: {d.get('msg')}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                error = type(e).__name__
            await asyncio.sleep(2 ** intento)
        raise ErrorBingX(f"{ruta}: {error}")

    def firmar(self, params):
        p = {**params, "recvWindow": 5000, "timestamp": int(time.time() * 1000)}
        p = {k: numero(v) if isinstance(v, float) else str(v) for k, v in p.items()}
        orden = sorted(p)
        crudo = "&".join(f"{k}={p[k]}" for k in orden)
        firma = hmac.new(self.secreto.encode(), crudo.encode(), hashlib.sha256).hexdigest()
        return urlencode([(k, p[k]) for k in orden] + [("signature", firma)], quote_via=quote)

    async def privado(self, metodo, ruta, **params):
        intentos = 3 if metodo == "GET" else 1
        for intento in range(intentos):
            await self.limite.esperar()
            # todo va en la URL, también en POST (como ccxt); en el cuerpo fallaba la firma del stopLoss
            url = URL(f"{self.url_privada}{ruta}?{self.firmar(params)}", encoded=True)
            try:
                async with self.s.request(metodo, url, headers={"X-BX-APIKEY": self.clave}) as r:
                    d = await r.json(content_type=None)
                    estado = r.status
                if estado >= 500 or not isinstance(d, dict) or "code" not in d:
                    raise ValueError(f"HTTP {estado}")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                if intento + 1 < intentos:
                    await asyncio.sleep(2 ** intento)
                    continue
                raise Desconocido(f"{metodo} {ruta}: {type(e).__name__}") from None
            if d["code"] != 0:
                raise ErrorBingX(f"{ruta}: {d['code']} {d.get('msg')}")
            return d.get("data")
