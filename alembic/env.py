import os
from logging.config import fileConfig

from dotenv import load_dotenv
from sqlalchemy import engine_from_config, pool

from alembic import context
from app.config.settings import with_psycopg2_driver
from app.models.base import Base

load_dotenv(".env")

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# get sql alchemy url from settings file
config.set_main_option(
    "sqlalchemy.url", with_psycopg2_driver(os.environ["POSTGRES_CON_URL"])
)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    # disable_existing_loggers=False: the app runs migrations in-process at
    # startup, after every module has created its logger. The default (True)
    # silently disabled all of them, so module-level logger.error() calls in
    # production never reached stdout or the alerting pipeline.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # Two migrations (c4d5e6f7a8b9, d5e6f7a8b9c0) build their indexes in
            # an autocommit block, and entering one unconditionally COMMITs
            # whatever came before it. Without transaction_per_migration that
            # commit spans revisions: a failure in one migration rolls back the
            # *previous* migration's version bump while its DDL is already
            # committed, leaving alembic_version pointing at work that is
            # already done. One transaction per revision keeps each version bump
            # committed together with the migration it belongs to.
            transaction_per_migration=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
