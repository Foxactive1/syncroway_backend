"""Geração da especificação OpenAPI do SyncroWay.

Descoberta automática via url_map: só entram na spec as rotas cuja
docstring contenha um bloco YAML delimitado por `---` (padrão
suportado pelo apispec-webframeworks).

Uso:
    from .api.openapi import register_openapi
    register_openapi(app)   # após register_blueprint e register_operations
"""
from apispec import APISpec
from apispec.ext.marshmallow import MarshmallowPlugin
from apispec_webframeworks.flask import FlaskPlugin
from flask import Response, jsonify


def register_openapi(app):
    """Registra a spec OpenAPI a partir das docstrings das views."""
    prefix = app.config.get("API_PREFIX", "/api").rstrip("/")

    spec = APISpec(
        title="SyncroWay API",
        version=app.config.get("APP_VERSION", "1.0.0"),
        openapi_version="3.0.3",
        plugins=[FlaskPlugin(), MarshmallowPlugin()],
        info={
            "description": (
                "API do marketplace SyncroWay. "
                "Regras de negócio: frete calculado pelo servidor, "
                "reserva de estoque no checkout, pagamentos via Asaas, "
                "carrinho limitado a um estabelecimento."
            ),
        },
        servers=[{"url": prefix}],
    )

    # Componente reutilizável para os error handlers globais
    # (404, 405, 429, 500 e o validate_json_object 400)
    spec.components.schema(
        "ErrorResponse",
        {
            "type": "object",
            "required": ["error"],
            "properties": {"error": {"type": "string"}},
        },
    )

    # Registra rotas que tenham docstring YAML `---`
    with app.test_request_context():
        for rule in app.url_map.iter_rules():
            if rule.endpoint == "static":
                continue
            view = app.view_functions.get(rule.endpoint)
            if view and view.__doc__ and "---" in view.__doc__:
                spec.path(view=view, app=app)

    # Expõe endpoints apenas quando habilitado (default: dev=true / prod=false)
    if app.config.get("OPENAPI_ENABLED", False):
        @app.get(f"{prefix}/openapi.json")
        def openapi_json():
            """Especificação OpenAPI em JSON.

            ---
            get:
              summary: Spec OpenAPI (JSON)
              tags: [Infra]
              responses:
                200:
                  description: Documento OpenAPI 3.0.3
                  content:
                    application/json:
                      schema: {type: object}
            """
            return jsonify(spec.to_dict())

        @app.get(f"{prefix}/openapi.yaml")
        def openapi_yaml():
            """Especificação OpenAPI em YAML.

            ---
            get:
              summary: Spec OpenAPI (YAML)
              tags: [Infra]
              responses:
                200:
                  description: Documento OpenAPI 3.0.3
                  content:
                    application/yaml:
                      schema: {type: string}
            """
            return Response(spec.to_yaml(), mimetype="application/yaml")

    return spec