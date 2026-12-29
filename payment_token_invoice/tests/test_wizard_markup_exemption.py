import unittest
from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestWizardMarkupExemption(AccountTestInvoicingCommon):
    """AC-1: the staff-only "Charge with Saved Card" wizard charges the exact
    posted-invoice amount with NO disclosed checkout fee, even when the
    payment method is configured with one -- because this backend route has
    no checkout screen to disclose a fee on. This exercises the real wizard
    (``action_charge_with_token``), not a direct ``skip_payment_markup``
    context-flag call: ``account_payment_markup``'s own test class covers the
    context-flag mechanics in isolation; this one proves the wizard actually
    sets it.

    Needs both ``payment_cardpointe`` (the gateway behind the saved token)
    and ``account_payment_markup`` (the checkout fee) installed together;
    skips cleanly in any isolated single-module run, matching the existing
    ``payment_token_invoice`` CardPointe fixture's convention.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        installed = cls.env['ir.module.module'].sudo().search([
            ('name', 'in', ['payment_cardpointe', 'account_payment_markup']),
            ('state', '=', 'installed'),
        ])
        if len(installed) < 2:
            raise unittest.SkipTest(
                "payment_cardpointe and account_payment_markup must both be "
                "installed; this fixture proves the backend wizard's fee "
                "exemption against a real CardPointe-backed charge and has "
                "nothing to test without either one."
            )
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.fee_product = cls.env['product.product'].create({
            'name': 'AC-1 Card Surcharge (2.00%)', 'type': 'service', 'taxes_id': False,
        })
        cls.card.write({'markup_percent': 2.0, 'markup_product_id': cls.fee_product.id})
        # With the optional bridge, this fees-off case is an explicit method choice.
        if 'markup_exemption' in cls.card._fields:
            cls.card.markup_exemption = True
        cls.provider = cls.env['payment.provider'].create({
            'name': 'AC-1 Synthetic CardPointe checkout',
            'code': 'cardpointe',
            'state': 'test',
            'is_published': True,
            'cardpointe_mid': 'LAB-NONROUTABLE-AC1',
            'cardpointe_api_base': 'https://fts-uat.cardconnect.com/cardconnect/rest/',
            'cardpointe_tokenizer_url': 'https://fts-uat.cardconnect.com/itoke/ajax-tokenizer.html',
            'inline_form_view_id': cls.env.ref('payment_cardpointe.inline_form').id,
            'payment_method_ids': [(6, 0, [cls.card.id])],
            'allow_tokenization': True,
            'company_id': cls.env.company.id,
        })
        cls.provider._activate_default_pms()
        cls.token = cls.env['payment.token'].create({
            'provider_id': cls.provider.id,
            'payment_method_id': cls.card.id,
            'partner_id': cls.partner_a.id,
            'provider_ref': 'AC1PROF/1',
            'payment_details': 'Card •••• 4242',
        })
        cls.invoice = cls._create_invoice(
            partner_id=cls.partner_a.id,
            invoice_line_ids=[cls._prepare_invoice_line(price_unit=10.0, tax_ids=[])],
            post=True,
        )
        # An ordinary "billing user": account.group_account_invoice
        # (Invoicing/Billing) only, deliberately NOT base.group_system/Administrator.
        cls.billing_user = cls.env['res.users'].create({
            'name': 'AC-1 Billing-only operator',
            'login': 'ac1-billing-operator',
            'group_ids': [(6, 0, [cls.env.ref('account.group_account_invoice').id])],
        })
        assert not cls.billing_user.has_group('base.group_system')

    def _gateway_reply(self, calls):
        def reply(method, endpoint, payload=None):
            calls.append({'method': method, 'endpoint': endpoint, 'amount': payload['amount']})
            data = {'respstat': 'A', 'retref': 'AC1-RETREF', 'amount': payload['amount'],
                    'orderid': payload['orderid'], 'merchid': payload['merchid']}
            return {'ok': True, 'data': data}
        return reply

    def test_wizard_charges_the_invoice_amount_without_the_configured_markup(self):
        wizard = self.env['account.invoice.token.wizard'].with_user(self.billing_user).create({
            'invoice_id': self.invoice.id,
            'token_id': self.token.id,
            'amount': self.invoice.amount_residual,
        })
        calls = []
        with patch.object(
            type(self.provider), '_cp_online_request', side_effect=self._gateway_reply(calls),
        ) as mock_call:
            wizard.action_charge_with_token()

        # Exactly one gateway authorization, for the exact invoice amount.
        self.assertEqual(mock_call.call_count, 1)
        self.assertEqual(calls[0]['amount'], '10.00')

        tx = self.invoice.transaction_ids
        self.assertEqual(len(tx), 1)
        self.assertEqual(tx.amount, 10.0)
        self.assertEqual(tx.state, 'done')
        self.assertFalse(tx.markup_amount)
        self.assertFalse(tx.markup_product_id)
        self.assertFalse(tx.markup_fee_move_id)
        self.assertFalse(tx.markup_invoice_line_id)

        # The transaction/payment are linked and for the exact amount; the
        # invoice is fully settled with no extra fee line or fee invoice.
        self.assertTrue(tx.payment_id)
        self.assertEqual(tx.payment_id.amount, 10.0)
        self.assertEqual(self.invoice.amount_residual, 0.0)
        self.assertEqual(
            self.env['account.move'].search_count([
                ('invoice_origin', '=', self.invoice.name), ('id', '!=', self.invoice.id),
            ]),
            0,
            'No separate fee invoice may be created by the backend wizard charge.',
        )

    def test_the_same_provider_and_method_still_charge_the_markup_outside_the_wizard(self):
        """Control: the configured 2% fee is NOT globally disabled -- a plain
        online_token charge against this same provider/method (no wizard, no
        ``skip_payment_markup``) must still take it."""
        tx = self.env['payment.transaction'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.card.id,
            'partner_id': self.partner_b.id,
            'amount': 10.0,
            'currency_id': self.invoice.currency_id.id,
            'operation': 'online_token',
        })
        self.assertEqual(tx.amount, 10.20)
        self.assertEqual(tx.markup_amount, 0.20)
        self.assertEqual(tx.markup_product_id, self.fee_product)
