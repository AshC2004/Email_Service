import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as redis
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

import app.main as main_module
from app.api.emails import get_email_status, list_emails, send_email
from app.config import get_settings
from app.middleware.auth import create_api_key, get_api_key, hash_api_key
from app.middleware.rate_limit import RateLimitMiddleware, resolve_rate_limit
from app.models import APIKey, Email
from app.queue import publisher
from app.schemas import EmailListParams, EmailSendRequest
from app.worker.consumer import EmailWorker


def test_email_model_meta_column_mapping():
    col = Email.__table__.columns["metadata"]
    assert col.name == "metadata"
    email = Email(
        message_id="msg_123",
        to_email="user@example.com",
        from_email="noreply@example.com",
        subject="Hello",
        meta={"campaign": "welcome"},
    )
    assert email.meta == {"campaign": "welcome"}


def test_schemas_validation():
    req = EmailSendRequest(
        to="user@example.com",
        from_email="sender@example.com",
        subject="Subject",
        body_text="Hello world",
        metadata={"order_id": "42"},
    )
    assert req.meta == {"order_id": "42"}
    assert req.metadata == {"order_id": "42"}

    req_by_meta = EmailSendRequest(
        to="user@example.com",
        from_email="sender@example.com",
        subject="Subject",
        body_html="<p>Hi</p>",
        meta={"source": "unit"},
    )
    assert req_by_meta.meta == {"source": "unit"}

    with pytest.raises(ValidationError):
        EmailSendRequest(
            to="not-an-email",
            from_email="sender@example.com",
            subject="Subject",
        )

    with pytest.raises(ValidationError):
        EmailSendRequest(
            to="user@example.com",
            from_email="sender@example.com",
            subject="",
        )

    with pytest.raises(ValidationError):
        EmailListParams(limit=0)

    with pytest.raises(ValidationError):
        EmailListParams(limit=101)


def test_auth_key_hashing_and_creation():
    full_key, prefix, key_hash = create_api_key("test-service")
    assert full_key.startswith("sk_live_")
    assert prefix == full_key[:12]
    assert key_hash == hash_api_key(full_key)
    assert len(key_hash) == 64
    assert hash_api_key(full_key) != hash_api_key(full_key + "x")


@pytest.mark.asyncio
async def test_get_api_key_validation():
    with pytest.raises(HTTPException) as exc_info:
        await get_api_key(api_key=None, db=AsyncMock())
    assert exc_info.value.status_code == 401

    db = AsyncMock()
    inactive_record = SimpleNamespace(is_active=False)
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: inactive_record)
    with pytest.raises(HTTPException) as exc_info:
        await get_api_key(api_key="sk_live_1234567890", db=db)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_ownership_filter_logic():
    owner_key = SimpleNamespace(id=uuid.uuid4())
    other_key = SimpleNamespace(id=uuid.uuid4())

    executed_queries = []

    async def fake_execute(stmt):
        executed_queries.append(stmt)
        return SimpleNamespace(
            scalar_one_or_none=lambda: None,
            scalar=lambda: 0,
            scalars=lambda: SimpleNamespace(all=lambda: []),
        )

    db = AsyncMock()
    db.execute.side_effect = fake_execute

    with pytest.raises(HTTPException) as exc_info:
        await get_email_status(message_id="msg_secret", api_key=other_key, db=db)
    assert exc_info.value.status_code == 404

    compiled_status_sql = str(executed_queries[0].compile(compile_kwargs={"literal_binds": True}))
    assert "emails.api_key_id" in compiled_status_sql
    assert other_key.id.hex in compiled_status_sql

    executed_queries.clear()
    resp = await list_emails(status="sent", limit=10, offset=0, api_key=owner_key, db=db)
    assert resp.total == 0
    assert resp.emails == []
    assert len(executed_queries) == 2
    for stmt in executed_queries:
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "emails.api_key_id" in sql
        assert owner_key.id.hex in sql
        assert "emails.status = 'sent'" in sql


@pytest.mark.asyncio
async def test_send_email_publish_failure_marks_failed_and_returns_503():
    api_key = SimpleNamespace(id=uuid.uuid4())
    added_objects = []
    db = AsyncMock()
    db.add = MagicMock(side_effect=added_objects.append)

    async def fake_refresh(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    db.refresh.side_effect = fake_refresh

    request = EmailSendRequest(
        to="user@example.com",
        from_email="hello@myapp.com",
        subject="Important",
        body_text="Body",
    )

    with patch("app.api.emails.publish_email", new=AsyncMock(side_effect=RuntimeError("broker down"))):
        with pytest.raises(HTTPException) as exc_info:
            await send_email(request=request, api_key=api_key, db=db)

    assert exc_info.value.status_code == 503
    email_obj = next(obj for obj in added_objects if isinstance(obj, Email))
    assert email_obj.status == "failed"
    assert email_obj.failed_at is not None
    assert "broker down" in email_obj.last_error


@pytest.mark.asyncio
async def test_queue_declare_helper_identical_args():
    pub_channel = AsyncMock()
    worker_channel = AsyncMock()

    await publisher.declare_queue(pub_channel)

    worker = EmailWorker()
    mock_conn = AsyncMock()
    mock_conn.channel.return_value = worker_channel
    with patch("app.worker.consumer.aio_pika.connect_robust", new=AsyncMock(return_value=mock_conn)), patch(
        "app.worker.consumer.create_async_engine", return_value=MagicMock()
    ), patch("app.worker.consumer.async_sessionmaker", return_value=MagicMock()):
        await worker.setup()

    assert pub_channel.declare_queue.call_args_list == worker_channel.declare_queue.call_args_list
    settings = get_settings()
    expected_args = {
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": settings.dead_letter_queue,
    }
    main_queue_call = pub_channel.declare_queue.call_args_list[1]
    assert main_queue_call.args == (settings.email_queue_name,)
    assert main_queue_call.kwargs == {"durable": True, "arguments": expected_args}


@pytest.mark.asyncio
async def test_worker_retry_state_machine_and_dlq_nack():
    worker = EmailWorker()
    worker.channel = AsyncMock()
    worker.channel.default_exchange = AsyncMock()

    email_obj = Email(
        id=uuid.uuid4(),
        message_id="msg_retry1",
        to_email="user@example.com",
        from_email="noreply@example.com",
        subject="Test Retry",
        body_text="Hello",
        status="queued",
        attempts=0,
        max_attempts=2,
    )

    session = AsyncMock()
    session.add = MagicMock()
    session.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: email_obj)

    class DummySessionCtx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    worker.session_factory = lambda: DummySessionCtx()

    def make_message():
        msg = AsyncMock()
        msg.body = json.dumps({"email_id": str(email_obj.id), "message_id": email_obj.message_id}).encode()
        return msg

    # Attempt 1 fails -> status returns to queued, message republished to queue, delivery ACKed
    msg1 = make_message()
    with patch("app.worker.consumer.send_email_smtp", new=AsyncMock(side_effect=ConnectionError("SMTP timeout"))):
        await worker.process_message(msg1)

    assert email_obj.attempts == 1
    assert email_obj.status == "queued"
    assert "SMTP timeout" in email_obj.last_error
    worker.channel.default_exchange.publish.assert_awaited_once()
    msg1.ack.assert_awaited_once()
    msg1.nack.assert_not_awaited()

    # Attempt 2 fails (reaches max_attempts=2) -> status marked failed, message NACKed (requeue=False) for DLQ
    worker.channel.default_exchange.publish.reset_mock()
    msg2 = make_message()
    with patch("app.worker.consumer.send_email_smtp", new=AsyncMock(side_effect=ConnectionError("SMTP down"))):
        await worker.process_message(msg2)

    assert email_obj.attempts == 2
    assert email_obj.status == "failed"
    assert email_obj.failed_at is not None
    worker.channel.default_exchange.publish.assert_not_awaited()
    msg2.nack.assert_awaited_once_with(requeue=False)
    msg2.ack.assert_not_awaited()


@pytest.mark.asyncio
async def test_worker_success_path_marks_sent_and_acks():
    worker = EmailWorker()
    worker.channel = AsyncMock()

    email_obj = Email(
        id=uuid.uuid4(),
        message_id="msg_ok",
        to_email="user@example.com",
        from_email="noreply@example.com",
        subject="Success",
        body_text="Hi",
        status="queued",
        attempts=0,
        max_attempts=3,
    )

    session = AsyncMock()
    session.add = MagicMock()
    session.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: email_obj)

    class DummySessionCtx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, exc_type, exc, tb):
            return False

    worker.session_factory = lambda: DummySessionCtx()

    msg = AsyncMock()
    msg.body = json.dumps({"email_id": str(email_obj.id), "message_id": email_obj.message_id}).encode()

    with patch("app.worker.consumer.send_email_smtp", new=AsyncMock(return_value=None)):
        await worker.process_message(msg)

    assert email_obj.status == "sent"
    assert email_obj.attempts == 1
    assert email_obj.sent_at is not None
    msg.ack.assert_awaited_once()
    msg.nack.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limit_atomic_expire_and_custom_key_limit():
    fake_redis = AsyncMock()
    fake_redis.incr.return_value = 5
    fake_redis.ttl.return_value = 55

    middleware = RateLimitMiddleware(app=MagicMock())
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/emails",
        "headers": [(b"x-api-key", b"sk_live_custom123456")],
        "query_string": b"",
    }
    request = Request(scope)

    async def call_next(_req):
        return Response("ok", status_code=200)

    with patch("app.middleware.rate_limit.get_redis", new=AsyncMock(return_value=fake_redis)), patch(
        "app.middleware.rate_limit.get_api_key_rate_limit", new=AsyncMock(return_value=120)
    ):
        response = await middleware.dispatch(request, call_next)

    fake_redis.incr.assert_awaited_once_with("ratelimit:sk_live_cust")
    fake_redis.expire.assert_awaited_once_with("ratelimit:sk_live_cust", 60, nx=True)
    assert response.headers["X-RateLimit-Limit"] == "120"
    assert response.headers["X-RateLimit-Remaining"] == "115"
    assert resolve_rate_limit(APIKey(rate_limit_per_minute=250)) == 250

    # Redis outage fails open intentionally
    failing_redis = AsyncMock()
    failing_redis.incr.side_effect = redis.RedisError("connection refused")
    with patch("app.middleware.rate_limit.get_redis", new=AsyncMock(return_value=failing_redis)):
        fail_open_response = await middleware.dispatch(Request(scope), call_next)
    assert fail_open_response.status_code == 200


def test_cors_does_not_combine_wildcard_with_credentials():
    cors_middlewares = [m for m in main_module.app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(cors_middlewares) == 1
    kwargs = cors_middlewares[0].kwargs
    assert not (kwargs.get("allow_origins") == ["*"] and kwargs.get("allow_credentials") is True)
