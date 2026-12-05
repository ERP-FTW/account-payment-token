from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestButtonVisibility(AccountTestInvoicingCommon):

    def test_only_posted_customer_invoice_with_balance_and_active_customer_token(self):
        company = self.env.company
        provider = self.env['payment.provider'].create({'name': 'Test provider', 'code': 'none', 'company_id': company.id})
        card = self.env.ref('payment.payment_method_card')
        contact = self.env['res.partner'].create({'name': 'Billing contact', 'parent_id': self.partner_a.id})
        invoice = self._create_invoice(partner_id=contact.id,
            invoice_line_ids=[self._prepare_invoice_line(price_unit=50, tax_ids=[])])
        token = self.env['payment.token'].create({
            'provider_id': provider.id, 'payment_method_id': card.id, 'partner_id': self.partner_b.id,
            'provider_ref': 'test-token', 'payment_details': '1234',
        })
        self.assertFalse(invoice.can_charge_saved_card)
        invoice.action_post()
        self.assertFalse(invoice.can_charge_saved_card)
        with self.assertRaises(UserError):
            invoice.action_open_token_payment_wizard()
        token.partner_id = self.partner_a
        self.assertTrue(invoice.can_charge_saved_card)
        self.assertEqual(invoice.action_open_token_payment_wizard()['context']['default_invoice_id'], invoice.id)
        bank = self.company_data['default_journal_bank']
        method_line = bank.inbound_payment_method_line_ids.filtered(lambda line: line.code == 'manual')[:1]
        method_line.payment_account_id = self.company_data['default_account_assets']
        register = self.env['account.payment.register'].with_context(active_model='account.move', active_ids=invoice.ids)
        for amount, visible in ((20, True), (30, False)):
            register.create({'journal_id': bank.id, 'payment_method_line_id': method_line.id,
                             'amount': amount})._create_payments()
            self.assertEqual(invoice.can_charge_saved_card, visible)
        second = self._create_invoice(partner_id=contact.id, post=True,
            invoice_line_ids=[self._prepare_invoice_line(price_unit=50, tax_ids=[])])
        self.assertTrue(second.can_charge_saved_card)
        token.active = False
        self.assertFalse(second.can_charge_saved_card)
