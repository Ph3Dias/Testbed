import logging
import paho.mqtt.client as mqtt

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("MQTTServerPublisher")


class MQTTServerPublisher:
    """
    Classe responsável por gerenciar a conexão com o broker MQTT
    e publicar mensagens (estado e eventos) para os tópicos do testbed.
    """
    def __init__(
        self,
        broker_host: str,
        broker_port: int = 1883,
        client_id: str = "web_server_publisher",
        keepalive: int = 60,
        username: str | None = None,
        password: str | None = None,
        clean_session: bool = False,
    ):
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.keepalive = keepalive

        self.client = mqtt.Client(
            client_id=client_id,
            clean_session=clean_session,
            protocol=mqtt.MQTTv311,
        )

        if username is not None:
            self.client.username_pw_set(username=username, password=password)

        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_publish = self._on_publish

        self._is_connected = False

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self._is_connected = True
            logger.info(f"Publisher conectado com sucesso ao broker MQTT em {self.broker_host}:{self.broker_port}")
        else:
            self._is_connected = False
            logger.error(f"Falha na conexão do Publisher. Código de retorno: {rc}")

    def _on_disconnect(self, client, userdata, rc):
        self._is_connected = False
        if rc != 0:
            logger.warning(f"Conexão perdida inesperadamente no Publisher (rc: {rc}). Tentando reconectar...")
        else:
            logger.info("Publisher desconectado do broker MQTT de forma limpa.")

    def _on_publish(self, client, userdata, mid):
        logger.debug(f"Mensagem (MID: {mid}) publicada com sucesso.")

    def connect(self):
        try:
            logger.info(f"Conectando Publisher ao broker MQTT {self.broker_host}:{self.broker_port}...")
            self.client.connect(self.broker_host, self.broker_port, self.keepalive)
            self.client.loop_start()
        except Exception as e:
            logger.error(f"Erro ao tentar conectar Publisher ao broker MQTT: {e}")
            raise

    def disconnect(self):
        logger.info("Encerrando conexão do Publisher com o broker MQTT...")
        self.client.loop_stop()
        self.client.disconnect()
        self._is_connected = False

    def publish(self, topic: str, payload: str, qos: int = 1, retain: bool = False) -> bool:
        """Publica uma mensagem em um tópico específico."""
        if not self._is_connected:
            logger.error(f"Falha ao publicar em '{topic}': Cliente não está conectado ao broker MQTT.")
            return False

        try:
            result = self.client.publish(topic, payload, qos=qos, retain=retain)
            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                logger.info(f"Mensagem enviada para '{topic}' (retain={retain}): {payload}")
                return True
            else:
                logger.error(f"Erro ao enfileirar mensagem para '{topic}'. Código: {result.rc}")
                return False
        except Exception as e:
            logger.error(f"Exceção ao publicar em '{topic}': {e}")
            return False

    def publish_to_node(self, node_id: str, payload: str, qos: int = 1, retain: bool = False) -> bool:
        """Mantido por compatibilidade, agora usando o tópico oficial de início."""
        topic = f"testbed/nodes/{node_id}/commands/start"
        return self.publish(topic, payload, qos=qos, retain=retain)
