# avisos-bot

Cuenta no oficial [@espana.bxl](https://www.instagram.com/espana.bxl/).

- `bot.yml` ejecuta el bot: revisa las fuentes, envía propuestas a Telegram y publica las que se aprueban o no se descartan en 2 horas.
- Al mandar el enlace de un tweet por Telegram, el bot prepara una tarjeta y la propone igual que los avisos. El texto que lo acompañe va en el pie de foto. Con `sin traducir` sale en su idioma y con `repetir` se vuelve a proponer uno ya publicado.
- Las cuentas de X vigiladas están en `sources.json` (`"type": "x"`). Los tweets nuevos se detectan con nitter.cf, que no es oficial, y el contenido se pide a X.
- Lo que aparece en el feed, también lo que se sube desde el móvil, se comparte en las stories con la función `share_stories`.
- `reloj.yml` lo vuelve a lanzar. Usa el temporizador del entorno `espera` (Settings > Environments). Para parar el bot, desactiva los dos en Actions.
- `renovar-token.yml` renueva `IG_TOKEN` cada lunes. Necesita el secreto `CLAVE_SECRETOS`, una clave de GitHub limitada a este repositorio con el permiso Secrets de lectura y escritura.
