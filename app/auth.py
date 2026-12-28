from datetime import datetime, timedelta, timezone
from hashlib import sha256
from functools import wraps
from uuid import uuid4

import jwt
from flask import current_app, g, jsonify, request

from .extensions import db
from .models import RefreshToken, User
from .utils import naive_utc, utcnow

def hash_refresh_token(token: str) -> str:
    """Hash persistido do refresh token; o valor puro nunca vai ao banco."""
    return sha256(str(token).encode("utf-8")).hexdigest()


def revoke_user_sessions(user_id: int) -> None:
    """Revoga todos os refresh tokens do usuário (troca de senha/desativação)."""
    RefreshToken.query.filter_by(user_id=user_id, revoked=False).update(
        {"revoked": True}, synchronize_session=False)


def revoke_token_family(family_id) -> None:
    """Reuso de refresh já rotacionado = possível roubo: derruba a família."""
    if family_id:
        RefreshToken.query.filter_by(family_id=family_id, revoked=False).update(
            {"revoked": True}, synchronize_session=False)


def create_tokens(user: User, *, commit: bool = True, family_id=None) -> dict:
    """
    Emite par access + refresh e persiste o refresh token para revogação.

    commit=True: comita a transação imediatamente.
    commit=False: apenas flush; útil quando o chamador tem outras alterações
    (ex.: criação de Cart ou atualização de last_login_at) no mesmo commit.
    """
    now = datetime.now(timezone.utc)
    access_minutes = int(current_app.config.get("JWT_ACCESS_MINUTES", 60))
    refresh_days = int(current_app.config.get("JWT_REFRESH_DAYS", 7))

    access_payload = {
        "sub": str(user.id),
        "role": user.role,
        "type": "access",
        "jti": uuid4().hex,
        "iat": now,
        "exp": now + timedelta(minutes=access_minutes),
    }
    access_token = jwt.encode(
        access_payload,
        current_app.config["SECRET_KEY"],
        algorithm="HS256",
    )

    expires_at = now + timedelta(days=refresh_days)
    refresh_payload = {
        "sub": str(user.id),
        "type": "refresh",
        "jti": uuid4().hex,
        "iat": now,
        "exp": expires_at,
    }
    refresh_token = jwt.encode(
        refresh_payload,
        current_app.config["SECRET_KEY"],
        algorithm="HS256",
    )

    # Remove refresh tokens expirados do usuário antes de inserir o novo.
    RefreshToken.query.filter(
        RefreshToken.user_id == user.id,
        RefreshToken.expires_at < utcnow(),
    ).delete(synchronize_session=False)

    db.session.add(
        RefreshToken(
            user_id=user.id,
            token=hash_refresh_token(refresh_token),
            family_id=family_id or uuid4().hex,
            expires_at=naive_utc(expires_at),
            revoked=False,
        )
    )

    if commit:
        db.session.commit()
    else:
        db.session.flush()

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
    }


def _decode_token(token: str, expected_type: str = "access"):
    try:
        payload = jwt.decode(
            token,
            current_app.config["SECRET_KEY"],
            algorithms=["HS256"],
        )
        if payload.get("type") != expected_type:
            return None
        return payload
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, TypeError, ValueError):
        return None


def get_current_user():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None

    payload = _decode_token(auth[7:].strip(), expected_type="access")
    if not payload:
        return None

    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        return None

    user = db.session.get(User, user_id)
    if not user or not user.active or user.is_deleted:
        return None
    return user


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "autenticação necessária ou token expirado"}), 401
        g.current_user = user
        return fn(*args, **kwargs)

    return wrapper


def require_roles(*roles):
    def decorator(fn):
        @wraps(fn)
        @require_auth
        def wrapper(*args, **kwargs):
            if g.current_user.role not in roles:
                return jsonify({"error": "permissão insuficiente"}), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator
