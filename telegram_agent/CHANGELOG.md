# Changelog

## 0.5.2

- Notas de voz con modelos que oyen (Voxtral, Gemini…): el modelo primero transcribe el audio en una petición
  aparte y luego el agente actúa con el texto. Antes el audio iba junto a las herramientas y al prompt de sistema,
  y Voxtral (que no admite prompt de sistema) respondía en inglés que no podía controlar nada.
- Todas las opciones salvo `telegram_token` son opcionales: se puede guardar en modo YAML solo con los campos
  que uses (p. ej. los 6 de OpenRouter) sin «Missing option»; el resto toma su valor por defecto.
- Si la app arranca sin `telegram_token` (la configuración no está guardada en Home Assistant), el log lo explica
  y dice cómo arreglarlo: volver a pegar los tokens, pulsar «Guardar» y reiniciar.

## 0.5.1

- Las opciones añadidas después de 0.1 pasan a ser opcionales: actualizar desde una versión antigua ya no da «Missing option» al guardar.

## 0.5.0

- OpenRouter: al arrancar consulta el catálogo, detecta si el modelo acepta audio y herramientas,
  y lista en el log los modelos con audio + herramientas ordenados por precio.
- Notas de voz nativas con cualquier modelo de OpenRouter que acepte audio; si el modelo no oye,
  se transcriben con Whisper vía OpenRouter usando la misma clave.
- Peticiones con `provider.require_parameters` para que OpenRouter solo use proveedores con tool calling.
- Esquemas de herramientas simplificados para todos los proveedores compatibles con OpenAI.

## 0.4.0

- Gemini como cerebro (endpoint compatible con OpenAI) con notas de voz nativas: el audio va directo
  al modelo, sin transcripción previa. Opción `audio_input` (auto | native | transcribe).
- Esquemas de herramientas adaptados a Gemini y reenvío de sus «thought signatures» entre pasos.
- Al arrancar se comprueba que el modelo existe y, si no, se listan alternativas en el log.

## 0.3.0

- Notas de voz, audios y vídeos redondos en Telegram: se transcriben y se procesan como texto.
  Motor por API compatible con OpenAI (Groq por defecto, nivel gratuito) o una entidad stt.* de Home Assistant.
- El bot muestra la transcripción («🎙️ …») antes de responder.

## 0.2.0

- Voz con Siri: la app crea `script.telegram_agent_ask`, que un Atajo de iOS llama con «Perform action»;
  la respuesta queda en `sensor.telegram_agent_answer` y Siri la lee. Misma conversación que en Telegram.
- Si una petición de voz necesita confirmación, Siri avisa y el botón ✅ llega a Telegram.

## 0.1.1

- Limpia espacios y saltos de línea de los tokens pegados.
- Comprueba al arrancar qué credencial ve Claude Code y lo indica en el log (sin mostrar el secreto).
- Mensaje claro en Telegram cuando Claude rechaza el token.
- Si el token de suscripción está en anthropic_api_key, lo usa como claude_oauth_token.

## 0.1.0

- Primera versión: control, consultas, historial, plantillas, automatizaciones y scripts (crear/editar/borrar),
  ayudantes, acciones diferidas, avisos desde HA y confirmación con botones.
- Backends: Claude Agent SDK (suscripción o API key) y API compatible con OpenAI.
