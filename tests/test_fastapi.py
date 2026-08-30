from fastapi.testclient import TestClient
from app.main import app
import os

os.environ["TRANSLATARR_MAX_WORKERS"] = "1"
client = TestClient(app)

def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}
