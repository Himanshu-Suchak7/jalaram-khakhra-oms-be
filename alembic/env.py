import sys
from urllib.parse import urlsplit

# Same configuration (and the same local/production guards) as the FastAPI app.
from settings import settings
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

from database.database_models import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config
alembic_url = settings.DIRECT_DATABASE_URL or settings.DATABASE_URL
# "%" must be doubled for the ini-style config (URL-encoded passwords contain it).
config.set_main_option("sqlalchemy.url", alembic_url.replace("%", "%%"))

# Say which database this run targets (host and name only, never the password).
_target = urlsplit(alembic_url)
print(
    f"alembic: APP_ENV={settings.APP_ENV} target={_target.hostname}:{_target.port or 5432}{_target.path}",
    file=sys.stderr,
)

# Tables that live in the database but are not managed by Alembic.
# wa_auth is created by the whatsapp/ service (src/db.js); without this, autogenerate
# would propose dropping it (and the WhatsApp login with it).
EXTERNALLY_MANAGED_TABLES = {"wa_auth", "wa_session_auth"}


def include_object(object, name, type_, reflected, compare_to):
    if type_ == "table" and name in EXTERNALLY_MANAGED_TABLES:
        return False
    table = getattr(object, "table", None)
    if table is not None and table.name in EXTERNALLY_MANAGED_TABLES:
        return False  # its indexes / constraints / columns
    return True

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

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
        include_object=include_object,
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
            include_object=include_object,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
