"""PostgreSQL transaction fixture for suites that do not supply their own."""

import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


@pytest.fixture
def db_session():
    url = os.getenv("TEST_DATABASE_URL")
    if not url or not (make_url(url).database or "").startswith("test_"):
        pytest.skip("Set TEST_DATABASE_URL to a migrated disposable test_* database")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                with Session(bind=connection, join_transaction_mode="create_savepoint") as session:
                    yield session
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
