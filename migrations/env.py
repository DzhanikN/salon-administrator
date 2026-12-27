from alembic import context

from app.core.migration_config import migration_settings
from app.core.database import Base, build_engine
from app.modules.delivery import models as delivery  # noqa: F401
from app.modules.bots import models as bots  # noqa: F401
from app.modules.companies import models  # noqa: F401
from app.modules.catalog import models as catalog  # noqa: F401
from app.modules.calendar import models as calendar  # noqa: F401
from app.modules.access import models as access  # noqa: F401
from app.modules.clients import models as clients  # noqa: F401
from app.modules.bookings import models as bookings  # noqa: F401
from app.modules.platform import models as platform  # noqa: F401
from app.modules.audit import models as audit  # noqa: F401
from app.modules.subscriptions import models as subscriptions  # noqa: F401

settings = migration_settings()
metadata = Base.metadata

if context.is_offline_mode():
    context.configure(url=settings.database_url, target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = build_engine(settings, migration=True)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
