import pytest
from alembic import command
from app.config import settings
from app.models import Base
from sqlalchemy import UniqueConstraint, create_engine, inspect


def _tables_in_database(path):
    engine = create_engine(f"sqlite:///{path}")
    inspector = inspect(engine)
    tables = {
        name: {
            "primary_key": inspector.get_pk_constraint(name)["constrained_columns"],
            "columns": {column["name"]: column["nullable"] for column in inspector.get_columns(name)},
            "foreign_keys": {
                (tuple(key["constrained_columns"]), key["referred_table"], tuple(key["referred_columns"]))
                for key in inspector.get_foreign_keys(name)
            },
            "unique": {tuple(unique["column_names"]) for unique in inspector.get_unique_constraints(name)},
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
            "foreign_keys": {
                ((key.parent.name,), key.column.table.name, (key.column.name,)) for key in table.foreign_keys
            },
            "unique": {(column.name,) for column in table.columns if column.unique}
            | {
                tuple(column.name for column in constraint.columns)
                for constraint in table.constraints
                if isinstance(constraint, UniqueConstraint) and len(constraint.columns) > 1
            },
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

    tables = _tables_in_database(database_file)

    assert tables == _tables_of_the_models()
    assert set(tables) == {"charts", "releases"}


def test_the_downgrade_removes_the_tables_again(alembic_config, database_file):
    command.upgrade(alembic_config, "head")

    command.downgrade(alembic_config, "base")

    assert _tables_in_database(database_file) == {}
