from datetime import datetime, timedelta, timezone
from hashlib import sha256
from functools import wraps
from uuid import uuid4

import jwt
from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from .extensions import db
from .models import Cart, RefreshToken, User, UserRole
from .utils import naive_utc, utcnow

# Caso você já registre as rotas em outro arquivo (ex.: routes.py),
# importe `api_bp` de lá em vez de instanciar um novo Blueprint aqui.
api_bp = Blueprint("api", __name__)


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


def user_json(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role,
        "active": user.active,
    }


def get_or_create_cart(user_id: int) -> Cart:
    cart = Cart.query.filter_by(customer_id=user_id).first()
    if cart:
        return cart

    cart = Cart(customer_id=user_id)
    db.session.add(cart)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        cart = Cart.query.filter_by(customer_id=user_id).first()
        if not cart:
            raise
    return cart


@api_bp.post("/auth/register")
def register():
    data = request.get_json(silent=True) or {}
    if not all(str(data.get(k, "")).strip() for k in ("name", "email", "password")):
        return jsonify({"error": "name, email e password são obrigatórios"}), 400

    email = str(data["email"]).strip().lower()
    password = str(data["password"])
    if len(password) < 8:
        return jsonify({"error": "password deve possuir ao menos 8 caracteres"}), 400

    raw_phone = data.get("phone")
    phone = str(raw_phone).strip() if raw_phone else None

    user = User(
        name=str(data["name"]).strip(),
        email=email,
        password_hash=generate_password_hash(password),
        phone=phone or None,
        role=UserRole.CUSTOMER,
        active=True,
    )
    db.session.add(user)

    try:
        db.session.flush()
        db.session.add(Cart(customer_id=user.id))
        tokens = create_tokens(user, commit=False)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "e-mail já cadastrado"}), 409

    return jsonify({"user": user_json(user), **tokens}), 201


@api_bp.post("/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    user = User.query.filter_by(email=email).first()
    if not user or not user.active or user.is_deleted or not user.check_password(password):
        return jsonify({"error": "e-mail ou senha inválidos"}), 401

    user.last_login_at = utcnow()
    tokens = create_tokens(user, commit=False)
    db.session.commit()

    return jsonify({"user": user_json(user), **tokens})


@api_bp.post("/auth/refresh")
def refresh_token():
    data = request.get_json(silent=True) or {}
    token_str = str(data.get("refresh_token") or "").strip()
    if not token_str:
        return jsonify({"error": "refresh_token é obrigatório"}), 400

    payload = _decode_token(token_str, expected_type="refresh")
    if not payload:
        return jsonify({"error": "token inválido ou expirado"}), 401

    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "token inválido"}), 401

    query = RefreshToken.query.filter_by(token=hash_refresh_token(token_str))
    if db.engine.dialect.name != "sqlite":
        query = query.with_for_update()
    db_token = query.first()

    if not db_token or db_token.user_id != user_id:
        return jsonify({"error": "token revogado ou não encontrado"}), 401

    if db_token.expires_at and db_token.expires_at < utcnow():
        db_token.revoked = True
        db.session.commit()
        return jsonify({"error": "token expirado"}), 401

    if db_token.revoked:
        revoke_token_family(db_token.family_id)
        db.session.commit()
        return jsonify({"error": "token revogado"}), 401

    user = db.session.get(User, user_id)
    if not user or not user.active or user.is_deleted:
        return jsonify({"error": "usuário inválido"}), 401

    db_token.revoked = True
    tokens = create_tokens(user, commit=False, family_id=db_token.family_id)
    db.session.commit()

    return jsonify({"user": user_json(user), **tokens})


@api_bp.post("/auth/logout")
@require_auth
def logout():
    data = request.get_json(silent=True) or {}
    token_str = str(data.get("refresh_token") or "").strip()
    if token_str:
        db_token = RefreshToken.query.filter_by(
            token=hash_refresh_token(token_str),
            user_id=g.current_user.id,
        ).first()
        if db_token:
            db_token.revoked = True
            db.session.commit()

    return jsonify({"message": "Logout realizado com sucesso"}), 200


@api_bp.get("/me")
@require_auth
def me():
    return jsonify(user_json(g.current_user))
