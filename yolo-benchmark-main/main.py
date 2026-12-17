import os
import re
import csv
import json
import time
import queue
import shutil
import hashlib
import logging
import threading
import subprocess
import urllib.request
from datetime import datetime, timezone
from collections import deque

from comunicador.consumidorServer import MQTTEventConsumer
from comunicador.produtorServer import MQTTServerPublisher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("MainNode")

# ==========================================
# Configurações via Variáveis de Ambiente
# ==========================================
BROKER_HOST = os.getenv("MQTT_BROKER_HOST", "localhost")
BROKER_PORT = int(os.getenv("MQTT_BROKER_PORT", "1883"))
NODE_ID = os.getenv("NODE_ID", "node-01")
NODE_PASSWORD = os.getenv("MQTT_PASSWORD", "")

if not re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", NODE_ID):
    raise ValueError(
        f"NODE_ID inválido: '{NODE_ID}'. Deve seguir o padrão ^[a-z0-9][a-z0-9-]{{0,62}}$"
    )

# Tópicos oficiais
TOPIC_CMD_START = f"testbed/nodes/{NODE_ID}/commands/start"
TOPIC_CMD_CANCEL = f"testbed/nodes/{NODE_ID}/commands/cancel"
TOPIC_EVT_STARTED = f"testbed/nodes/{NODE_ID}/events/started"
TOPIC_EVT_FINISHED = f"testbed/nodes/{NODE_ID}/events/finished"
TOPIC_STATE = f"testbed/nodes/{NODE_ID}/state"

# Diretórios
DATASET_PATH = os.getenv("DATASET_PATH", "/home/pi/Testbed/data/dataset/")
MODELS_PATH = os.getenv("MODELS_PATH", "/home/pi/Testbed/data/models/")
OUTPUT_PATH = os.getenv("OUTPUT_PATH", "/home/pi/Testbed/data/output/")

STATE_INTERVAL_SEC = 10.0

state_lock = threading.Lock()
node_state = {"usable": True, "clean": True}

current_experiment_id = None
current_process: subprocess.Popen | None = None
cancel_event = threading.Event()
processed_experiments = deque(maxlen=100)


def now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ==========================================
# Publicação de Estado e Eventos
# ==========================================

def publish_state(publisher: MQTTServerPublisher):
    with state_lock:
        payload = json.dumps({
            "usable": node_state["usable"],
            "clean": node_state["clean"],
        })
    publisher.publish(TOPIC_STATE, payload, qos=1, retain=True)


def set_node_state(publisher: MQTTServerPublisher, usable: bool | None = None, clean: bool | None = None):
    with state_lock:
        if usable is not None:
            node_state["usable"] = usable
        if clean is not None:
            node_state["clean"] = clean
    publish_state(publisher)


def state_heartbeat_loop(publisher: MQTTServerPublisher, stop_event: threading.Event):
    while not stop_event.is_set():
        publish_state(publisher)
        stop_event.wait(STATE_INTERVAL_SEC)


def send_started_event(publisher: MQTTServerPublisher, experiment_id: str):
    payload = json.dumps({"experiment_id": experiment_id})
    publisher.publish(TOPIC_EVT_STARTED, payload, qos=1)


def send_finished_event(
    publisher: MQTTServerPublisher,
    experiment_id: str,
    result: str,
    failure_text: str | None = None,
    metrics: dict | None = None,
):
    body = {
        "experiment_id": experiment_id,
        "reported_at": now_rfc3339(),
        "result": result,
    }
    if failure_text:
        body["failure_text"] = failure_text
    if metrics is not None:
        body["metrics"] = metrics

    publisher.publish(TOPIC_EVT_FINISHED, json.dumps(body), qos=1)


# ==========================================
# Download e Verificação do Modelo
# ==========================================

def compute_sha256(file_path: str) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def download_and_verify_model(model_url: str, expected_sha256: str, dest_path: str, max_retries: int = 3):
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    part_path = f"{dest_path}.part"

    for attempt in range(1, max_retries + 1):
        if cancel_event.is_set():
            raise InterruptedError("Download cancelado antes de concluir.")

        downloaded = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        headers = {"Range": f"bytes={downloaded}-"} if downloaded > 0 else {}
        req = urllib.request.Request(model_url, headers=headers)

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                mode = "ab" if resp.status == 206 else "wb"
                with open(part_path, mode) as out:
                    while True:
                        if cancel_event.is_set():
                            raise InterruptedError("Download cancelado pelo usuário.")
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)

            actual_sha256 = compute_sha256(part_path)
            if actual_sha256.lower() != expected_sha256.lower():
                os.remove(part_path)
                raise ValueError(
                    f"SHA-256 divergente (esperado: {expected_sha256}, obtido: {actual_sha256})"
                )

            os.replace(part_path, dest_path)
            logger.info(f"Modelo baixado e verificado em '{dest_path}'.")
            return

        except InterruptedError:
            raise
        except Exception as e:
            logger.warning(f"Tentativa {attempt}/{max_retries} falhou: {e}")
            if attempt == max_retries:
                raise
            time.sleep(2 * attempt)


# ==========================================
# Métricas e Limpeza
# ==========================================

def collect_metrics(output_dir: str) -> dict:
    metrics = {}
    for name in ("performance", "consumption"):
        csv_path = os.path.join(output_dir, f"{name}.csv")
        if os.path.exists(csv_path):
            try:
                with open(csv_path, mode="r", encoding="utf-8") as f:
                    rows = list(csv.DictReader(f))
                    if rows:
                        metrics[name] = rows
            except Exception as e:
                logger.warning(f"Falha ao ler '{csv_path}': {e}")
    return metrics


def cleanup_experiment_files(experiment_id: str, output_dir: str, model_path: str | None = None):
    try:
        if os.path.exists(output_dir):
            shutil.rmtree(output_dir)
        if model_path and os.path.exists(model_path):
            os.remove(model_path)
        logger.info(f"Limpeza concluída para '{experiment_id}'.")
    except Exception as e:
        logger.error(f"Erro durante limpeza de '{experiment_id}': {e}")


# ==========================================
# Execução do Experimento
# ==========================================

def run_experiment_worker(publisher: MQTTServerPublisher, payload: dict):
    global current_experiment_id, current_process

    experiment_id = payload["experiment_id"]
    parameters = payload.get("parameters") or {}
    model_url = payload.get("model_url")
    model_sha256 = payload.get("model_sha256")

    language = parameters.get("language", "python")
    architecture = parameters.get("architecture", "model")
    quant = parameters.get("quant", "fp32")
    fmt = parameters.get("format", "onnx")
    dataset_name = parameters.get("dataset_name", "default")

    model_path = os.path.join(MODELS_PATH, experiment_id, f"{architecture}_{quant}.{fmt}")
    data_path = os.path.join(DATASET_PATH, dataset_name)
    output_dir = os.path.join(OUTPUT_PATH, experiment_id)
    os.makedirs(output_dir, exist_ok=True)

    result = "failure"
    failure_text = None
    metrics = None

    try:
        set_node_state(publisher, clean=False)

        if model_url and model_sha256:
            download_and_verify_model(model_url, model_sha256, model_path)
        else:
            model_path = os.path.join(MODELS_PATH, fmt, f"{architecture}_{quant}.{fmt}")
            if not os.path.exists(model_path):
                raise FileNotFoundError(f"Modelo não encontrado em '{model_path}' e model_url ausente.")

        if cancel_event.is_set():
            raise InterruptedError("Experimento cancelado antes do início.")

        send_started_event(publisher, experiment_id)

        cmd = [
            "python3", "src/InferenceBenckmark/main.py",
            "--images_folder", data_path,
            "--model_path", model_path,
            "--output_path", output_dir,
            "--language", language,
        ]
        logger.info(f"Iniciando subprocesso: {' '.join(cmd)}")
        current_process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _, stderr = current_process.communicate()
        rc = current_process.returncode

        if cancel_event.is_set():
            result = "failure"
            failure_text = "Experimento cancelado."
        elif rc == 0:
            result = "success"
            metrics = collect_metrics(output_dir)
        else:
            result = "failure"
            failure_text = stderr.strip() or f"Benchmark encerrou com código {rc}"

    except InterruptedError as e:
        result = "failure"
        failure_text = str(e)
        logger.warning(f"Experimento '{experiment_id}' cancelado: {e}")

    except Exception as e:
        result = "failure"
        failure_text = str(e)
        logger.error(f"Erro no experimento '{experiment_id}': {e}")

    finally:
        send_finished_event(publisher, experiment_id, result, failure_text, metrics)

        downloaded_model = model_path if (model_url and model_sha256) else None
        cleanup_experiment_files(experiment_id, output_dir, downloaded_model)

        with state_lock:
            current_experiment_id = None
            current_process = None
            cancel_event.clear()
            processed_experiments.append(experiment_id)

        set_node_state(publisher, clean=True)


# ==========================================
# Loop Principal
# ==========================================

def main():
    global current_experiment_id

    consumer = MQTTEventConsumer(
        broker_host=BROKER_HOST,
        broker_port=BROKER_PORT,
        client_id=f"{NODE_ID}_consumer",
        username=NODE_ID,
        password=NODE_PASSWORD,
        clean_session=False,
    )
    publisher = MQTTServerPublisher(
        broker_host=BROKER_HOST,
        broker_port=BROKER_PORT,
        client_id=f"{NODE_ID}_publisher",
        username=NODE_ID,
        password=NODE_PASSWORD,
        clean_session=False,
    )

    stop_heartbeat = threading.Event()
    heartbeat_thread = None

    try:
        consumer.subscribe_topic(TOPIC_CMD_START)
        consumer.subscribe_topic(TOPIC_CMD_CANCEL)
        consumer.connect()
        publisher.connect()

        heartbeat_thread = threading.Thread(
            target=state_heartbeat_loop, args=(publisher, stop_heartbeat), daemon=True
        )
        heartbeat_thread.start()

        logger.info(
            f"Nó [{NODE_ID}] pronto. Aguardando em '{TOPIC_CMD_START}' e '{TOPIC_CMD_CANCEL}'..."
        )

        while True:
            try:
                event = consumer.message_queue.get(timeout=1.0)
            except queue.Empty:
                continue

            topic = event.get("topic", "")
            payload_str = event["payload_str"].strip()
            logger.info(f"Mensagem recebida em '{topic}': {payload_str}")

            try:
                data = json.loads(payload_str)
            except json.JSONDecodeError:
                logger.error("Payload inválido (não é JSON). Ignorando.")
                continue

            experiment_id = data.get("experiment_id")
            if not experiment_id:
                logger.error("Mensagem sem 'experiment_id'. Ignorando.")
                continue

            if topic == TOPIC_CMD_START:
                with state_lock:
                    if experiment_id == current_experiment_id or experiment_id in processed_experiments:
                        logger.info(f"Comando start repetido para '{experiment_id}'. Ignorando.")
                        continue
                    if current_experiment_id is not None:
                        logger.warning(f"Nó ocupado com '{current_experiment_id}'. Rejeitando '{experiment_id}'.")
                        send_finished_event(
                            publisher, experiment_id, "failure", "Node busy with another experiment"
                        )
                        continue
                    current_experiment_id = experiment_id
                    cancel_event.clear()

                threading.Thread(
                    target=run_experiment_worker, args=(publisher, data), daemon=True
                ).start()

            elif topic == TOPIC_CMD_CANCEL:
                with state_lock:
                    if experiment_id != current_experiment_id:
                        logger.info(f"Cancelamento para '{experiment_id}', mas não está em execução.")
                        continue
                    cancel_event.set()
                    proc = current_process

                if proc and proc.poll() is None:
                    logger.info(f"Encerrando subprocesso de '{experiment_id}'...")
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()

    except KeyboardInterrupt:
        logger.info("Encerrando aplicação via teclado (Ctrl+C)...")

    finally:
        stop_heartbeat.set()
        if heartbeat_thread:
            heartbeat_thread.join(timeout=2)
        consumer.disconnect()
        publisher.disconnect()


if __name__ == "__main__":
    main()
