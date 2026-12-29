from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged('post_install', '-at_install')
class TestPartialInvoiceFee(AccountTestInvoicingCommon):

    def test_changed_balance_refuses_stale_amount_and_allows_remaining_balance(self):
        invoice = self._create_invoice(
            partner_id=self.partner_a.id, post=True,
            invoice_line_ids=[self._prepare_invoice_line(price_unit=100, tax_ids=[])])
        fee_product = self.env['product.product'].create({
            'name': 'Manual fee', 'type': 'service', 'taxes_id': False,
        })
        method = self.env.ref('payment.payment_method_card')
        method.write({'markup_percent': 2, 'markup_product_id': fee_product.id})
        provider = self.env['payment.provider'].create({'name': 'Manual fee test', 'code': 'none'})
        values = {
            'provider_id': provider.id, 'payment_method_id': method.id, 'partner_id': self.partner_a.id,
            'currency_id': invoice.currency_id.id, 'invoice_ids': [(6, 0, invoice.ids)],
            'operation': 'online_direct',
        }
        transactions = self.env['payment.transaction'].with_context(starting_payment_authorization=True)
        stale = transactions.create(dict(values, amount=100))
        bank = self.company_data['default_journal_bank']
        method_line = bank.inbound_payment_method_line_ids.filtered(lambda line: line.code == 'manual')[:1]
        method_line.payment_account_id = self.company_data['default_account_assets']
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoice.ids,
        ).create({'journal_id': bank.id, 'payment_method_line_id': method_line.id, 'amount': 40})._create_payments()
        self.assertEqual(invoice.amount_residual, 60)
        with self.assertRaises(UserError):
            stale._set_pending()
        self.assertEqual(stale.state, 'draft')
        current = transactions.create(dict(values, amount=60))
        current._set_pending()
        self.assertEqual((current.state, current.amount), ('pending', 61.20))
        self.assertEqual(invoice.amount_residual, 60)
