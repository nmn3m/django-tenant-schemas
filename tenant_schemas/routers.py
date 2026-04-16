import threading

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS
from django.db.models.base import ModelBase
from django.db.utils import load_backend


class TenantSyncRouter(object):
    """
    A router to control which applications will be synced,
    depending if we are syncing the shared apps or the tenant apps.
    """

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        # the imports below need to be done here else django <1.5 goes crazy
        # https://code.djangoproject.com/ticket/20704
        from django.db import connection
        from tenant_schemas.utils import get_public_schema_name, app_labels
        from tenant_schemas.postgresql_backend.base import DatabaseWrapper as TenantDbWrapper

        db_engine = settings.DATABASES[db]['ENGINE']
        if not (db_engine == 'tenant_schemas.postgresql_backend' or
                issubclass(getattr(load_backend(db_engine), 'DatabaseWrapper'), TenantDbWrapper)):
            return None

        if isinstance(app_label, ModelBase):
            # In django <1.7 the `app_label` parameter is actually `model`
            app_label = app_label._meta.app_label

        if connection.schema_name == get_public_schema_name():
            if app_label not in app_labels(settings.SHARED_APPS):
                return False
        else:
            if app_label not in app_labels(settings.TENANT_APPS):
                return False

        return None

    def allow_syncdb(self, db, model):
        # allow_syncdb was changed to allow_migrate in django 1.7
        return self.allow_migrate(db, model)


# ---------------------------------------------------------------------------
# TenantReplicaRouter — read/write split with multi-tenant awareness
# ---------------------------------------------------------------------------

_write_flag = threading.local()


class TenantReplicaRouter(object):
    """
    A database router for multi-tenant Django applications with read replicas.

    Reads go to the first configured replica, writes go to the primary.
    After a write in the current request, all subsequent reads also go to
    the primary for read-after-write consistency.

    Features:
    - Read/write split: SELECTs -> replica, writes -> primary
    - Write flag: tracks writes per request for consistency
    - Cross-DB relations allowed (both DBs have same data via replication)
    - Migrations blocked on replica, tenant routing via TenantSyncRouter logic
    - Subclass and override should_use_primary() for application-specific
      logic (e.g., forcing background workers to primary)

    Setup:
        # settings.py
        DATABASE_ROUTERS = ('tenant_schemas.routers.TenantReplicaRouter',)

        DATABASES = {
            'default': {
                'ENGINE': 'tenant_schemas.postgresql_backend',
                ...
            },
            'replica': {
                'ENGINE': 'tenant_schemas.postgresql_backend',
                ...
                'ATOMIC_REQUESTS': False,
            },
        }

        # Enable automatic schema propagation to replicas
        TENANT_PROPAGATE_TO_REPLICAS = True

    Call reset_write_flag() at the start of each HTTP request (in middleware)
    so the write flag doesn't persist across requests.
    """

    _replicas = None

    @classmethod
    def get_replica(cls):
        """Returns the first replica alias, or None if no replicas configured."""
        if cls._replicas is None:
            from tenant_schemas.postgresql_backend.base import get_replica_aliases
            cls._replicas = get_replica_aliases()
        return cls._replicas[0] if cls._replicas else None

    @staticmethod
    def mark_write():
        """Mark that a write happened in the current request/context."""
        _write_flag.happened = True

    @staticmethod
    def reset_write_flag():
        """
        Reset the write flag. Call at the start of each HTTP request
        (e.g., in middleware) so the flag doesn't persist across requests.
        """
        _write_flag.happened = False

    @staticmethod
    def _write_happened():
        return getattr(_write_flag, 'happened', False)

    def should_use_primary(self):
        """
        Override this method in a subclass to force reads to the primary
        for application-specific reasons (e.g., background workers that
        call set_tenant() without middleware).

        Returns False by default (reads go to replica).

        Example:
            class MyRouter(TenantReplicaRouter):
                def should_use_primary(self):
                    import sys
                    return 'celery' in ' '.join(sys.argv)
        """
        return False

    def db_for_read(self, model, **hints):
        replica = self.get_replica()
        if replica is None:
            return DEFAULT_DB_ALIAS
        if self.should_use_primary():
            return DEFAULT_DB_ALIAS
        if self._write_happened():
            return DEFAULT_DB_ALIAS
        return replica

    def db_for_write(self, model, **hints):
        self.mark_write()
        return DEFAULT_DB_ALIAS

    def allow_relation(self, obj1, obj2, **hints):
        from tenant_schemas.postgresql_backend.base import get_replica_aliases
        replicas = set(get_replica_aliases())
        replicas.add(DEFAULT_DB_ALIAS)
        if obj1._state.db in replicas and obj2._state.db in replicas:
            return True
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        # Block all migrations on replicas
        if db != DEFAULT_DB_ALIAS:
            return False
        # Delegate tenant routing to TenantSyncRouter logic
        from django.db import connection
        from tenant_schemas.utils import get_public_schema_name, app_labels
        from tenant_schemas.postgresql_backend.base import DatabaseWrapper as TenantDbWrapper

        db_engine = settings.DATABASES[db]['ENGINE']
        if not (db_engine == 'tenant_schemas.postgresql_backend' or
                issubclass(getattr(load_backend(db_engine), 'DatabaseWrapper'), TenantDbWrapper)):
            return None

        if isinstance(app_label, ModelBase):
            app_label = app_label._meta.app_label

        if connection.schema_name == get_public_schema_name():
            if app_label not in app_labels(settings.SHARED_APPS):
                return False
        else:
            if app_label not in app_labels(settings.TENANT_APPS):
                return False

        return None
