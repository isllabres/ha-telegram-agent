# Telegram Agent

Un agente de IA en Telegram que habla con tu Home Assistant: ejecuta órdenes, responde preguntas sobre
el estado y el historial de la casa, y crea, modifica o borra automatizaciones y scripts sin que tengas
que abrir el editor.

## Cómo funciona (y por qué funciona dentro y fuera de casa)

```
Tu móvil (wifi de casa o 4G) ──► servidores de Telegram ◄── long polling (saliente) ── App en la HA Green
                                                                                       │
                                                         Claude / LLM ◄────────────────┤
                                                                                       ▼
                                                                      API interna de Home Assistant
```

La app **inicia ella la conexión** hacia Telegram. No abres puertos, no necesitas Nabu Casa ni VPN,
y Home Assistant nunca queda expuesto a internet. Da igual si escribes desde casa o desde fuera.

## Instalación

### 1. Crea el bot de Telegram

1. En Telegram, abre **@BotFather** → `/newbot` → elige nombre y usuario. Copia el **token**.
2. En @BotFather: `/setjoingroups` → tu bot → **Disable** (que nadie pueda meterlo en grupos).
3. Usa un bot nuevo: si el token ya lo usa la integración Telegram de HA en modo polling, chocarán.

### 2. Elige el cerebro (LLM)

**Opción A — tu suscripción de Claude (recomendada).** En cualquier ordenador con Claude Code:

```
claude setup-token
```

Copia el token (`sk-ant-oat01-…`) en `claude_oauth_token`. El consumo sale de los límites de tu plan.

**Opción B — API key de Anthropic** (pago por uso): rellena `anthropic_api_key`.

**Opción C — OpenCode u otro proveedor compatible con OpenAI:** `llm_backend: openai`,
`openai_api_key` con tu clave y `model` con un modelo con buen *tool calling* de la lista de
https://opencode.ai/docs/zen (p. ej. `glm-5.3` o `kimi-k3`). Los modelos «free» de OpenCode solo
funcionan desde su propio cliente.
Con OpenCode también puedes usar modelos Claude: deja `llm_backend: claude`, pon tu clave de OpenCode
en `anthropic_api_key` y `https://opencode.ai/inference/anthropic` en `anthropic_base_url`.

### 3. Instala la app en Home Assistant

1. **Settings → Apps → Install app** (app store) → menú **⋮ → Repositories**.
2. Pega `https://github.com/isllabres/ha-telegram-agent` y pulsa **Add**.
3. Cierra el diálogo, busca **Telegram Agent** en la tienda e **Install**. La primera vez compila la imagen
   en la HA Green: tarda varios minutos y ocupa unos 600 MB (incluye Claude Code).

Las actualizaciones aparecen como **Update** en la propia app (si no, **⋮ → Check for updates** en la tienda).

### 4. Configura y arranca

1. Pestaña **Configuration**: rellena `telegram_token` y el token o la clave del LLM. Guarda.
2. **Start** y abre la pestaña **Log**.
3. Escribe cualquier cosa a tu bot. En el log verás:
   `Ignorado mensaje de usuario no autorizado: id=123456789`
4. Pon ese número en `allowed_user_ids` (varios separados por comas, p. ej. el tuyo y el de tu pareja) y **Restart**.
5. Manda `/start` al bot.

## Qué puedes pedirle

- «¿Qué luces hay encendidas?», «¿qué temperatura hace en el salón?», «¿cuánto ha producido hoy la solar?»
- «Apaga todo lo de la planta baja», «pon la luz de la cocina al 40 %»
- «Apaga el enchufe del aerotermo dentro de 2 horas» (acción diferida puntual)
- «Crea una automatización que encienda el aerotermo cuando haya más de 2 kW de excedente solar»
- «Crea un interruptor "Modo vigilancia" y una automatización que me avise si hay presencia mientras está activo»
- «Desactiva la automatización del riego esta semana», «enséñame la automatización del porche y cámbiale la hora»

`/reset` empieza una conversación nueva (también ocurre sola tras `session_idle_minutes` sin mensajes).

## Usar OpenRouter (cualquier modelo, incluidos los de pesos abiertos)

Con una sola clave de OpenRouter eliges el modelo que quieras y cambias cuando quieras.

1. Crea una cuenta en https://openrouter.ai, añade algo de saldo y genera una API key (`sk-or-…`).
2. En **Configuration**:
   - `llm_backend`: `openai`
   - `openai_base_url`: `https://openrouter.ai/api/v1`
   - `openai_api_key`: tu clave de OpenRouter
   - `model`: el id del modelo tal como aparece en OpenRouter, p. ej. `mistralai/voxtral-small-24b-2507`
   - `audio_input`: `auto` (ya es el valor por defecto)

   En modo YAML (⋮ → Edit in YAML) basta con esto; lo que no pongas toma su valor por defecto:

   ```yaml
   telegram_token: "123456:ABC…"
   allowed_user_ids: "123456789"
   llm_backend: openai
   openai_base_url: https://openrouter.ai/api/v1
   openai_api_key: "sk-or-…"
   model: mistralai/voxtral-small-24b-2507
   ```
3. **Save** y **Restart**, y mira el **Log**:
   - `Modelos de OpenRouter con audio + herramientas, de más barato a más caro: …` — catálogo en vivo
     de modelos que oyen y saben usar herramientas, con su precio por millón de tokens.
   - `Modelo … disponible. Notas de voz las transcribe el propio modelo` (el modelo oye) o `por transcripción`
     (no oye: la app transcribe con Whisper vía OpenRouter con tu misma clave, sin Groq).
   - Si el modelo no admite herramientas, el log lo marca como error: podría charlar pero no controlar la casa.

Para que el agente funcione, el modelo **tiene** que admitir herramientas (tool calling). Los modelos
pequeños suelen fallar más al crear automatizaciones: si ves YAML incorrecto, prueba uno mayor.

Privacidad: OpenRouter reparte las peticiones entre proveedores con políticas distintas. En la
configuración de privacidad de tu cuenta de OpenRouter puedes excluir a los que entrenan con tus datos.

## Usar Gemini (oye las notas de voz)

Gemini entiende audio: la nota de voz va al modelo, que la transcribe; la app te enseña «🎙️ lo que ha
entendido» y después el agente responde y actúa con ese texto. No hace falta Groq.

1. Crea una API key en Google AI Studio (https://aistudio.google.com → Get API key).
2. En **Configuration**:
   - `llm_backend`: `openai`
   - `openai_base_url`: `https://generativelanguage.googleapis.com/v1beta/openai`
   - `openai_api_key`: tu clave de Gemini
   - `model`: el Flash actual (p. ej. `gemini-3.8-flash`). Si no existe, el **Log** lo dice y lista los disponibles.
   - `audio_input`: `auto`
3. **Save** y **Restart**. En el Log: `Modelo … disponible. Notas de voz las transcribe el propio modelo`.

Privacidad: en el nivel gratuito de Gemini, Google puede usar lo que envías para mejorar sus productos;
con facturación activada (nivel de pago), no. Para volver a Claude: `llm_backend: claude` y
`model: claude-sonnet-5-5` (tu token de Claude sigue guardado).

## Notas de voz en Telegram

Manda una nota de voz al bot como a cualquier contacto: la transcribe, te enseña lo que ha entendido
(«🎙️ …») y la procesa como si la hubieras escrito. También vale un archivo de audio o un vídeo redondo.

Necesita un motor de transcripción. Hay dos opciones:

**A. Groq (recomendado en la HA Green; gratis).** Crea una cuenta en https://console.groq.com, genera una
API key y pégala en `stt_api_key`. Usa Whisper Large v3 Turbo: rápido y muy bueno en español. El audio
sale de casa hacia Groq. También sirve OpenAI cambiando `stt_api_base_url` a `https://api.openai.com/v1`
y `stt_model` a `gpt-4o-mini-transcribe`.

**B. El motor de voz de Home Assistant.** Deja `stt_api_key` vacío y la app usará tu entidad `stt.*`:
- Home Assistant Cloud (`stt.home_assistant_cloud`): buena calidad, requiere suscripción.
- Whisper local: el audio no sale de casa, pero en la HA Green es lento y menos preciso.
- Speech-to-Phrase no sirve: solo reconoce frases predefinidas, no peticiones libres.

En el **Log**, al arrancar, la línea `Notas de voz: …` indica qué motor se está usando.
Duración máxima por nota: `max_voice_seconds` (120 s por defecto).

## Hablarle con Siri (iPhone)

La app crea sola el script **`script.telegram_agent_ask`** («Telegram Agent · Siri»). Un Atajo de iOS lo
llama con la app de Home Assistant, espera la respuesta (máx. 20 s) y Siri la lee en voz alta. La
conversación es la misma que la del chat: lo verás en Telegram sin notificación.

Crea un atajo en **Atajos** llamado **Alfred** (o el nombre que quieras decirle a Siri) con estas acciones:

1. **Dictar texto** · Idioma: Español (España) · Dejar de escuchar: tras una pausa.
2. **Diccionario** · clave `text` → valor: la variable *Texto dictado*.
3. **Perform action** (Home Assistant) · Action: `script.telegram_agent_ask` · Data: la variable *Diccionario*.
4. **Render template** (Home Assistant) · Template: `{{ state_attr('sensor.telegram_agent_answer', 'answer') }}`
5. **Leer texto** (Speak Text) · la salida de *Render template*.

Uso: «Oye Siri, Alfred» → dices la orden → Siri responde. También puedes asignarlo al botón de Acción
(Ajustes → Botón de Acción → Atajo) o usarlo en CarPlay.

- Si la orden necesita confirmación, Siri dice «Necesito que lo confirmes en Telegram» y el botón ✅ te
  llega allí; el resultado final también.
- Si tarda más de 20 s, Siri dice «Sigo con ello» y la respuesta llega por Telegram. Con
  `model: claude-haiku-5-5` las respuestas son más rápidas.
- Fuera de casa funciona solo si la app de Home Assistant del iPhone llega a tu HA (Tailscale, Nabu Casa…).
  El chat de Telegram funciona siempre.
- Con varios usuarios autorizados, añade al diccionario la clave `user_id` con el ID de Telegram de cada uno.
- Cualquier usuario de Home Assistant que pueda ejecutar ese script habla con el agente en tu nombre.

## Avisos desde Home Assistant a Telegram

Cualquier automatización (creada por el bot o por ti en la UI) puede escribirte con esta acción:

```yaml
actions:
  - event: telegram_agent_notify
    event_data:
      title: "Puerta del jardín"
      message: "Sigue abierta ({{ states('sensor.temperatura_exterior') }} °C fuera)"  # admite plantillas
      # user_ids: [123456789]        # opcional; por defecto, todos los autorizados
      # camera_entity: camera.jardin # opcional; requiere allow_camera_snapshots
```

Para recibir avisos tienes que haber hablado antes con el bot (`/start`).

## Seguridad

- Solo responde a los `allowed_user_ids` y solo en chats privados. El resto se ignora y se registra en el log.
- `confirm_domains`: las acciones sobre esos dominios (cerraduras, alarma, cámaras, reinicios, actualizaciones…)
  muestran un botón ✅/❌ y se cancelan solas a los 3 minutos. También cuenta el dominio de las entidades: un
  `homeassistant.turn_off` sobre una cerradura pide confirmación.
- `confirm_config_changes`: antes de crear, modificar o borrar una automatización o un script ves el YAML exacto.
- `blocked_domains`: dominios prohibidos del todo.
- Al arrancar, la app descarta los mensajes acumulados mientras estaba parada: nunca ejecuta órdenes antiguas.
- Con el backend Claude, el agente no tiene shell, ficheros ni web: solo las herramientas de Home Assistant.
- Lo que el agente consulta (nombres y estados de entidades) se envía al proveedor del LLM. Las fotos de
  cámaras están desactivadas por defecto porque saldrían de tu red hacia Telegram.

## Problemas frecuentes

- **401/403 al crear automatizaciones o ayudantes**: crea un token en tu perfil (**Profile → Security →
  Long-lived access tokens**) y ponlo en `ha_token`.
- **No llegan los avisos**: manda `/start` al bot y revisa que tu id está en `allowed_user_ids`.
- **«No pude iniciar Claude»**: el token de `claude setup-token` ha caducado o es incorrecto; genera otro.
- **Acciones diferidas**: viven en memoria; si reinicias la app antes de su hora, se pierden. Para algo fijo, pide una automatización.
