import pytest
import test_sprint2 as fixtures
from app.extensions import db
from app.models import MediaAsset, MediaAssetUsage, Product


@pytest.fixture
def case():
    c = fixtures.Sprint2TestCase(methodName='runTest'); c.setUp()
    yield c
    c.tearDown()


BASE = '/api/admin/media-assets'
PAYLOAD = {
    'name': 'Foto Produto',
    'image_url': 'https://cdn.example.test/foto.jpg',
    'category': 'produto',
    'license': 'propria',
    'tags': ['catalogo'],
    'alt_text': 'Foto do produto',
    'is_default': False,
}


def _create(case, headers, **over):
    r = case.client.post(BASE, json={**PAYLOAD, **over}, headers=headers)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def test_admin_create_and_list(case):
    a = case.auth('admin@test.local')
    asset = _create(case, a)
    assert asset['slug'] == 'foto-produto'
    assert asset['created_by'] == case.admin_id
    # Slug repetido ganha sufixo, não erro.
    assert _create(case, a)['slug'] == 'foto-produto-2'
    r = case.client.get(BASE + '?q=foto', headers=a)
    assert r.status_code == 200
    assert len(r.get_json()) == 2
    # URL inválida é rejeitada.
    r = case.client.post(BASE, json={**PAYLOAD, 'image_url': 'ftp://x/y.jpg'},
                         headers=a)
    assert r.status_code == 400


def test_non_admin_forbidden(case):
    customer = case.auth('cliente@test.local')
    assert case.client.get(BASE, headers=customer).status_code == 403
    assert case.client.post(BASE, json=PAYLOAD,
                            headers=customer).status_code == 403
    assert case.client.get(BASE).status_code == 401


def test_usages_apply_image_and_patch_propagates(case):
    a = case.auth('admin@test.local')
    asset = _create(case, a)
    r = case.client.post(f"{BASE}/{asset['id']}/usages", headers=a, json={
        'entity_type': 'product', 'entity_id': case.product_id,
        'role': 'primary',
    })
    assert r.status_code == 201, r.get_json()
    assert r.get_json()['entity_image_url'] == PAYLOAD['image_url']
    with case.app.app_context():
        assert db.session.get(Product, case.product_id).image_url == \
            PAYLOAD['image_url']
    # Re-vincular o mesmo papel é upsert (200, um vínculo só).
    r = case.client.post(f"{BASE}/{asset['id']}/usages", headers=a, json={
        'entity_type': 'product', 'entity_id': case.product_id,
        'role': 'primary',
    })
    assert r.status_code == 200
    with case.app.app_context():
        assert MediaAssetUsage.query.count() == 1
    # PATCH da URL propaga para o produto vinculado.
    new_url = 'https://cdn.example.test/foto-nova.jpg'
    r = case.client.patch(f"{BASE}/{asset['id']}", headers=a,
                          json={'image_url': new_url})
    assert r.status_code == 200
    with case.app.app_context():
        assert db.session.get(Product, case.product_id).image_url == new_url
    # Entidade inexistente / tipo inválido.
    r = case.client.post(f"{BASE}/{asset['id']}/usages", headers=a, json={
        'entity_type': 'product', 'entity_id': 999999, 'role': 'primary'})
    assert r.status_code == 404
    r = case.client.post(f"{BASE}/{asset['id']}/usages", headers=a, json={
        'entity_type': 'user', 'entity_id': case.admin_id, 'role': 'primary'})
    assert r.status_code == 400


def test_patch_is_default_and_delete_archives(case):
    a = case.auth('admin@test.local')
    asset = _create(case, a)
    r = case.client.patch(f"{BASE}/{asset['id']}", headers=a,
                          json={'is_default': True})
    assert r.status_code == 200 and r.get_json()['is_default'] is True
    r = case.client.delete(f"{BASE}/{asset['id']}", headers=a)
    assert r.status_code == 200 and r.get_json()['active'] is False
    with case.app.app_context():
        assert db.session.get(MediaAsset, asset['id']).active is False
    assert case.client.get(BASE, headers=a).get_json() == []


def test_health_reports_commit(case, monkeypatch):
    monkeypatch.setenv('RENDER_GIT_COMMIT', 'abc123')
    body = case.client.get('/api/health').get_json()
    assert body['status'] == 'ok' and body['commit'] == 'abc123'
    monkeypatch.delenv('RENDER_GIT_COMMIT')
    assert case.client.get('/api/health').get_json()['commit'] is None
