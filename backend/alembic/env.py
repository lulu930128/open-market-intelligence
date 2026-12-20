from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.db.models import Base
from app.db.admission import attach_sqlite_admission


config = context.config

# The Alembic CLI owns its process. In-process migrations must leave the
# application's handlers and existing job loggers intact.
if config.config_file_name is not None and config.cmd_opts is not None:
    fileConfig(config.config_file_name)

database_url = config.attributes.get("database_url")
if not database_url:
    from app.config import settings
    database_url = settings.database_url
config.set_main_option("sqlalchemy.url", database_url)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    supplied = config.attributes.get("connection")
    if supplied is not None:
        # The maintenance owner owns BEGIN IMMEDIATE, commit and rollback.
        # Never close, commit or replace its connection here.
        context.configure(connection=supplied, target_metadata=target_metadata,
                          transactional_ddl=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    attach_sqlite_admission(connectable)

    try:
        with connectable.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)

            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
