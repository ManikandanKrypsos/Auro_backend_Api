from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import InventoryItem, Supplier


class PurchaseOrderOptionalSupplierTests(APITestCase):
    """supplier_id is optional on purchase orders: create, list, view, send and receive without one."""

    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(username='po_admin', email='po_admin@example.test',
                                              password='unused-test-pw', role='admin')
        self.client.force_authenticate(self.admin)
        self.item = InventoryItem.objects.create(name='Gauze', unit='pcs', cost_per_unit=2)
        self.supplier = Supplier.objects.create(name='Acme')

    def _create(self, **extra):
        body = {'lines': [{'inventory_item_id': self.item.id, 'quantity_ordered': 5}], **extra}
        return self.client.post('/api/purchase-orders/', body, format='json')

    def test_create_without_supplier(self):
        r = self._create()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(r.data['supplier_id'])
        self.assertIsNone(r.data['supplier_name'])

    def test_create_with_null_supplier(self):
        r = self._create(supplier_id=None)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(r.data['supplier_id'])

    def test_unknown_supplier_still_rejected(self):
        r = self._create(supplier_id=999999)
        self.assertEqual(r.status_code, 400)
        self.assertIn('supplier_id', r.data)

    def test_create_with_supplier_unchanged(self):
        r = self._create(supplier_id=self.supplier.id)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['supplier_name'], 'Acme')

    def test_list_detail_and_filter(self):
        no_sup = self._create().data['id']
        with_sup = self._create(supplier_id=self.supplier.id).data['id']
        r = self.client.get('/api/purchase-orders/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual({po['id'] for po in r.data}, {no_sup, with_sup})
        r = self.client.get('/api/purchase-orders/?supplier_id=none')
        self.assertEqual([po['id'] for po in r.data], [no_sup])
        r = self.client.get('/api/purchase-orders/?search=Acme')
        self.assertEqual([po['id'] for po in r.data], [with_sup])
        r = self.client.get(f'/api/purchase-orders/{no_sup}/')
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.data['supplier_name'])

    def test_send_and_receive_without_supplier(self):
        po = self._create().data
        r = self.client.patch(f'/api/purchase-orders/{po["id"]}/', {'status': 'sent'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        r = self.client.post(f'/api/purchase-orders/{po["id"]}/receive/',
                             {'lines': [{'line_id': po['lines'][0]['id'], 'quantity': 5}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['status'], 'received')
        self.item.refresh_from_db()
        self.assertEqual(self.item.current_stock, 5)

    def test_draft_supplier_can_be_removed(self):
        po = self._create(supplier_id=self.supplier.id).data
        r = self.client.patch(f'/api/purchase-orders/{po["id"]}/', {'supplier_id': None}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['supplier_id'])
