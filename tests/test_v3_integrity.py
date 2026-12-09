"""Regression tests for SyncroWay 3.0 integrity hardening."""
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import OrderItem, Product, StockMovement
from test_production_readiness import case, checkout


def test_order_item_type_must_match_foreign_key(case):
    _, order_id = checkout(case)
    with case.app.app_context():
        invalid_item = OrderItem(
            order_id=order_id,
            product_id=case.product_id,
            service_id=None,
            item_name="Produto incompatível",
            item_type="service",
            quantity=1,
            unit_price=Decimal("100.00"),
            total_price=Decimal("100.00"),
        )
        db.session.add(invalid_item)
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()


def test_inventory_ledger_is_not_deleted_with_product(case):
    _, _ = checkout(case)
    with case.app.app_context():
        product = db.session.get(Product, case.product_id)
        movement_ids = [movement.id for movement in product.stock_movements]
        assert movement_ids

        db.session.delete(product)
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()

        assert db.session.get(Product, case.product_id) is not None
        assert StockMovement.query.filter(StockMovement.id.in_(movement_ids)).count() == len(movement_ids)
