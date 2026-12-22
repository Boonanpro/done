"""
Pytest configuration and fixtures
"""
import pytest
from fastapi.testclient import TestClient

# 2プロセス分離後、チャット系ルートを載せた FastAPI app は app.core.main に移動した
# （旧 `from main import app` は main モジュール消失で全テストの収集を壊していた）。
# 純粋関数テストは app を必要としないため、import 失敗時も収集が止まらないようにする。
try:
    from app.core.main import app
except Exception:  # pragma: no cover - app は client fixture を使うテストでのみ必要
    app = None


@pytest.fixture(autouse=True)
def _no_real_conversation(monkeypatch):
    """A test that writes or sends a draft must not open LINE on the owner's phone or read real mail (draft_thread)."""
    from app.services import draft_thread

    async def nothing(*args, **kwargs):
        return None
    monkeypatch.setattr(draft_thread, 'conversation', nothing)


@pytest.fixture
def client():
    """テスト用のHTTPクライアント"""
    return TestClient(app)


# ==================== Chat Fixtures ====================

@pytest.fixture
def auth_token(client):
    """認証済みユーザーのトークン"""
    import uuid
    unique_email = f"test_{uuid.uuid4().hex[:8]}@example.com"
    
    # Register
    client.post(
        "/api/v1/chat/register",
        json={
            "email": unique_email,
            "password": "password123",
            "display_name": "Test User"
        }
    )
    
    # Login
    response = client.post(
        "/api/v1/chat/login",
        json={
            "email": unique_email,
            "password": "password123"
        }
    )
    return response.json()["access_token"]


@pytest.fixture
def friend_token(client):
    """友達ユーザーのトークン"""
    import uuid
    unique_email = f"friend_{uuid.uuid4().hex[:8]}@example.com"
    
    # Register
    client.post(
        "/api/v1/chat/register",
        json={
            "email": unique_email,
            "password": "password123",
            "display_name": "Friend User"
        }
    )
    
    # Login
    response = client.post(
        "/api/v1/chat/login",
        json={
            "email": unique_email,
            "password": "password123"
        }
    )
    return response.json()["access_token"]


@pytest.fixture
def friend_id(client, auth_token, friend_token):
    """友達のユーザーID（招待承諾後）"""
    # Create invite from auth user
    invite_response = client.post(
        "/api/v1/chat/invite",
        json={},
        headers={"Authorization": f"Bearer {auth_token}"}
    )
    code = invite_response.json()["code"]
    
    # Accept invite from friend
    accept_response = client.post(
        f"/api/v1/chat/invite/{code}/accept",
        headers={"Authorization": f"Bearer {friend_token}"}
    )
    return accept_response.json()["friend_id"]


@pytest.fixture
def room_id(client, auth_token, friend_id):
    """テスト用ルームID"""
    # Create a group room
    response = client.post(
        "/api/v1/chat/rooms",
        json={
            "name": "Test Room",
            "member_ids": [friend_id]
        },
        headers={"Authorization": f"Bearer {auth_token}"}
    )
    return response.json()["id"]


@pytest.fixture
def another_friend_id(client, auth_token):
    """追加メンバー用の友達ID（another_user自体のID）"""
    import uuid
    unique_email = f"another_{uuid.uuid4().hex[:8]}@example.com"
    
    # Register another user
    client.post(
        "/api/v1/chat/register",
        json={
            "email": unique_email,
            "password": "password123",
            "display_name": "Another User"
        }
    )
    
    # Login
    login_response = client.post(
        "/api/v1/chat/login",
        json={
            "email": unique_email,
            "password": "password123"
        }
    )
    another_token = login_response.json()["access_token"]
    
    # Get another_user's own ID via /chat/me
    me_response = client.get(
        "/api/v1/chat/me",
        headers={"Authorization": f"Bearer {another_token}"}
    )
    another_user_id = me_response.json()["id"]
    
    # Create invite from auth user
    invite_response = client.post(
        "/api/v1/chat/invite",
        json={},
        headers={"Authorization": f"Bearer {auth_token}"}
    )
    code = invite_response.json()["code"]
    
    # Accept invite (make them friends)
    client.post(
        f"/api/v1/chat/invite/{code}/accept",
        headers={"Authorization": f"Bearer {another_token}"}
    )
    
    # Return another_user's ID
    return another_user_id


@pytest.fixture(autouse=True)
def _voice_router_off_by_default(monkeypatch):
    """Tests written for the Responses delegation keep it; tests of Jev's routing (voice_router) switch it on themselves."""
    monkeypatch.setenv('DAN_VOICE_ROUTER', '0')


@pytest.fixture(autouse=True)
def _room_mail_once_in_tmp(tmp_path, monkeypatch):
    """Tests never write the live 'one mail wakes a room once' ledger (~/.dan/state/room_mail_once.json)."""
    from app.services import room_mail_once
    monkeypatch.setattr(room_mail_once, "PATH", tmp_path / "room_mail_once.json")
