import secrets
import unittest
from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestCardPointeInvoiceTokenCharge(AccountTestInvoicingCommon):
    """AC-3: the existing saved-card invoice wizard charges the saved CardPointe
    credential and links the resulting transaction/payment to the invoice.

    ``payment_token_invoice`` depends only on ``account``/``payment`` (it is a
    generic saved-token invoice-charge wizard); CardPointe is one possible
    provider behind a saved token, not a hard dependency. This fixture exercises
    the CardPointe integration specifically, so it needs ``payment_cardpointe``
    installed (it is, whenever the two ship together, as in this candidate's own
    lab/review runs). In ``payment_token_invoice``'s own isolated run -- where
    ``payment_cardpointe`` is absent -- it skips cleanly instead of erroring.

    Simulated gateway responses (``_cp_online_request`` is mocked): not sandbox
    processing evidence, but a deterministic proof of the wizard-to-provider
    contract (amount/currency, stored-credential use, reconciliation, and that
    an uncertain/duplicate outcome never fabricates success or a second charge).
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cardpointe_installed = bool(cls.env['ir.module.module'].sudo().search_count([
            ('name', '=', 'payment_cardpointe'), ('state', '=', 'installed'),
        ]))
        if not cardpointe_installed:
            raise unittest.SkipTest(
                "payment_cardpointe is not installed; this fixture exercises "
                "the CardPointe-specific saved-card invoice charge and has "
                "nothing to test without that provider module."
            )
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.provider = cls.env['payment.provider'].create({
            'name': 'Synthetic CardPointe checkout',
            'code': 'cardpointe',
            'state': 'test',
            'is_published': True,
            'cardpointe_mid': 'LAB-NONROUTABLE',
            'cardpointe_api_base': 'https://fts-uat.cardconnect.com/cardconnect/rest/',
            'cardpointe_tokenizer_url': 'https://fts-uat.cardconnect.com/itoke/ajax-tokenizer.html',
            'inline_form_view_id': cls.env.ref('payment_cardpointe.inline_form').id,
            'payment_method_ids': [(6, 0, [cls.card.id])],
            'allow_tokenization': True,
            'company_id': cls.env.company.id,
        })
        cls.provider._activate_default_pms()
        cls.token_a = cls.env['payment.token'].create({
            'provider_id': cls.provider.id,
            'payment_method_id': cls.card.id,
            'partner_id': cls.partner_a.id,
            'provider_ref': 'PROF123/1',
            'payment_details': 'Card •••• 1111',
        })
        cls.invoice = cls._create_invoice(
            partner_id=cls.partner_a.id,
            invoice_line_ids=[cls._prepare_invoice_line(price_unit=10.0, tax_ids=[])],
            post=True,
        )
        # An ordinary "billing user": account.group_account_invoice
        # (Invoicing/Billing) only, deliberately NOT base.group_system/Administrator.
        # payment.provider is base.group_system-only in native Odoo ACLs, so this is
        # the identity that reproduces the real AccessError this feature must not raise.
        cls.billing_user = cls.env['res.users'].create({
            'name': 'Billing-only operator',
            'login': 'cardpointe-billing-operator',
            'group_ids': [(6, 0, [cls.env.ref('account.group_account_invoice').id])],
        })
        assert not cls.billing_user.has_group('base.group_system')

    def _wizard(self, invoice=None, token=None, amount=None):
        invoice = invoice or self.invoice
        return self.env['account.invoice.token.wizard'].create({
            'invoice_id': invoice.id,
            'token_id': (token or self.token_a).id,
            'amount': amount if amount is not None else invoice.amount_residual,
        })

    def _gateway_reply(self, status='A', **changes):
        def reply(method, endpoint, payload=None):
            self.assertEqual((method, endpoint), ('PUT', 'auth'))
            self.assertEqual(payload['amount'], '10.00')
            self.assertEqual(payload['currency'], 'USD')
            self.assertEqual(payload['profile'], 'PROF123/1')
            self.assertEqual(payload['capture'], 'y')
            # Processor-supported subsequent-use indicators for this operator-triggered,
            # on-demand invoice charge: merchant-initiated (cof=M) and explicitly NOT a
            # scheduled/automated payment (cofscheduled=N) or recurring billing (ecomind
            # must not be 'R'), since this is neither a card-on-file schedule nor a
            # recurring plan.
            self.assertEqual(payload['cof'], 'M')
            self.assertEqual(payload['cofscheduled'], 'N')
            self.assertNotEqual(payload['ecomind'], 'R')
            data = {'respstat': status, 'retref': 'LAB-RETREF', 'amount': '10.00',
                    'orderid': payload['orderid'], 'merchid': payload['merchid']}
            data.update(changes)
            return {'ok': True, 'data': data}
        return reply

    # --- approved: one charge, reconciled exactly once --------------------------

    def test_approved_charge_settles_the_invoice_exactly_once(self):
        wizard = self._wizard()
        with patch.object(type(self.provider), '_cp_online_request', side_effect=self._gateway_reply()) as call:
            wizard.action_charge_with_token()

        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.invoice.amount_residual, 0.0)
        tx = self.invoice.transaction_ids
        self.assertEqual(len(tx), 1)
        self.assertEqual(tx.state, 'done')
        self.assertTrue(tx.payment_id, 'The successful transaction must be linked to an account.payment.')
        self.assertEqual(len(self.invoice._get_reconciled_payments()), 1)

    # --- an ordinary internal billing user (not System Administrator) can charge --

    def test_ordinary_billing_user_can_charge_without_admin_access(self):
        """The 'billing user' workflow: account.group_account_invoice
        only, no base.group_system. Reproduces the real AccessError on
        payment.provider that blocked every non-Administrator before the fix, by
        actually switching the acting user rather than asserting against an
        admin-privileged environment.
        """
        tokens = self.env['payment.token'].with_user(self.billing_user).with_context(invoice_token_picker=True)
        matches = tokens.name_search(
            name=self.token_a.payment_details[-4:],
            domain=[('partner_id', '=', self.invoice.partner_id.commercial_partner_id.id),
                    ('company_id', '=', self.invoice.company_id.id)])
        self.assertIn(self.token_a.id, dict(matches))
        wizard = self.env['account.invoice.token.wizard'].with_user(self.billing_user).create({
            'invoice_id': self.invoice.id, 'token_id': self.token_a.id, 'amount': self.invoice.amount_residual,
        })
        with patch.object(type(self.provider), '_cp_online_request', side_effect=self._gateway_reply()) as call:
            wizard.action_charge_with_token()  # Must not raise AccessError.

        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.invoice.amount_residual, 0.0)
        tx = self.invoice.transaction_ids
        self.assertEqual(len(tx), 1)
        self.assertEqual(tx.state, 'done')
        self.assertTrue(tx.payment_id)

    # --- declined: residual unchanged --------------------------------------------

    def test_declined_charge_leaves_the_invoice_due(self):
        wizard = self._wizard()
        with patch.object(
            type(self.provider), '_cp_online_request',
            side_effect=self._gateway_reply(status='C', respcode='05', resptext='Declined'),
        ):
            wizard.action_charge_with_token()

        self.assertEqual(self.invoice.amount_residual, 10.0)
        self.assertEqual(self.invoice.transaction_ids.state, 'error')

    # --- a different customer's or company's token is refused -------------------

    def test_token_of_a_different_customer_is_refused_by_the_provider_hook(self):
        other_token = self.env['payment.token'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.card.id,
            'partner_id': self.partner_b.id,
            'provider_ref': 'PROF999/9',
            'payment_details': 'Card •••• 9999',
        })
        tx = self.env['payment.transaction'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.card.id,
            'reference': secrets.token_hex(8),
            'amount': 10.0,
            'currency_id': self.invoice.currency_id.id,
            'partner_id': self.partner_a.id,  # The invoice's customer, not the token's.
            'token_id': other_token.id,
            'operation': 'online_token',
            'invoice_ids': [(6, 0, [self.invoice.id])],
            'company_id': self.invoice.company_id.id,
        })
        with patch.object(type(self.provider), '_cp_online_request') as call:
            tx._charge_with_token()
            call.assert_not_called()
        self.assertEqual(tx.state, 'error')
        self.assertEqual(self.invoice.amount_residual, 10.0)

    # --- duplicate / repeated resend never charges twice -------------------------

    def test_resending_an_in_flight_charge_only_inquires(self):
        wizard = self._wizard()
        first_call = {'n': 0}

        def reply(method, endpoint, payload=None):
            first_call['n'] += 1
            # Simulate an exception on send: the outcome is UNKNOWN, not a decline.
            raise ConnectionError('simulated timeout')

        with patch.object(type(self.provider), '_cp_online_request', side_effect=reply):
            wizard.action_charge_with_token()
        tx = self.invoice.transaction_ids
        self.assertEqual(tx.state, 'pending', 'An unanswered request must stay pending, never fabricate success.')
        self.assertTrue(tx.cp_order_id)
        self.assertEqual(self.invoice.amount_residual, 10.0)

        # A resend of the same transaction must resolve by inquiry, never a second auth.
        def inquire(method, endpoint, payload=None):
            self.assertEqual(method, 'GET')
            self.assertTrue(endpoint.startswith('inquireByOrderid/'))
            return {'ok': True, 'data': {
                'respstat': 'A', 'retref': 'LAB-RETREF', 'amount': '10.00',
                'merchid': tx.cp_merchant_id, 'orderid': tx.cp_order_id,
            }}

        with patch.object(type(self.provider), '_cp_online_request', side_effect=inquire) as call:
            tx._send_payment_request()
            self.assertEqual(call.call_count, 1)
            method_used = call.call_args.args[0] if call.call_args.args else call.call_args.kwargs.get('method')
            self.assertEqual(method_used, 'GET')

        self.assertEqual(tx.state, 'done')
        self.assertEqual(self.env['payment.transaction'].search_count([('invoice_ids', 'in', self.invoice.id)]), 1)
