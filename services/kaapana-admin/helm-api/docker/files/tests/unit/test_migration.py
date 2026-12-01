import pytest
from alembic import command
from app.config import settings
from app.models import Base
from sqlalchemy import create_engine, inspect


def _tables_in_database(path):
    engine = create_engine(f"sqlite:///{path}")
    inspector = inspect(engine)
    tables = {
        name: {
            "primary_key": inspector.get_pk_constraint(name)["constrained_columns"],
            "columns": {column["name"]: column["nullable"] for column in inspector.get_columns(name)},
        }
        for name in inspector.get_table_names()
        if name != "alembic_version"
    }
    engine.dispose()
    return tables


def _tables_of_the_models():
    return {
        table.name: {
            "primary_key": [column.name for column in table.primary_key],
            "columns": {column.name: column.nullable for column in table.columns},
        }
        for table in Base.metadata.sorted_tables
    }


@pytest.fixture
def database_file(tmp_path, monkeypatch):
    path = tmp_path / "migrated.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    return path


def test_the_migration_creates_the_tables_of_the_models(alembic_config, database_file):
    command.upgrade(alembic_config, "head")

    assert _tables_in_database(database_file) == _tables_of_the_models()


def test_the_downgrade_removes_the_tables_again(alembic_config, database_file):
    command.upgrade(alembic_config, "head")

    command.downgrade(alembic_config, "base")

    assert _tables_in_database(database_file) == {}
