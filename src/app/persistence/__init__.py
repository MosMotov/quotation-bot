def __getattr__(name):
    if name in __all__:
        from app.persistence import db
        return getattr(db, name)
    raise AttributeError(name)

__all__ = ["create_engine_from_settings", "create_session_factory"]
