"""Decoupled authentication. Routes depend on ``AuthProvider``, not on ``User``."""

from app.auth.base import AuthProvider, UserIdentity, sanitize_user_id
from app.auth.local_db import LocalDBAuth
from app.auth.session import SessionStore, same_origin

__all__ = [
    "AuthProvider",
    "LocalDBAuth",
    "SessionStore",
    "UserIdentity",
    "same_origin",
    "sanitize_user_id",
]
