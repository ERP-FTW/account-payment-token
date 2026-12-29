import unittest
from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestMarkupExemptionToggle(AccountTestInvoicingCommon):
    """AC-1 through AC-5: a default-off, per-payment-method exemption that
    only the staff "Charge with Saved Card" wizard consults, based on the
    SELECTED TOKEN's own payment method.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.other_method = cls.env.ref('payment.payment_method_unknown')
        cls.fee_product = cls.env['product.product'].create({
            'name': 'AC Card Surcharge (2.00%)', 'type': 'service', 'taxes_id': False,
        })
        # Both methods carry the SAME 2% fee configuration; only the new
        # exemption flag differs between them for the toggle/switch checks.
        for method in (cls.card, cls.other_method):
            method.write({'markup_percent': 2.0, 'markup_product_id': cls.fee_product.id})

        cls.provider = cls.env['payment.provider'].create({
            'name': 'AC Synthetic checkout',
            'code': 'none',
            'state': 'test',
            'is_published': True,
        })
        cls.invoice = cls._create_invoice(
            partner_id=cls.partner_a.id,
            invoice_line_ids=[cls._prepare_invoice_line(price_unit=10.0, tax_ids=[])],
            post=True,
        )
        cls.token_off = cls.env['payment.token'].create({
            'provider_id': cls.provider.id,
            'payment_method_id': cls.card.id,
            'partner_id': cls.partner_a.id,
            'provider_ref': 'AC-OFF/1',
            'payment_details': 'Card •••• 0001',
        })
        cls.token_on = cls.env['payment.token'].create({
            'provider_id': cls.provider.id,
            'payment_method_id': cls.other_method.id,
            'partner_id': cls.partner_a.id,
            'provider_ref': 'AC-ON/1',
            'payment_details': 'Card •••• 0002',
        })

    def _wizard(self, token):
        return self.env['account.invoice.token.wizard'].create({
            'invoice_id': self.invoice.id,
            'token_id': token.id,
            'amount': self.invoice.amount_residual,
        })

    # --- AC-1: default-off checkbox beside markup_percent -------------------

    def test_exemption_defaults_off_for_new_and_existing_methods(self):
        self.assertFalse(self.card.markup_exemption)
        self.assertFalse(self.other_method.markup_exemption)
        new_method = self.env['payment.method'].create({'name': 'AC fresh method', 'code': 'ac_fresh'})
        self.assertFalse(
            new_method.markup_exemption,
            'A newly created payment method must start with the exemption off.',
        )

    def test_exemption_field_is_placed_beside_markup_percent_on_the_form(self):
        view = self.env['payment.method'].get_view(view_type='form')
        arch = view['arch']
        self.assertIn('markup_percent', arch)
        self.assertIn('markup_exemption', arch)
        self.assertLess(
            arch.index('markup_percent'), arch.index('markup_exemption'),
            'markup_exemption must render right after markup_percent on the compiled form.',
        )

    # --- AC-2 / AC-3: the context hook the wizard calls ---------------------

    def test_hook_off_keeps_the_fee_context_unset(self):
        wizard = self._wizard(self.token_off)
        self.assertEqual(
            wizard._invoice_token_charge_context(self.token_off), {},
            'Exemption off on the selected token\'s method: no skip_payment_markup, '
            'so account_payment_markup applies its configured 2% fee like any charge.',
        )

    def test_hook_on_sets_skip_payment_markup(self):
        self.other_method.markup_exemption = True
        wizard = self._wizard(self.token_on)
        self.assertEqual(
            wizard._invoice_token_charge_context(self.token_on), {'skip_payment_markup': True},
        )
        self.other_method.markup_exemption = False

    # --- AC-2 / AC-3, end to end through account_payment_markup -------------

    def test_amount_off_is_10_20_amount_on_is_10_00(self):
        """Direct proof of the computed invoice amount for both settings,
        using the same context hook account_payment_markup's create()
        override actually inspects (no gateway send involved).
        """
        self.other_method.markup_exemption = True
        try:
            for token, expected in ((self.token_off, 10.20), (self.token_on, 10.0)):
                with self.subTest(token=token.provider_ref, expected=expected):
                    wizard = self._wizard(token)
                    ctx = wizard._invoice_token_charge_context(token)
                    tx = self.env['payment.transaction'].sudo().with_context(**ctx).create({
                        'provider_id': self.provider.id,
                        'payment_method_id': token.payment_method_id.id,
                        'token_id': token.id,
                        'partner_id': self.invoice.partner_id.id,
                        'amount': wizard.amount,
                        'currency_id': self.invoice.currency_id.id,
                        'operation': 'online_token',
                    })
                    self.assertEqual(tx.amount, expected)
        finally:
            self.other_method.markup_exemption = False

    # --- AC-3 continued: selected-token switch is not sticky -----------------

    def test_switching_the_selected_token_switches_the_outcome(self):
        """The SAME wizard, pointed at a different token whose payment
        method has a different exemption setting, must not reuse the
        previous token's resolved context (no provider-level or stale
        caching of the exemption decision).
        """
        self.other_method.markup_exemption = True
        try:
            wizard = self._wizard(self.token_off)
            self.assertEqual(wizard._invoice_token_charge_context(self.token_off), {})
            wizard.token_id = self.token_on
            self.assertEqual(
                wizard._invoice_token_charge_context(wizard.token_id),
                {'skip_payment_markup': True},
            )
        finally:
            self.other_method.markup_exemption = False

    # --- AC-4 / AC-5: portal/non-wizard paths never consult this field -------

    def test_non_wizard_charge_ignores_the_exemption_both_ways(self):
        """A plain payment.transaction.create() (what portal/online checkout
        and any other caller use) never looks at markup_exemption, in either
        position, and always carries the configured fee -- the backend
        wizard's own skip_payment_markup exemption is the only thing that
        can waive it, and only this wizard sets it.
        """
        self.other_method.markup_exemption = True
        try:
            for method, label in ((self.card, 'off'), (self.other_method, 'on')):
                with self.subTest(method=label):
                    tx = self.env['payment.transaction'].create({
                        'provider_id': self.provider.id,
                        'payment_method_id': method.id,
                        'partner_id': self.partner_a.id,
                        'amount': 10.0,
                        'currency_id': self.invoice.currency_id.id,
                        'operation': 'online_token',
                    })
                    self.assertEqual(
                        tx.amount, 10.20,
                        f'Non-wizard charge through the exemption-{label} method must still '
                        'carry the configured fee: only the staff wizard can exempt it.',
                    )
        finally:
            self.other_method.markup_exemption = False


@tagged('post_install', '-at_install')
class TestDemoInvoiceTokenMarkup(AccountTestInvoicingCommon):
    def test_demo_provider_charges_and_reconciles_with_either_setting(self):
        method = self.env.ref('payment_demo.payment_method_demo', raise_if_not_found=False)
        if not method:
            self.skipTest('Optional standard Demo payment provider is not installed')
        bank = self.company_data['default_journal_bank']
        provider = self.env['payment.provider'].create({
            'name': 'Demo token test', 'code': 'demo', 'state': 'test',
            'company_id': self.env.company.id, 'journal_id': bank.id,
            'payment_method_ids': [(6, 0, method.ids)],
        })
        bank.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == provider
        ).payment_account_id = self.company_data['default_account_assets']
        fee = self.env['product.product'].create({
            'name': 'Invoice fee', 'type': 'service', 'taxes_id': False,
        })
        method.write({'markup_percent': 2, 'markup_product_id': fee.id})
        token = self.env['payment.token'].create({
            'provider_id': provider.id, 'payment_method_id': method.id, 'partner_id': self.partner_a.id,
            'provider_ref': 'demo-invoice-token', 'payment_details': '1234', 'demo_simulated_state': 'done',
        })
        for exempt, total in ((False, 10.20), (True, 10.00)):
            with self.subTest(exempt=exempt):
                method.markup_exemption = exempt
                invoice = self._create_invoice(
                    partner_id=self.partner_a.id, post=True,
                    invoice_line_ids=[self._prepare_invoice_line(price_unit=10, tax_ids=[])])
                self.env['account.invoice.token.wizard'].create({
                    'invoice_id': invoice.id, 'amount': 10, 'token_id': token.id,
                }).action_charge_with_token()
                tx = invoice.transaction_ids
                self.assertEqual(len(tx), 1)
                self.assertEqual((tx.state, tx.amount, tx.payment_id.amount), ('done', total, total))
                self.assertEqual((invoice.amount_total, invoice.amount_residual), (total, 0))
                self.assertEqual(len(invoice.invoice_line_ids.filtered(lambda line: line.product_id == fee)),
                                 0 if exempt else 1)


@tagged('post_install', '-at_install')
class TestMarkupExemptionToggleFullWizard(AccountTestInvoicingCommon):
    """End-to-end confirmation through the real wizard action and a mocked
    CardPointe gateway (no live network/sandbox call), mirroring
    ``payment_token_invoice``'s own ``test_wizard_markup_exemption``
    fixture. Skips cleanly when ``payment_cardpointe`` is not installed
    alongside this bridge.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        installed = cls.env['ir.module.module'].sudo().search([
            ('name', 'in', ['payment_cardpointe', 'account_payment_markup', 'payment_token_invoice_markup']),
            ('state', '=', 'installed'),
        ])
        if len(installed) < 3:
            raise unittest.SkipTest(
                'payment_cardpointe, account_payment_markup and payment_token_invoice_markup '
                'must all be installed; this fixture proves the real wizard path end to end '
                'and has nothing to test without all three.'
            )
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.fee_product = cls.env['product.product'].create({
            'name': 'AC-full Card Surcharge (2.00%)', 'type': 'service', 'taxes_id': False,
        })
        cls.card.write({'markup_percent': 2.0, 'markup_product_id': cls.fee_product.id, 'markup_exemption': False})
        cls.provider = cls.env['payment.provider'].create({
            'name': 'AC-full Synthetic CardPointe checkout',
            'code': 'cardpointe',
            'state': 'test',
            'is_published': True,
            'cardpointe_mid': 'LAB-NONROUTABLE-ACFULL',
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
            'provider_ref': 'ACFULL-PROF/1',
            'payment_details': 'Card •••• 4242',
        })

    def _invoice(self):
        return self._create_invoice(
            partner_id=self.partner_a.id,
            invoice_line_ids=[self._prepare_invoice_line(price_unit=10.0, tax_ids=[])],
            post=True,
        )

    def _gateway_reply(self, calls):
        def reply(method, endpoint, payload=None):
            calls.append({'amount': payload['amount']})
            return {'ok': True, 'data': {
                'respstat': 'A', 'retref': 'ACFULL-RETREF', 'amount': payload['amount'],
                'orderid': payload['orderid'], 'merchid': payload['merchid'],
            }}
        return reply

    def test_exemption_off_charges_10_20(self):
        self.card.markup_exemption = False
        invoice = self._invoice()
        wizard = self.env['account.invoice.token.wizard'].create({
            'invoice_id': invoice.id, 'token_id': self.token.id, 'amount': invoice.amount_residual,
        })
        calls = []
        with patch.object(type(self.provider), '_cp_online_request', side_effect=self._gateway_reply(calls)):
            wizard.action_charge_with_token()
        self.assertEqual(calls[0]['amount'], '10.20')
        tx = invoice.transaction_ids
        self.assertEqual(tx.amount, 10.20)
        self.assertEqual(tx.markup_amount, 0.20)

    def test_exemption_on_charges_10_00(self):
        self.card.markup_exemption = True
        try:
            invoice = self._invoice()
            wizard = self.env['account.invoice.token.wizard'].create({
                'invoice_id': invoice.id, 'token_id': self.token.id, 'amount': invoice.amount_residual,
            })
            calls = []
            with patch.object(type(self.provider), '_cp_online_request', side_effect=self._gateway_reply(calls)):
                wizard.action_charge_with_token()
            self.assertEqual(calls[0]['amount'], '10.00')
            tx = invoice.transaction_ids
            self.assertEqual(tx.amount, 10.0)
            self.assertFalse(tx.markup_amount)
        finally:
            self.card.markup_exemption = False
