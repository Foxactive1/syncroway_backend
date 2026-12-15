from apispec import APISpec
from apispec.ext.marshmallow import MarshmallowPlugin
from apispec_webframeworks.flask import FlaskPlugin

def register_openapi(app):
    spec = APISpec(
        title="SyncroWay API",
        version="1.0.0",
        openapi_version="3.0.3",
        plugins=[FlaskPlugin(), MarshmallowPlugin()],
        info={"description": "API do marketplace SyncroWay"},
        servers=[{"url": "/api"}],
    )

    # Registra todas as rotas que tenham docstring YAML
    with app.test_request_context():
        for rule in app.url_map.iter_rules():
            if rule.endpoint.startswith("api."):
                view = app.view_functions[rule.endpoint]
                if view.__doc__:
                    spec.path(view=view)

    # Expõe a spec em /api/openapi.json
    @app.route("/api/openapi.json")
    def openapi_spec():
        return spec.to_dict()

    return spec