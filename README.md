# amusevrAgentAPI

API em FastAPI para processamento de comandos de voz, atualização de XML MultiSEL, síntese de fala e integração com o SensorySynch360 para sugestão de efeitos.

## Requisitos

- Python 3.12+
- Dependências em `requirements.txt`
- Ollama, modelos Whisper/Kokoro e serviço SensorySynch360 acessível

## Instalação

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Configuração

Crie/ajuste o arquivo `config/.env` com as variáveis necessárias:

```env
# Ollama / agente
OLLAMA_API_URL=http://localhost
OLLAMA_PORT=11434

# Voz / TTS
VOICE=pf_dora

# Servidor
SERVER_ADDRESS=0.0.0.0
SERVER_PORT=8000

# Whisper (transcrição)
OFFLOAD_LEVEL=0
WHISPER_MODEL=base
WHISPER_PRECISION=float16

# SensorySynch360
SENSORYSYNCH_API_URL=127.0.0.1
SENSORYSYNCH_API_PORT=8007
SENSORYSYNCH_VIDEO_DIR=/caminho/para/SensorySynch360-open/app/editor/media
```

> Ajuste os valores conforme o seu ambiente.

## Execução

```bash
source venv/bin/activate
python main.py
```

A API sobe por padrão em `http://0.0.0.0:8000`.

## Endpoints

| Método | Rota | Descrição |
| --- | --- | --- |
| `POST` | `/update-xml` | Atualiza/injeta dados em uma cena do XML (`xml_data`, `new_data`, `scene_id`). |
| `POST` | `/transcribe-audio` | Transcreve um arquivo de áudio (multipart `file`). |
| `POST` | `/process-command` | Transcreve áudio, processa comando com o agente e atualiza o XML (multipart: `scene_id`, `xml_data`, `file`). |
| `GET` | `/to-speech` | Converte texto em áudio WAV (`text`, `voice`). |
| `GET` | `/videos` | Lista os vídeos 360 já presentes no servidor (`SENSORYSYNCH_VIDEO_DIR`). |
| `POST` | `/analyze` | Dispara a análise (`video_name` ou `video` em base64, `modules`) e devolve o `job_uid` na hora. |
| `GET` | `/analyze/{job_uid}/status` | Progresso de cada módulo (`finished`, `error`, lista `modules`). |
| `GET` | `/analyze/{job_uid}/labels` | Labels únicos por módulo, com contagem e segundos em que aparecem (`include_images=true` para miniaturas). `409` se ainda estiver rodando. |
| `POST` | `/analyze/{job_uid}/effects` | Recebe as associações label → efeito, chama `/api/labels_2_sensory_effects` e devolve o MultiSEL. |
| `POST` | `/suggest-effects` | Fluxo antigo em uma chamada: envia o vídeo, espera os módulos e converte sem associação label → efeito. |
| `GET` | `/get-modules-status` | Status bruto de um job do SensorySynch360 (`job_uid`). |

### Fluxo de autoria semiautomática

Replica as etapas do editor web do SensorySynch360:

1. `GET /videos` → o usuário escolhe o vídeo.
2. `POST /analyze` com `{"video_name": "testes/pizza.mp4", "modules": ["sunLocalization", "sceneUnderstanding"]}`.
3. `GET /analyze/{job_uid}/status` a cada poucos segundos até `finished: true`.
4. `GET /analyze/{job_uid}/labels` → lista de labels por módulo, mais os efeitos (`effects`) e presets (`presets`) aceitos.
5. `POST /analyze/{job_uid}/effects`:

```json
{
  "associations": [
    {"module": "sunLocalization", "label": "sun", "effect": "Heat", "intensity": 70, "propagation": 2},
    {"module": "sceneUnderstanding", "label": "pizza", "effect": "Aroma", "intensity": 40, "opts": {"aromaType": "pizza"}},
    {"module": "effectLocalization", "label": "Woman", "effect": "Light", "intensity": 30, "opts": {"lightColor": "#ff0000"}}
  ],
  "preset": "base",
  "scene_id": "scene 1"
}
```

Resposta:
- `effects`: timeline do SensorySynch360.
- `amusevr_effects`: efeitos no formato do AMUSEVR (`type` = `SEHEAT`/`SESCENT`/..., `start` e `duration` em segundos inteiros, `x`/`y`/`z`, `intensity` de 0 a 1, `module` e `label` de origem). É o que o painel do Unity insere na cena.
- `xml_data`: MultiSEL compatível com o `MultiSel.importProject()` do AMUSEVR (duração e delay inteiros, `ScentType` com o atributo `value`).
- `warnings`.

- Efeitos aceitos: `Heat`, `Cold`, `Wind`, `Aroma`, `Light`, `Vibration`. `Aroma` vira `ScentType`.
- `Cold` não existe no AMUSEVR: é omitido do XML e aparece em `warnings`. Ele ainda influencia o preset `reduce_heat_by_cold`.
- Labels sem posição (ex.: `sceneUnderstanding`) viram efeitos ambiente em `x=y=z=0`, com `<property name="ambient" value="true"/>`.
- `opts.aromaType` vira o atributo `value` do `ScentType` (use um aroma do AMUSEVR: `Sea Breeze`, `Monoi de Tahiti`, `Amber Marine`, `Sweet Sand`). `opts.lightColor` vira a propriedade `color`.
- Presets: `base`, `remove_aroma_if_wind_direction`, `reduce_heat_by_cold`, `apply_average_intensity`.
- O nome do vídeo de cada job fica em memória: se a API reiniciar, passe `video_src` no `/effects`.

### Exemplo: `/suggest-effects`

```json
{
  "modules": ["sunLocalization"],
  "video": "data:video/mp4;base64,AAAA..."
}
```

- Enviar como `POST` com `Content-Type: application/json`.
- `video`: string base64 (com ou sem prefixo `data:<mime>;base64,`), sem caracteres de controle não escapados.
- Campos opcionais: `user_id`, `mime_type`, `modules`.