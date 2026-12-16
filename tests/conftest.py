"""pytest 夹具：临时 SQLite、TestClient、假 SMTP。"""
import os
import sys
import tempfile
from pathlib import Path

# 保证项目根在 sys.path，支持直接 `pytest` 无需手动 PYTHONPATH
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.update({
    "LLM_BASE_URL": "http://localhost:1/v1",
    "LLM_API_KEY": "test-key",
    "LLM_MODEL": "test-model",
    "SMTP_HOST": "smtp.test.local",
    "SMTP_PORT": "465",
    "SMTP_USER": "test",
    "SMTP_PASS": "test",
    "SMTP_FROM": "noreply@test.local",
    "SESSION_COOKIE_SECRET": "test-secret",
    "PORT": "45680",
    "DB_PATH": str(Path(tempfile.mkdtemp()) / "test.db"),
    "FAVICON_CACHE_DIR": str(Path(tempfile.mkdtemp()) / "favicons"),
    "FETCH_ALLOW_PRIVATE": "false",
    "ADMIN_EMAILS": "admin@test.com",
    # 显式置空：防止宿主 .env 的 CHECK_REFERER / EMBEDDING_MODEL / RERANKER_MODEL 经 load_dotenv 泄入测试环境
    "CHECK_REFERER": "",
    "EMBEDDING_MODEL": "",
    "RERANKER_MODEL": "",
})

import pytest
from fastapi.testclient import TestClient

from app import auth, mailer
from app.db import SQLModel, engine, init_db
from app.main import app


@pytest.fixture(autouse=True)
def _fresh_db():
    """每个测试前重建全部表。"""
    SQLModel.metadata.drop_all(engine)
    init_db()
    yield


@pytest.fixture(autouse=True)
def _reset_guards():
    """清理验证码发送/登录失败的内存限频状态与死链扫描任务。"""
    auth._send_guard.clear()
    auth._login_guard.clear()
    auth._ip_send.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = False
    from app import checker

    checker._jobs.clear()
    yield


@pytest.fixture(autouse=True)
def _mock_mailer(monkeypatch):
    """拦截 SMTP，记录各邮箱最新验证码。"""
    codes: dict[str, str] = {}

    def fake_send(email: str, code: str) -> None:
        codes[email] = code

    monkeypatch.setattr(mailer, "send_code", fake_send)
    return codes


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c