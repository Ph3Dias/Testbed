# Disparidades na comunicação MQTT: back-end × software do dispositivo

## Resumo

Hoje os dois lados não conseguem trocar mensagens. O dispositivo se conecta sem usuário nem senha e usa um tópico de comandos e um tópico de resposta que o back-end não usa. As mensagens vêm em outro formato, e o estado do nó não é publicado. Mesmo com a conexão corrigida, o nó nunca ficaria disponível no back-end, porque falta o estado periódico. Assim, toda submissão receberia `409 node_unavailable`.

O contrato do back-end é provisório (P5, Q03): os nomes de tópicos e de campos podem seguir os do dispositivo, mudando só o adaptador MQTT. Mas parte das diferenças não é só de nome: faltam ao dispositivo funções de que as regras do back-end dependem. Cada item diz de que tipo é:

- **Formato**: dá para resolver no adaptador do back-end, se for o caso de seguir o dispositivo.
- **Falta no dispositivo**: o dispositivo precisa ganhar a função, porque o back-end não tem como compensar.
- **Combinar**: decisão entre os dois lados.

## 1. Conexão e identidade

| Assunto | Back-end espera | Dispositivo faz | Tipo |
|---|---|---|---|
| Autenticação | Usuário = nome do nó; senha gerada por `POST /api/v1/nodes/{id}/device-password`; acesso anônimo recusado | Conecta sem usuário nem senha (não chama `username_pw_set`) | Falta no dispositivo |
| Nome do nó | `^[a-z0-9][a-z0-9-]{0,62}$`, por exemplo `tvbox-07` | `NODE_ID = "node_01"` fixo no código (`main.py:20`); o cadastro não aceita `_` | Falta no dispositivo |
| Broker | Broker do laboratório, porta 1883 | `BROKER_HOST = "localhost"` fixo no código | Falta no dispositivo |
| Sessão | Comandos com QoS 1. Um cancelamento pode ser publicado com o dispositivo fora do ar (prazo de início, reenvio depois de um reinício do back-end) | Sessão limpa, o padrão do Paho Python: um comando publicado enquanto o dispositivo estava desconectado se perde | Combinar (recomendado: `clean_session=False` com identificador fixo) |

As duas conexões do dispositivo (`node_01_consumer` e `node_01_publisher`) não são problema: o ACL do broker é por usuário (`%u`), não por identificador de cliente.

## 2. Tópicos

| Mensagem | Back-end | Dispositivo |
|---|---|---|
| Início | publica em `testbed/nodes/{node}/commands/start` | assina só `testbed/nodes/{node}/commands`, sem subnível, e por isso não recebe `.../commands/start` nem `.../commands/cancel` |
| Cancelamento | publica em `testbed/nodes/{node}/commands/cancel` | não existe |
| Confirmação de início | assina `testbed/nodes/+/events/started` | publica `received` em `testbed/nodes/{node}/ack` |
| Fim | assina `testbed/nodes/+/events/finished` | publica `Finished` ou `error` em `testbed/nodes/{node}/ack` |
| Estado do nó | assina `testbed/nodes/+/state` (retido, a cada 10 s) | não existe |

O papel `node` do broker só deixa o dispositivo publicar em `.../state` e `.../events/#`. Uma publicação em `.../ack` é recusada em silêncio: o Mosquitto responde PUBACK e descarta a mensagem. Além disso, o back-end nem assina esse tópico. Tipo: **formato**, menos o estado e o cancelamento, que **faltam no dispositivo**.

O próprio repositório não é coerente: o `comunicador/produtorServer.py`, pensado para o lado do servidor, publica em `testbed/nodes/{node}/command` (singular), mas o `main.py` assina `.../commands`.

## 3. Mensagens

### 3.1 Comando de início (back-end → dispositivo)

O back-end envia:

```json
{
  "experiment_id": "3f0c9a52-7b1e-4c8a-9d21-5e6f7a8b9c0d",
  "parameters": { "batch_size": 8 },
  "model_url": "https://.../api/v1/downloads/models/3f0c...?node=tvbox-07&signature=...",
  "model_sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
}
```

O dispositivo espera:

```json
{
  "command": "start_benchmark",
  "parameters": {
    "test_id": "exp_001", "half_cores": false, "language": "python",
    "architecture": "resnet50", "quant": "fp32", "format": "onnx",
    "dataset_name": "imagenet_sample"
  }
}
```

- **Qual comando é.** O back-end separa início e cancelamento pelo tópico; o dispositivo, pelo campo `command`. Sem `command`, o dispositivo trata o início como comando desconhecido. *Formato.*
- **Modelo.** O back-end manda o endereço assinado e o SHA-256 do arquivo enviado pelo pesquisador. O dispositivo ignora os dois e usa um modelo que já está no disco, em `MODELS_PATH/<format>/<architecture>_<quant>.<format>`. Não há download por HTTPS nem conferência do SHA-256. O `scripts/scriptsDownload.py` tem uma função de download, mas ela não está ligada ao fluxo e não faz a conferência, a retomada com `Range` nem uma nova tentativa. *Falta no dispositivo.*
- **Identificação.** O back-end identifica o experimento por `experiment_id` (UUID); o dispositivo usa `test_id`, um texto livre dentro de `parameters`. Sem o `experiment_id` nas respostas, o back-end não tem como saber a que experimento elas se referem. *Falta no dispositivo.*
- **Parâmetros.** O back-end repassa os parâmetros do pesquisador sem interpretá-los, e eles podem ser `{}`. O dispositivo exige sete chaves e falha com `KeyError` se faltar uma. *Combinar:* ou essas chaves passam a fazer parte do que o pesquisador submete, ou o dispositivo assume valores padrão.
- **Dataset.** O dispositivo precisa de `dataset_name`, uma pasta que já está no disco; o back-end não trata de datasets. *Combinar.*

### 3.2 Cancelamento (back-end → dispositivo)

O back-end manda `{"experiment_id": "<uuid>"}` em `.../commands/cancel` em três casos: quando o usuário ou o administrador cancela, quando vence o prazo de início e depois de um reinício do back-end. O dispositivo não tem comando para parar uma execução. Além disso, `start_benchmark` roda com `os.system`, que bloqueia o laço de mensagens até o benchmark acabar, então nenhum comando é lido durante a execução. *Falta no dispositivo.*

O `delete_test` do dispositivo apaga as pastas do dataset e da saída, e não corresponde a nada no back-end. No back-end, a restauração é responsabilidade do próprio dispositivo, que a informa pelo campo `clean` do estado (seção 3.4).

### 3.3 Confirmação de início (dispositivo → back-end)

| | Back-end espera | Dispositivo faz |
|---|---|---|
| Tópico | `.../events/started` | `.../ack` |
| Corpo | `{"experiment_id": "<uuid>"}` | `{"node_id", "test_id", "command": "received", "status", "details", "timestamp"}` |
| Momento | Depois de baixar e conferir o modelo, ao começar a rodar, dentro do `START_TIMEOUT` | Logo ao receber o comando, antes de qualquer verificação |

Sem um `experiment_id` válido, o back-end descarta a mensagem. Sem a confirmação no prazo, o experimento falha por `start_timeout` e o back-end manda o cancelamento. *Formato* (tópico e corpo) e *falta no dispositivo* (o momento, que depende do download).

### 3.4 Estado do nó (dispositivo → back-end)

O back-end espera `{"usable": true, "clean": true}` em `.../state`, **retido**, a cada 10 s. É esse estado que torna o nó acessível (sem estado novo por 30 s, o nó fica inacessível) e informa se ele está utilizável e limpo. Um nó só aceita submissão com as três condições. O dispositivo não publica estado nenhum.

**Este é o bloqueio principal:** sem o estado, o nó nunca fica disponível. *Falta no dispositivo.*

Junto vem o significado de "limpo": do recebimento do comando de início até o fim da restauração, o dispositivo informa `clean: false`. O dispositivo não tem uma restauração própria, só o `delete_test`, que é disparado de fora.

### 3.5 Fim (dispositivo → back-end)

| Campo | Back-end espera (`.../events/finished`) | Dispositivo manda (`.../ack`) |
|---|---|---|
| Identificação | `experiment_id` (UUID) | `test_id` (texto) |
| Momento | `reported_at` em RFC 3339, como `2026-11-18T14:03:00Z` | `timestamp` em segundos desde 1970, como `1795520000.0` |
| Resultado | `result`: `"success"` ou `"failure"` | `command`: `"Finished"` ou `"error"`, com `status`/`details` em booleano, texto ou nulo |
| Texto da falha | `failure_text`, opcional | `details`, com a mensagem da exceção |
| Métricas | `metrics`, objeto JSON, opcional | Não manda. Grava `performance.csv` e `consumption.csv` em `OUTPUT_PATH/<test_id>`, no próprio dispositivo |

O momento, o resultado e o texto da falha são *formato*. As métricas e o `experiment_id` *faltam no dispositivo*: sem métricas na mensagem, o pesquisador não recebe resultado nenhum.

### 3.6 Comando repetido

Com QoS 1, o mesmo comando pode chegar duas vezes, e o contrato pede que o dispositivo ignore um início repetido para o mesmo experimento. O dispositivo roda o benchmark de novo. *Falta no dispositivo.*

## 4. Defeitos do dispositivo que param a comunicação antes do back-end

Não dependem do back-end, mas impedem que qualquer mensagem chegue a ele:

1. `send_ack(publisher, command_name, "received")` (`main.py:167`) passa três argumentos para uma função que exige quatro (`main.py:101`), e a chamada fica fora do `try` que trata erros. O primeiro comando recebido derruba o programa com `TypeError`. O exemplo de resposta do README, com `"test_id": "start_benchmark"` e `"command": "Finished"`, mostra os argumentos trocados.
2. `start_benchmark` monta os caminhos com `${data_path}` e `${model_path}` (`main.py:50-51`), que no shell viram `$/home/...`. E como `os.system` não lança exceção quando o comando falha, o resultado é sempre `True`: toda execução sairia como sucesso.
3. `src/InferenceBenckmark/main.py` exige `output_path`, mas o próprio `__main__` não o passa, então a execução chamada pelo `main.py` termina em `TypeError`.
4. Numa placa que não seja Raspberry Pi 5 (o caso das TV boxes), o benchmark pede a corrente mínima e a máxima por `input()` (`src/InferenceBenckmark/main.py:71-72`). Sem terminal, a execução fica parada.
5. `delete_test_instance(test_id)` (`main.py:178`) é chamada sem o `dataset_name`, que a função exige.

O motor de inferência e o monitor do benchmark conversam por MQTT em `localhost:1883` (`inferenceEngine/status` e `inferenceEngine/data`), sem autenticação. Isso exige um Mosquitto local no dispositivo, separado do broker do laboratório. Se esses módulos fossem apontados para o broker do laboratório, seriam recusados: não têm senha, e esses tópicos não estão entre os permitidos ao nó.

## 5. O que alinhar, por ordem de impacto

1. Publicar o estado em `.../state` (`usable` e `clean`, retido, a cada 10 s). Sem isso, nada funciona.
2. Tornar configuráveis o endereço do broker, o nome do nó (no formato do cadastro) e a senha gerada pela API.
3. Usar o `experiment_id` como identificação em todas as mensagens.
4. Baixar o modelo do `model_url`, conferir o `model_sha256` e só então confirmar o início.
5. Mandar as métricas na mensagem de fim.
6. Aceitar o cancelamento durante a execução, rodando o benchmark sem bloquear o laço de mensagens.
7. Decidir quem se adapta nos tópicos e nomes de campos. O contrato prevê que o back-end se adapte ao dispositivo (P5), mas o dispositivo ainda não tem um formato estável: o repositório usa ao mesmo tempo `command` e `commands`, e a cópia antiga usa `comando` e `parametros`.

