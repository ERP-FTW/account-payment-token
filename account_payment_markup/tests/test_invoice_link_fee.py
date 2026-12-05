import secrets
import unittest
from unittest.mock import patch

from odoo import Command
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestInvoiceLinkFee(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        view = cls.env.ref('payment_cardpointe.inline_form', raise_if_not_found=False)
        if not view:
            raise unittest.SkipTest('The optional CardPointe provider is required for these gateway cases.')
        cls.card = cls.env.ref('payment.payment_method_card')
        bank = cls.company_data['default_journal_bank']
        cls.provider = cls.env['payment.provider'].create({
            'name': 'Test online fee', 'code': 'cardpointe', 'state': 'test',
            'cardpointe_mid': 'LAB-NONROUTABLE', 'journal_id': bank.id,
            'inline_form_view_id': view.id, 'allow_tokenization': True,
            'cardpointe_api_base': 'https://fts-uat.cardconnect.com/cardconnect/rest/',
            'cardpointe_tokenizer_url': 'https://fts-uat.cardconnect.com/itoke/ajax-tokenizer.html',
            'payment_method_ids': [Command.set(cls.card.ids)],
        })
        cls.provider._activate_default_pms()
        bank.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == cls.provider
        ).payment_account_id = cls.company_data['default_account_assets']
        cls.fee = cls.env['product.product'].create({
            'name': 'Card fee', 'type': 'service', 'taxes_id': [Command.clear()],
        })
        cls.card.write({'markup_percent': 2, 'markup_product_id': cls.fee.id})
        cls.token = cls.env['payment.token'].create({
            'provider_id': cls.provider.id, 'payment_method_id': cls.card.id,
            'partner_id': cls.partner_a.id, 'provider_ref': 'TEST-PROFILE/1', 'payment_details': '1234',
        })

    def _pay(self, invoice, operation, order=None):
        values = {
            'operation': operation, 'amount': 50, 'currency_id': invoice.currency_id.id,
            'partner_id': self.partner_a.id, 'provider_id': self.provider.id,
            'payment_method_id': self.card.id, 'token_id': self.token.id if operation == 'online_token' else False,
        }
        # The sale link supplies just sale_order_ids. The invoice link supplies just invoice_ids.
        if order:
            values['sale_order_ids'] = [Command.set(order.ids)]
        else:
            values['invoice_ids'] = [Command.set(invoice.ids)]
        tx = self.env['payment.transaction'].create(values)
        self.assertEqual(tx.markup_invoice_id, invoice)

        def approve(method, endpoint, payload):
            self.assertEqual((method, endpoint, payload['amount']), ('PUT', 'auth', '51.00'))
            return {'ok': True, 'data': {
                'respstat': 'A', 'amount': payload['amount'], 'merchid': payload['merchid'],
                'orderid': payload['orderid'], 'retref': 'TEST-' + tx.reference,
            }}

        with patch.object(type(self.provider), '_cp_online_request', side_effect=approve) as gateway:
            if operation == 'online_token':
                tx._charge_with_token()
            else:
                tx._cp_process(secrets.token_hex(16))
            if operation == 'online_token':
                # A carried-forward transaction can retain just the native invoice link.
                tx.markup_invoice_id = False
            tx._post_process()
            payment = tx.payment_id
            tx._post_process()
            gateway.assert_called_once()
        fee_lines = invoice.invoice_line_ids.filtered(lambda line: line.product_id == self.fee)
        self.assertEqual(len(fee_lines), 1)
        self.assertEqual(fee_lines, tx.markup_invoice_line_id)
        self.assertEqual((fee_lines.price_total, invoice.amount_total, invoice.amount_residual), (1, 51, 0))
        self.assertEqual((tx.state, tx.amount, tx.payment_id, payment.amount), ('done', 51, payment, 51))
        self.assertEqual(tx.invoice_ids, invoice)
        self.assertFalse(tx.markup_fee_move_id)
        receivable = payment.move_id.line_ids.filtered(lambda line: line.account_type == 'asset_receivable')
        self.assertTrue(receivable)
        self.assertTrue(all(receivable.mapped('reconciled')))
        if order:
            self.assertEqual(fee_lines.sale_line_ids, order.order_line.filtered(lambda line: line.product_id == self.fee))
            self.assertEqual(fee_lines.sale_line_ids.qty_invoiced, 1)

    def test_posted_invoice_link_new_card_and_saved_token(self):
        for operation in ('online_direct', 'online_token'):
            with self.subTest(operation=operation):
                invoice = self._create_invoice(
                    partner_id=self.partner_a.id, post=True,
                    invoice_line_ids=[self._prepare_invoice_line(price_unit=50, tax_ids=[])])
                self._pay(invoice, operation)

    def test_order_link_with_existing_draft_or_posted_invoice(self):
        if 'sale.order' not in self.env:
            self.skipTest('Sales is optional')
        item = self.env['product.product'].create({
            'name': 'Invoiced service', 'type': 'service', 'invoice_policy': 'order', 'taxes_id': [Command.clear()],
        })
        for posted in (False, True):
            with self.subTest(posted=posted):
                order = self.env['sale.order'].create({
                    'partner_id': self.partner_a.id,
                    'order_line': [Command.create({'product_id': item.id, 'product_uom_qty': 1, 'price_unit': 50})],
                })
                order.action_confirm()
                invoice = order._create_invoices()
                if posted:
                    invoice.action_post()
                # The original invoice still exists when another sale line becomes invoiceable.
                order.write({'order_line': [Command.create({'product_id': item.id, 'product_uom_qty': 1, 'price_unit': 5})]})
                self.assertNotEqual(order.invoice_status, 'invoiced')
                self._pay(invoice, 'online_direct', order)
