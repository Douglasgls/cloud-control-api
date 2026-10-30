import pytest
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.base import Base
from app.models.environment import Environment
from app.models.published_container import PublishedContainer
from app.models.access_token import AccessToken
from app.dtos.environment_sync import PublishedAccessTokenSnapshotDTO
from app.services.access_token_sync_service import AccessTokenSyncService, parse_datetime


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    session = TestingSession()

    from app.models.user import User

    user = User(name="Test User", email="test@example.com", password_hash="hash")
    session.add(user)
    session.flush()

    env = Environment(
        user_id=user.id,
        name="Test Env",
        environment_token_hash="env_hash_1234",
        status_online=True,
    )
    session.add(env)
    session.commit()

    container = PublishedContainer(
        id="c-uuid-1",
        environment_id=env.id,
        api_local_container_id="100",
        container_number=100,
        name="test-container",
        status="running",
    )
    session.add(container)
    session.commit()

    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


def test_parse_datetime_variations():
    # Explicit UTC offset +00:00
    dt1 = parse_datetime("2026-10-30T04:50:25.809692+00:00")
    assert dt1 is not None
    assert dt1.tzinfo is not None
    assert dt1.year == 2026
    assert dt1.hour == 4

    # Zulu UTC format
    dt2 = parse_datetime("2026-10-30T04:50:25.809692Z")
    assert dt2 is not None
    assert dt2.tzinfo is not None
    assert dt2.hour == 4

    # Naive datetime input converted to UTC aware
    dt_naive = datetime(2026, 10, 30, 4, 50, 25)
    dt3 = parse_datetime(dt_naive)
    assert dt3.tzinfo == timezone.utc

    # None and empty
    assert parse_datetime(None) is None
    assert parse_datetime("") is None


def test_sync_tokens_new_and_idempotent_sync(db_session):
    sync_service = AccessTokenSyncService(db_session)
    container_id = "c-uuid-1"

    token_dto = PublishedAccessTokenSnapshotDTO(
        id="b3aa5c5d-e374-4d36-a166-43adfb6ab1b7",
        token_hash="c3047a27da2d926bc721fff8b844c27c2f1886a45d6821f1538e38992d9e104e",
        created_at="2026-10-30T03:50:25.809692+00:00",
        expires_at="2026-10-30T04:50:25.809692+00:00",
        active=True,
        revoked_at=None,
        description="Token de teste 1h",
    )

    # 1. Initial creation
    synced = sync_service.sync_tokens(container_id, [token_dto])
    db_session.commit()
    assert len(synced) == 1
    token = synced[0]
    assert token.token_hash == token_dto.token_hash
    assert token.description == "Token de teste 1h"
    assert token.active is True
    assert token.expires_at is not None

    # Verify naive vs aware comparison handles idempotent sync without throwing or spurious updates
    # When re-queried from DB, token.expires_at is naive UTC
    refreshed_token = db_session.query(AccessToken).filter_by(token_hash=token_dto.token_hash).one()
    # In SQLite DateTime, tzinfo is None
    assert refreshed_token.expires_at.tzinfo is None

    # Comparing naive and aware via _datetimes_differ should recognize they are identical
    aware_dto_exp = parse_datetime(token_dto.expires_at)
    assert not sync_service._datetimes_differ(refreshed_token.expires_at, aware_dto_exp)

    # 2. Re-sync without changes: should be idempotent and not fail
    synced_again = sync_service.sync_tokens(container_id, [token_dto])
    db_session.commit()
    assert len(synced_again) == 1
    assert synced_again[0].id == token.id


def test_sync_tokens_update_expiration_and_description(db_session):
    sync_service = AccessTokenSyncService(db_session)
    container_id = "c-uuid-1"

    token_dto = PublishedAccessTokenSnapshotDTO(
        id="token-1",
        token_hash="hash-12345",
        created_at="2026-10-30T03:50:25+00:00",
        expires_at="2026-10-30T04:50:25+00:00",
        active=True,
        description="Original description",
    )
    sync_service.sync_tokens(container_id, [token_dto])
    db_session.commit()

    # Update expiration and description
    updated_dto = PublishedAccessTokenSnapshotDTO(
        id="token-1",
        token_hash="hash-12345",
        created_at="2026-10-30T03:50:25+00:00",
        expires_at="2026-10-30T06:50:25+00:00",
        active=True,
        description="Updated description",
    )
    synced = sync_service.sync_tokens(container_id, [updated_dto])
    db_session.commit()

    token = db_session.query(AccessToken).filter_by(token_hash="hash-12345").one()
    assert token.description == "Updated description"
    # Hours should match 6 (from 06:50:25)
    assert token.expires_at.hour == 6
