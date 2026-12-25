# Bot de reversión BingX → Telegram (avisos, demo o real)

## Antes de nada (residentes en España/UE)
Los futuros perpetuos son derivados (MiFID II); la licencia MiCA de BingX EU no los cubre,
la CNMV advirtió sobre bingx.com en 2023 y el registro desde la UE está bloqueado desde julio
de 2026 (según fuentes consultadas en diciembre de 2026; compruébalo). Puedes quedarte sin la
protección del regulador o con la cuenta restringida.

## Señal
La de siempre: reversión desde EMA55 ± 4 ATR con RSI extremo. Opcional: `PUNTOS_VOLUMEN_MIN`.

## Salida
1. Stop inicial en BingX, enviado junto con la entrada.
2. Al tocar la EMA55 o ganar 1R: cierra el 50 % y sube el stop a la entrada (con comisiones).
3. El resto corre con stop dinámico a 3 ATR del máximo (mínimo en SHORT).
4. Al llegar a la banda contraria (3 ATR) el stop se ciñe a 1,2 ATR.
5. Si desde la banda gira (vuelve dentro o RSI extremo con vela contraria): cierra todo.

El stop vive en BingX. El parcial y el stop dinámico necesitan el bot encendido.

## Riesgo (valores por defecto)
0,5 % del capital por operación, x3 aislado, 2 posiciones, parada de entradas al perder 3 %
en el día (UTC), stop máximo 5 %. Un salto de precio o deslizamiento puede superar esas cifras.

## Puesta en marcha, en este orden
1. `python -m unittest discover tests`
2. `python backtest.py BTC-USDT ETH-USDT SOL-USDT --velas 6000`
3. Clave API en BingX: solo lectura + futuros perpetuos, **sin permiso de retiro**.
4. En BingX activa el modo cobertura (Hedge).
5. `MODO=demo` con saldo VST durante al menos 2 semanas. Comprueba en BingX que cada posición
   tiene su stop, que el parcial funciona y que el stop se mueve.
6. `MODO=real` y `CONFIRMO_DINERO_REAL=SI`, empezando con poco.

## Railway
Variables según `.env.example`. **Añade un Volume** montado en `/data` y pon
`CARPETA_DATOS=/data`; sin él, al redesplegar el bot olvida sus posiciones (conservan el stop,
pero dejan de gestionarse). Una sola réplica.

## Telegram
`/estado` · `/pausa` · `/seguir` · `/cerrartodo` (solo las posiciones del bot).

## Licencia
Estrategia adaptada de "Reversal Trap Probability Bands" © BigBeluga, CC BY-NC-SA 4.0.
Uso no comercial y misma licencia para las copias.
