from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestMarkupExemption(TransactionCase):
    """A fully configured checkout fee is applied for a plain online charge,
    but a caller that has no checkout screen to disclose the fee on (e.g. a
    backend "Charge with Saved Card" action) opts out with the
    ``skip_payment_markup`` context key, and the amount charged is then
    exactly what was requested, with no fee product or fee amount recorded.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.env['payment.provider'].create({
            'name': 'Synthetic markup checkout',
            'code': 'none',
            'state': 'test',
            'is_published': True,
        })
        cls.card = cls.env.ref('payment.payment_method_card')
        cls.fee_product = cls.env['product.product'].create({
            'name': 'Card Surcharge (2.00%)', 'type': 'service', 'taxes_id': False,
        })
        cls.card.write({'markup_percent': 2.0, 'markup_product_id': cls.fee_product.id})
        cls.partner = cls.env['res.partner'].create({'name': 'Synthetic markup payer'})
        # A zero-markup payment method: this is the disabled-markup control,
        # never the wizard exemption. online_direct/online_redirect/online_token
        # charges through it must already land on the exact amount on their own,
        # with no ``skip_payment_markup`` context involved anywhere in this class.
        cls.card_no_markup = cls.env.ref('payment.payment_method_unknown')
        cls.card_no_markup.write({'markup_percent': 0.0, 'markup_product_id': False})

    def _create_tx(self, method=None, **context):
        vals = {
            'provider_id': self.provider.id,
            'payment_method_id': (method or self.card).id,
            'partner_id': self.partner.id,
            'amount': 10.0,
            'currency_id': self.env.ref('base.USD').id,
            'operation': 'online_token',
        }
        return self.env['payment.transaction'].with_context(**context).create(vals)

    def test_plain_online_token_charge_gets_the_configured_markup(self):
        tx = self._create_tx()
        self.assertEqual(tx.amount, 10.20)
        self.assertEqual(tx.markup_amount, 0.20)
        self.assertEqual(tx.markup_product_id, self.fee_product)

    def test_skip_payment_markup_keeps_the_exact_requested_amount(self):
        tx = self._create_tx(skip_payment_markup=True)
        self.assertEqual(tx.amount, 10.0)
        self.assertFalse(tx.markup_amount)
        self.assertFalse(tx.markup_product_id)

    # --- AC-2: disclosed online checkout (portal/payment-link/direct/redirect)
    # keeps its configured markup; the backend wizard's skip_payment_markup
    # exemption is never implicitly acquired by any of these operations. ---

    def test_every_eligible_online_operation_gets_the_configured_markup(self):
        """online_direct, online_redirect and online_token are the three
        operations the checkout fee logic treats as eligible (see
        ``PaymentTransaction.create``'s operation filter). None of these
        checkout-style creates ever sets ``skip_payment_markup``, so a correct
        candidate charges every one of them the same disclosed 2% fee the
        payment method is configured with -- the backend-only exemption must
        never leak into any of these paths.
        """
        for operation in ('online_direct', 'online_redirect', 'online_token'):
            with self.subTest(operation=operation):
                vals = {
                    'provider_id': self.provider.id,
                    'payment_method_id': self.card.id,
                    'partner_id': self.partner.id,
                    'amount': 10.0,
                    'currency_id': self.env.ref('base.USD').id,
                    'operation': operation,
                }
                tx = self.env['payment.transaction'].create(vals)
                self.assertEqual(tx.amount, 10.20, f'{operation} must still carry the fee')
                self.assertEqual(tx.markup_amount, 0.20)
                self.assertEqual(tx.markup_product_id, self.fee_product)

    def test_every_eligible_online_operation_with_markup_disabled_stays_exact(self):
        """The disabled-markup CONTROL (markup_percent=0 / no fee product) is a
        configuration choice on the payment method, distinct from the backend
        wizard's ``skip_payment_markup`` exemption: online_direct/_redirect/
        _token through a zero-markup method already land on the exact
        requested amount without any context flag.
        """
        for operation in ('online_direct', 'online_redirect', 'online_token'):
            with self.subTest(operation=operation):
                vals = {
                    'provider_id': self.provider.id,
                    'payment_method_id': self.card_no_markup.id,
                    'partner_id': self.partner.id,
                    'amount': 10.0,
                    'currency_id': self.env.ref('base.USD').id,
                    'operation': operation,
                }
                tx = self.env['payment.transaction'].create(vals)
                self.assertEqual(tx.amount, 10.0, f'{operation} with markup disabled must stay exact')
                self.assertFalse(tx.markup_amount)
                self.assertFalse(tx.markup_product_id)
