import secrets
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCardPointeSavedCard(TransactionCase):
    """AC-1/AC-2/AC-4: tokenization support, card-on-file verification without a
    purchase charge, and that ordinary (non-tokenized) checkout is unaffected.

    Simulated gateway responses (``_cp_online_request`` is mocked). These are not
    sandbox processing evidence; they prove the Odoo-side provider/transaction
    hooks against documented and existing-code response shapes.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.usd = cls.env.ref('base.USD')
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
        })
        cls.provider._activate_default_pms()
        cls.partner_a = cls.env['res.partner'].create({'name': 'Synthetic customer A'})

    # --- AC-1 -----------------------------------------------------------------

    def test_support_tokenization_declared_for_cardpointe(self):
        self.assertTrue(
            self.provider.support_tokenization,
            "CardPointe must declare tokenization support so 'Allow Saving Payment "
            "Methods' is settable on the provider (payment_provider_views.xml gates "
            "allow_tokenization on support_tokenization).",
        )

    def test_other_providers_support_tokenization_unaffected(self):
        demo = self.env['payment.provider'].create({'name': 'Not CardPointe', 'code': 'none'})
        self.assertFalse(demo.support_tokenization, 'Only cardpointe gains tokenization support.')

    # --- helpers ----------------------------------------------------------------

    def _validation_tx(self, partner=None):
        return self.env['payment.transaction'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.card.id,
            'reference': secrets.token_hex(8),
            'amount': 0.0,
            'currency_id': self.usd.id,
            'partner_id': (partner or self.partner_a).id,
            'operation': 'validation',
            'tokenize': True,
        })

    def _online_direct_tx(self, amount=10.0, partner=None):
        return self.env['payment.transaction'].create({
            'provider_id': self.provider.id,
            'payment_method_id': self.card.id,
            'reference': secrets.token_hex(8),
            'amount': amount,
            'currency_id': self.usd.id,
            'partner_id': (partner or self.partner_a).id,
            'operation': 'online_direct',
        })

    @staticmethod
    def _profile_response(status='A', profileid='PROF123', acctid='1', account='411111xxxxxx1111', **extra):
        data = {
            'respstat': status, 'retref': 'LAB-RETREF', 'amount': '0.00',
            'profileid': profileid, 'acctid': acctid, 'account': account,
        }
        data.update(extra)
        return {'ok': True, 'data': data}

    # --- AC-2: card-on-file verification without a purchase charge --------------

    def test_approved_validation_creates_exactly_one_token_without_purchase(self):
        tx = self._validation_tx()
        sent_token = secrets.token_hex(16)

        def reply(method, endpoint, payload=None):
            self.assertEqual((method, endpoint), ('PUT', 'auth'))
            # No purchase charge: amount is 0.00 and nothing is captured.
            self.assertEqual(payload['amount'], '0.00')
            self.assertEqual(payload['capture'], 'n')
            self.assertEqual(payload['profile'], 'Y')
            self.assertEqual(payload['account'], sent_token)
            return self._profile_response(orderid=payload['orderid'], merchid=payload['merchid'])

        with patch.object(type(self.provider), '_cp_online_request', side_effect=reply) as call:
            tx._cp_process(sent_token)

        self.assertEqual(call.call_count, 1)
        self.assertEqual(tx.state, 'done')
        self.assertEqual(
            self.env['payment.transaction'].search_count([
                ('partner_id', '=', self.partner_a.id), ('operation', '!=', 'validation'),
            ]),
            0,
            'A card-on-file verification must never create a purchase transaction.',
        )
        tokens = self.env['payment.token'].search([('partner_id', '=', self.partner_a.id)])
        self.assertEqual(len(tokens), 1, 'Exactly one token must be created on success.')
        self.assertEqual(tokens.provider_id, self.provider)
        self.assertEqual(tokens.provider_ref, 'PROF123/1')
        self.assertIn('1111', tokens.payment_details)
        # The reusable credential (profile/account) is distinct from this
        # transaction's own one-time retrieval reference (retref).
        self.assertNotEqual(tokens.provider_ref, tx.provider_reference)
        self.assertEqual(tx.provider_reference, 'LAB-RETREF')

    def test_declined_validation_creates_no_token(self):
        tx = self._validation_tx()
        response = {'ok': True, 'data': {
            'respstat': 'C', 'respcode': '05', 'resptext': 'Declined',
        }}
        with patch.object(type(self.provider), '_cp_online_request', return_value=response):
            tx._cp_process(secrets.token_hex(16))

        self.assertEqual(tx.state, 'error')
        self.assertEqual(self.env['payment.token'].search_count([('partner_id', '=', self.partner_a.id)]), 0)

    def test_repeated_response_does_not_duplicate_the_token(self):
        tx = self._validation_tx()
        response = self._profile_response()

        def reply(method, endpoint, payload=None):
            response['data']['orderid'] = payload['orderid']
            response['data']['merchid'] = payload['merchid']
            return response

        with patch.object(type(self.provider), '_cp_online_request', side_effect=reply):
            tx._cp_process(secrets.token_hex(16))
            # A repeated/duplicated gateway notification for the same order.
            tx._cp_apply_response(response, direct=True)

        self.assertEqual(self.env['payment.token'].search_count([('partner_id', '=', self.partner_a.id)]), 1)

    def test_validation_rejects_a_malformed_hosted_token(self):
        tx = self._validation_tx()
        with patch.object(type(self.provider), '_cp_online_request') as call:
            with self.assertRaises(Exception):
                tx._cp_process('short')
            call.assert_not_called()

    # --- AC-4: ordinary one-time card checkout keeps its existing behavior ------

    def test_ordinary_card_checkout_is_unaffected(self):
        tx = self._online_direct_tx(amount=25.0)

        def reply(method, endpoint, payload=None):
            self.assertEqual(payload['amount'], '25.00')
            self.assertEqual(payload['capture'], 'y')
            self.assertNotIn('profile', payload)
            self.assertNotIn('cof', payload)
            return {'ok': True, 'data': {
                'respstat': 'A', 'retref': 'LAB-RETREF-2', 'amount': '25.00',
                'orderid': payload['orderid'], 'merchid': payload['merchid'],
            }}

        with patch.object(type(self.provider), '_cp_online_request', side_effect=reply) as call:
            tx._cp_process(secrets.token_hex(16))

        self.assertEqual(call.call_count, 1)
        self.assertEqual(tx.state, 'done')
        # No token: a plain checkout, with no "save payment method", creates none.
        self.assertEqual(self.env['payment.token'].search_count([('partner_id', '=', self.partner_a.id)]), 0)

    def test_online_direct_still_requires_a_positive_amount(self):
        tx = self._online_direct_tx(amount=0.0)
        with patch.object(type(self.provider), '_cp_online_request') as call:
            with self.assertRaises(Exception):
                tx._cp_process(secrets.token_hex(16))
            call.assert_not_called()
