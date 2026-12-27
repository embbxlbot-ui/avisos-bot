# avisos-bot

Cuenta no oficial [@espana.bxl](https://www.instagram.com/espana.bxl/).

- `bot.yml` ejecuta el bot: revisa las fuentes, envía propuestas a Telegram y publica las que se aprueban o no se descartan en 2 horas.
- Al mandar el enlace de un tweet por Telegram, el bot prepara una tarjeta y la propone igual que los avisos. El texto que lo acompañe va en el pie de foto. Con `sin traducir` sale en su idioma y con `repetir` se vuelve a proponer uno ya publicado.
- Las cuentas de X vigiladas están en `sources.json` (`"type": "x"`). Los tweets nuevos se detectan con Weir (weirapp.io), que no es oficial y necesita el secreto `WEIR_KEY`. El contenido se pide a X. Se consulta en cada arranque de día y una vez por hora de noche. Son como mucho unos 1.550 créditos al mes, más 1 por tweet nuevo, de los 2.000 gratuitos.
- Las imágenes del feed, también las que se suben desde el móvil, se comparten en las stories con la función `share_stories`. Los vídeos no.
- `reloj.yml` lo vuelve a lanzar. Usa el temporizador del entorno `espera` (Settings > Environments). Para parar el bot, desactiva los dos en Actions.
- `renovar-token.yml` renueva `IG_TOKEN` cada lunes. Necesita el secreto `CLAVE_SECRETOS`, una clave de GitHub limitada a este repositorio con el permiso Secrets de lectura y escritura.
- `estadisticas.yml` manda cada domingo por Telegram las estadísticas de Instagram. Las cifras no se guardan en el repositorio. La de seguidores va al secreto `IG_SEGUIDORES`, que se crea solo, para comparar con la semana siguiente.
