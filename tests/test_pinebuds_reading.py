import base64
import json
import uuid
from struct import pack

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import pinebuds_reading as reading
from app.services import work_continuity as work
from app.services.auth_service import create_access_token


def test_private_collection_and_training_handoff(monkeypatch, tmp_path):
    monkeypatch.setattr(reading, "ROOT", tmp_path / "samples")
    monkeypatch.setattr(work, "DB", tmp_path / "work.sqlite")
    monkeypatch.setattr(reading, "resolve_owner_user_id", lambda: "test-owner")
    app = FastAPI()
    app.include_router(reading.router)
    client = TestClient(app)
    url = "/pinebuds-reading"
    assert client.get(url).status_code == 401
    def sign(name):
        return {"Authorization": "Bearer " + create_access_token(name, "demo@example.invalid")}
    assert client.get(url, headers=sign("other")).status_code == 403
    client.headers.update(sign("test-owner"))
    initial = client.get(url).json()
    assert len(set(initial["texts"])) == len(initial["texts"]) == 300
    assert initial["saved"] == []
    pcm = b"".join(pack("<h", i % 40 - 20) for i in range(16000))
    sample = dict(capture=str(uuid.uuid4()), route="Phone", pcm=base64.b64encode(pcm).decode())
    assert client.put(url+"/1", json=sample).status_code == 422
    sample["route"] = "PineBuds Pro"
    assert client.put(url+"/1", json=dict(sample, pcm=base64.b64encode(bytes(len(pcm))).decode())).status_code == 422
    assert client.get(url).json()["saved"] == []
    row = work.enqueue(key="training", room_id="room", user_id="test-owner", source="commitment",
                       prompt="train", status="waiting", next_step="fit locally")
    (reading.ROOT / "training-task.json").write_text(json.dumps(dict(room="room", id=row["id"])))
    assert client.put(url+"/1", json=sample).json() == {"saved":1}
    assert client.put(url+"/1", json=sample).json() == {"saved":1}
    assert client.put(url+"/2", json=sample).status_code == 409
    assert client.put(url+"/1", json=dict(sample, capture=str(uuid.uuid4()))).status_code == 409
    assert client.get(url).json()["saved"] == [1]
    for number in range(2, 301):
        assert work.get("training")["status"] == "waiting"
        assert client.put(f"{url}/{number}", json=dict(sample, capture=str(uuid.uuid4()))).json() == {"saved": number}
    assert work.get("training")["status"] == "ready"
    assert client.get(url).json()["saved"] == list(range(1, 301))
    with reading.connect() as db:
        assert db.execute("SELECT text,route,pcm16le,rate FROM samples WHERE sentence=1").fetchone() == (initial["texts"][0], sample["route"], pcm, 16000)
        assert dict(db.execute("SELECT split,COUNT(*) FROM samples GROUP BY split")) == {"train":270,"test":30}
