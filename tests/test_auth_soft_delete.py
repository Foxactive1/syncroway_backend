from app import create_app
from app.config import Config
from app.extensions import db
from app.models import User


def test_login_bloqueia_usuario_excluido(tmp_path):
    class TestConfig(Config):
        TESTING = True
        RATELIMIT_ENABLED = False
        SECRET_KEY = "test-key-com-pelo-menos-32-caracteres"
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'auth.db'}"

    app = create_app(TestConfig)
    with app.app_context():
        db.create_all()
    client = app.test_client()
    cred = {"email": "a@example.com", "password": "senha-segura-123"}
    assert client.post("/api/auth/register",
                       json={"name": "Ana", **cred}).status_code == 201
    assert client.post("/api/auth/login", json=cred).status_code == 200

    with app.app_context():
        User.query.filter_by(email=cred["email"]).one().soft_delete()
        db.session.commit()

    assert client.post("/api/auth/login", json=cred).status_code == 401
