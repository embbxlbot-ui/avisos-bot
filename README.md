# avisos-bot

Cuenta no oficial [@espana.bxl](https://www.instagram.com/espana.bxl/).

- `bot.yml` ejecuta el bot: revisa las fuentes, envía propuestas a Telegram y publica las que se aprueban o no se descartan en 2 horas.
- Lo que aparece en el feed, también lo que se sube desde el móvil, se comparte en las stories con la función `share_stories`.
- `reloj.yml` lo vuelve a lanzar. Usa el temporizador del entorno `espera` (Settings > Environments). Para parar el bot, desactiva los dos en Actions.
- `renovar-token.yml` renueva `IG_TOKEN` cada lunes. Necesita el secreto `CLAVE_SECRETOS`, una clave de GitHub limitada a este repositorio con el permiso Secrets de lectura y escritura.
