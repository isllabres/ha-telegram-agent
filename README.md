# ha-telegram-agent

Agente de IA en Telegram para Home Assistant, empaquetado como **app de Home Assistant** (antes «add-on»)
para la HA Green, o como contenedor Docker independiente.

- Control y consultas en lenguaje natural (estados, historial, plantillas Jinja).
- Crea, modifica y borra **automatizaciones y scripts** vía la API de configuración de HA (con vista previa YAML y ✅).
- Crea ayudantes (`input_boolean`, `input_number`, `timer`…), programa acciones diferidas.
- Avisos de HA → Telegram con un evento (`telegram_agent_notify`), usable desde cualquier automatización.
- Confirmación con botones para dominios sensibles; lista de bloqueo; lista blanca de usuarios.
- Funciona dentro y fuera de casa sin abrir puertos (long polling saliente).

## Instalación

En Home Assistant: **Settings → Apps → Install app → ⋮ → Repositories**, añade `https://github.com/isllabres/ha-telegram-agent`
e instala **Telegram Agent**. Guía completa de configuración y uso: [`telegram_agent/DOCS.md`](telegram_agent/DOCS.md).

## Arquitectura

```
telegram_agent/                 ← la app (contexto de build de Docker)
  config.yaml, Dockerfile, DOCS.md, translations/
  ha_agent/
    __main__.py                 arranque y ciclo de vida
    config.py                   /data/options.json o variables de entorno
    ha_client.py                REST + WebSocket de HA (reconexión, eventos, comandos)
    tools.py                    herramientas de HA + confirmaciones + bloqueo por dominio
    stt.py / voice.py           notas de voz (transcripción) y puente con Siri
    prompts.py                  prompt de sistema con contexto vivo (áreas, zona horaria)
    telegram_bot.py             auth, conversación, botones ✅/❌, avisos
    backends/
      claude_sdk.py             Claude Agent SDK: herramientas como MCP in-process, sin Bash/ficheros/web
      openai_compat.py          bucle propio para APIs Chat Completions
tests/                          HA, Telegram, OpenAI, OpenRouter, Gemini y Anthropic falsos + pruebas end-to-end
standalone/                     docker compose para ejecutarlo fuera de HA OS
```

Decisiones clave:

- **Confirmación dentro de la herramienta**, no en el LLM: el modelo no puede «olvidarse» de pedirla y
  funciona igual con cualquier backend.
- **Una tarea asyncio por chat** es la dueña del proceso de Claude Code (el SDK no admite compartir un
  cliente entre tareas); los mensajes llegan por cola.
- **Acceso a HA por el proxy del Supervisor** (`homeassistant_api: true`), sin tokens que gestionar;
  `ha_token` queda como alternativa.

## Ejecutar fuera de Home Assistant OS

```bash
cd standalone
cp .env.example .env   # rellena HA_URL, HA_TOKEN, TELEGRAM_TOKEN…
docker compose up -d --build
```

## Pruebas

```bash
pip install -r telegram_agent/requirements.txt
python tests/run_tests.py            # herramientas, avisos, confirmaciones y backend OpenAI
python tests/run_tests.py --claude   # además, el CLI real de Claude Code contra una API Anthropic falsa
```
