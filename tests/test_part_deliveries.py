import unittest
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from database.database_models import InventoryActions, OrderStatus
from routers.orders import delete_delivery, record_delivery, update_order_status
from schemas.pydantic_models import DeliveryItemInput, RecordDeliveryRequest


def _make_item(quantity_kg, delivered_kg=0, product_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        order_id=None,
        product_id=product_id or uuid.uuid4(),
        quantity_kg=Decimal(str(quantity_kg)),
        delivered_kg=Decimal(str(delivered_kg)),
        unit="kg",
    )


class PartDeliveryTests(unittest.TestCase):
    def test_rejects_delivery_exceeding_remaining(self):
        order_id = uuid.uuid4()
        item = _make_item("10.00", "4.00")
        order = SimpleNamespace(id=order_id, order_number="ORD-1", order_status=OrderStatus.PARTIAL)

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = order
        db.query.return_value.filter.return_value.all.return_value = [item]

        payload = RecordDeliveryRequest(
            items=[DeliveryItemInput(order_item_id=item.id, quantity_kg=Decimal("7.00"))],
            note="2nd lot",
        )
        with self.assertRaises(HTTPException) as ctx:
            record_delivery(order_id, payload, db=db, current_user={"sub": str(uuid.uuid4())})
        self.assertEqual(ctx.exception.status_code, 409)

    def test_rejects_cancel_on_partial_order(self):
        order_id = uuid.uuid4()
        order = SimpleNamespace(
            id=order_id,
            order_number="ORD-2",
            order_status=OrderStatus.PARTIAL,
            amount_paid=Decimal("0.00"),
        )
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = order

        with self.assertRaises(HTTPException) as ctx:
            update_order_status(order_id, {"status": "CANCELLED"}, db=db, current_user={"sub": str(uuid.uuid4())})
        self.assertEqual(ctx.exception.status_code, 409)

    def test_rejects_delete_delivery_when_fulfilled(self):
        order_id = uuid.uuid4()
        order = SimpleNamespace(id=order_id, order_number="ORD-3", order_status=OrderStatus.FULFILLED)
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = order

        with self.assertRaises(HTTPException) as ctx:
            delete_delivery(order_id, uuid.uuid4(), db=db, current_user={"sub": str(uuid.uuid4())})
        self.assertEqual(ctx.exception.status_code, 409)

    @patch("routers.orders._deliveries_payload", return_value=[])
    @patch("routers.orders._sync_delivery_state")
    def test_delete_delivery_restores_stock(self, mock_sync, _mock_payload):
        order_id = uuid.uuid4()
        delivery_id = uuid.uuid4()
        product_id = uuid.uuid4()
        order = SimpleNamespace(id=order_id, order_number="ORD-4", order_status=OrderStatus.PARTIAL)
        delivery = SimpleNamespace(id=delivery_id, order_id=order_id)
        di = SimpleNamespace(id=uuid.uuid4(), delivery_id=delivery_id, product_id=product_id, quantity_kg=Decimal("4.00"))

        db = MagicMock()
        db.query.return_value.filter.return_value.first.side_effect = [order, delivery]
        db.query.return_value.filter.return_value.all.return_value = [di]

        res = delete_delivery(order_id, delivery_id, db=db, current_user={"sub": str(uuid.uuid4())})
        self.assertEqual(res["message"], "Delivery removed")
        added_objs = [call.args[0] for call in db.add.call_args_list]
        self.assertTrue(any(
            getattr(o, "action", None) == InventoryActions.ADD and getattr(o, "quantity_kg", None) == Decimal("4.00")
            for o in added_objs
        ))
        mock_sync.assert_called_once_with(db, order)
