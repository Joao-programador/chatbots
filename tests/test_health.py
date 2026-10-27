"""Automated tests for the health check, home dashboard, and web chat endpoints."""

from fastapi.testclient import TestClient

from app.config import settings
from app.db.database import init_db
from app.main import app

init_db()
client = TestClient(app)


def test_health_check_endpoint():
    """Test that the /health endpoint returns 200 and expected payload."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["app"] == "clinic-whatsapp-bot"
    assert data["version"] == "0.1.0"
    assert data["environment"] == settings.environment
    assert data["active_client"] == settings.active_client
    assert data["llm_provider"] == settings.llm_provider


def test_home_page_endpoint():
    """Test that the home page returns 200 and renders the HTML dashboard."""
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Chatbot Clínicas IA" in response.text
    assert "Servidor Ativo" in response.text


def test_web_chat_endpoint():
    """Test sending a message to the web chat endpoint."""
    import uuid

    session_id = f"test_web_{uuid.uuid4().hex[:8]}"
    response = client.post("/chat", data={"message": "parar", "session_id": session_id})
    assert response.status_code == 200
    assert "Atendimento encerrado a seu pedido" in response.text


def test_web_chat_from_me_and_reactivate():
    """Test sending staff message with from_me=true and reactivating via #reativar."""
    import uuid

    session_id = f"test_fromme_{uuid.uuid4().hex[:8]}"
    # 1. Staff intervenes from clinic WhatsApp
    res1 = client.post(
        "/chat",
        data={
            "message": "Olá, sou a recepcionista da clínica!",
            "session_id": session_id,
            "from_me": "true",
        },
    )
    assert res1.status_code == 200
    assert "Recepcionista da Clínica" in res1.text
    assert "Robô Pausado" in res1.text

    # 2. Staff reactivates
    res2 = client.post(
        "/chat",
        data={
            "message": "#reativar",
            "session_id": session_id,
            "from_me": "true",
        },
    )
    assert res2.status_code == 200
    assert "Robô Reativado com Sucesso" in res2.text


def test_web_chat_reset_endpoint():
    """Test resetting the web chat endpoint."""
    import uuid

    session_id = f"test_web_{uuid.uuid4().hex[:8]}"
    client.post("/chat", data={"message": "parar", "session_id": session_id})
    response = client.post("/chat/reset", data={"session_id": session_id})
    assert response.status_code == 200
    assert "Conversa reiniciada" in response.text


def test_active_client_yaml_exists():
    """Test that the active client YAML file defined in settings actually exists."""
    assert settings.client_yaml_path.exists(), f"Client YAML not found at {settings.client_yaml_path}"


def test_init_evolution_schema_endpoint():
    """Test that the /admin/init-evolution-schema endpoint executes and returns 200."""
    response = client.get("/admin/init-evolution-schema")
    assert response.status_code == 200
    assert response.json()["status"] == "success"

