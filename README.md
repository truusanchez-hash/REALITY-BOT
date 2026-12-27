# Bot de señales BingX → Telegram

Revisa los futuros perpetuos USDT/USDC de BingX y avisa por Telegram.
Por defecto solo envía señales. Con `OPERAR_REAL=true` abre órdenes reales (ver abajo).

## La señal: 2º toque de banda
Bandas: EMA 55 ± 4 ATR (las de "Reversal Trap Probability Bands").

- **LONG:** toca la línea verde de abajo → sube a la línea media → vuelve a tocar la verde.
- **SHORT:** toca la línea roja de arriba → baja a la media → vuelve a tocar la roja.
- Se anula si llega a la banda contraria o pasan más de 150 velas entre toques.
- Stop: 1 ATR más allá de la banda. Objetivo: la línea media en el momento del aviso.
- Estrellas (0 a 3): divergencia RSI, línea media sin tendencia en contra, pico de volumen.

## Ganancia y pérdida en cada aviso
Cada señal indica cuántos USDT pierdes en el stop, cuántos ganas en el objetivo y el precio
aproximado de liquidación, según `MARGEN_USDT` (20) y `APALANCAMIENTO` (2).

- Supone **margen aislado** e incluye la comisión de 0,05 % al abrir y al cerrar.
- No incluye funding ni deslizamiento.
- La liquidación es una estimación: compárala con la que muestra BingX antes de abrir.
- En la UE el máximo para minoristas en futuros cripto de este tipo es 2x.

## Instalación (GitHub + Railway)
1. Telegram: crea el bot con @BotFather y copia el token. Escríbele un mensaje y abre
   `https://api.telegram.org/bot<TOKEN>/getUpdates` para ver tu `chat.id`.
2. GitHub: descomprime el zip y sube **los archivos** (no el zip) a un repositorio privado.
3. Railway: New Project → Deploy from GitHub repo.
4. En Variables añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` (el resto, ver `.env.example`).
5. En Settings elige una región de Europa o Asia (BingX restringe EE. UU.).

Nunca subas el token a GitHub.

## Prueba histórica
Al arrancar, el bot prueba la señal en las 40 monedas con más volumen (unos 15 días en 5m)
y manda el resultado a Telegram. Supone que entras en la banda (o al cierre de la vela de
confirmación), sales en el stop o el objetivo y pagas 0,05 % por lado. No incluye
deslizamiento ni funding, y en el modo toque el aviso real llega algo después del toque.

## Ajustes
| Quiero | Variable |
|---|---|
| Cambiar lo que metes o el apalancamiento | `MARGEN_USDT`, `APALANCAMIENTO` |
| Menos avisos y más filtrados | `CALIDAD_MIN=2` |
| Esperar una vela a favor antes de avisar | `MODO=confirmado` |
| Que pesen menos las comisiones | `TIMEFRAME=15m` |
| Solo monedas con volumen | `MIN_VOLUMEN_24H_USDT=2000000` |
| Recuperar también la señal anterior | `ESTRATEGIA=ambas` |

En modo toque el bot escanea sin parar. Con todas las monedas una vuelta tarda unos 2 minutos,
así que el aviso puede llegar con ese retraso.

## Licencia
Estrategia adaptada de "Reversal Trap Probability Bands" © BigBeluga,
CC BY-NC-SA 4.0. Uso no comercial y misma licencia para las copias.

## Dinero real
- Variables: `OPERAR_REAL=true`, `BINGX_API_KEY`, `BINGX_API_SECRET` (permiso de futuros, sin retiro).
- Añade un Volume en `/data` y pon `ESTADO_PATH=/data/estado.json`.
- Entrada a mercado con stop y objetivo en la misma orden, margen aislado.
- Límites: `MAX_POSICIONES`, `MAX_OPERACIONES_DIA`, `MAX_PERDIDA_DIA_USDT` (frena entradas, no cierra).
- Telegram: `/estado` `/pausa` `/reanudar` `/cerrar_todo`.
