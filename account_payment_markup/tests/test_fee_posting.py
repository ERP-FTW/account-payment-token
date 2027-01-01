import logging
from datetime import timedelta
from itertools import product
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.addons.account.tests.common import AccountTestInvoicingCommon


_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestFeePosting(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data['company']
        cls.usd = cls.env.ref('base.USD')
        cls.company.currency_id = cls.usd
        cls.bank = cls.company_data['default_journal_bank']
        cls.provider = cls.env['payment.provider'].create({
            'name': 'Synthetic fee transport', 'code': 'none', 'state': 'test',
            'company_id': cls.company.id,
        })
        cls.manual = cls.bank.inbound_payment_method_line_ids.filtered(lambda line: line.code == 'manual')[:1]
        cls.manual.write({'payment_account_id': cls.company_data['default_account_assets'].id,
                          'payment_provider_id': cls.provider.id})
        cls.method = cls.env.ref('payment.payment_method_card').with_company(cls.company)
        cls.product = cls.env['product.product'].create({
            'name': 'Synthetic Checkout Fee', 'type': 'service', 'taxes_id': [Command.clear()],
        })
        cls.method.write({'markup_percent': 2, 'markup_product_id': cls.product.id,
                          'markup_posting_method': 'debit_note'})
        cls.token = cls.env['payment.token'].create({
            'provider_id': cls.provider.id, 'payment_method_id': cls.method.id,
            'partner_id': cls.partner_a.id, 'provider_ref': 'synthetic', 'payment_details': 'Synthetic token',
        })

    def _invoice(self, amount=900, **values):
        return self._create_invoice(partner_id=self.partner_a.id, currency_id=values.pop('currency_id', self.usd.id),
            invoice_date=fields.Date.today() - timedelta(days=90), post=values.pop('post', True),
            invoice_line_ids=[self._prepare_invoice_line(price_unit=amount, tax_ids=[])], **values)

    def _tx(self, invoice, amount, **values):
        return self.env['payment.transaction'].create({
            'provider_id': self.provider.id, 'payment_method_id': self.method.id,
            'partner_id': self.partner_a.id, 'currency_id': (invoice.currency_id if invoice else self.usd).id,
            'invoice_ids': [Command.set(invoice.ids)] if invoice else [],
            'amount': amount, 'operation': 'online_direct', **values,
        })

    def _split_invoice(self, amount=100, **values):
        partner = self.partner_a.with_company(self.company)
        ordinary = partner.property_account_receivable_id
        lease = ordinary.copy({'name': 'Synthetic lease receivable'})
        partner.property_account_receivable_id = lease
        try:
            invoice = self._invoice(amount, **values)
        finally:
            partner.property_account_receivable_id = ordinary
        self.assertEqual(self._receivables(invoice).account_id, lease)
        return invoice

    @staticmethod
    def _receivables(move):
        return move.line_ids.filtered(lambda line: line.account_id.account_type == 'asset_receivable')

    def _finish(self, tx):
        tx._set_done()
        tx._post_process()
        return tx.payment_id

    def _assert_note(self, tx, invoice, expected, principal_lines):
        note = tx.markup_fee_move_id
        self.assertEqual((note.debit_origin_id, note.state, note.amount_total, note.amount_residual),
                         (invoice, 'posted', expected, 0))
        self.assertEqual((note.invoice_date, note.invoice_date_due, note.date), (fields.Date.today(),) * 3)
        self.assertEqual(note.invoice_line_ids.product_id, self.product)
        fee = self._receivables(note)
        receipts = self._receivables(tx.payment_id.move_id)
        self.assertEqual(fee.account_id, invoice.commercial_partner_id.with_company(self.company).property_account_receivable_id)
        self.assertEqual(receipts.account_id, fee.account_id | principal_lines.account_id)
        self.assertTrue(all(line.reconciled for line in fee | receipts))
        matches = receipts.matched_debit_ids.sorted('id')
        self.assertEqual(matches[0].debit_move_id, fee)
        self.assertEqual(matches[0].credit_move_id.account_id, fee.account_id)
        self.assertEqual(matches[0].amount, expected)
        self.assertEqual(matches[1:].debit_move_id, principal_lines)
        self.assertEqual(matches[1:].credit_move_id.account_id, principal_lines.account_id)
        self.assertEqual(sum(matches[1:].mapped('amount')), tx.markup_principal_amount)
        return matches

    def test_three_306_receipts(self):
        invoice = self._invoice()
        lines = self._receivables(invoice)
        original = invoice.name, invoice.date, lines.ids, lines.mapped('date_maturity')
        seen_notes, seen_payments = set(), set()
        for residual in (600, 300, 0):
            tx = self._tx(invoice, 300)
            self.assertEqual((tx.markup_principal_amount, tx.markup_amount, tx.amount), (300, 6, 306))
            self.assertEqual(tx._get_processing_values()['amount'], 306)
            payment = self._finish(tx)
            self.assertEqual((payment.amount, invoice.state, invoice.amount_total, invoice.amount_residual),
                             (306, 'posted', 900, residual))
            self.assertEqual((invoice.name, invoice.date, lines.ids, lines.mapped('date_maturity')), original)
            matches = self._assert_note(tx, invoice, 6, lines)
            _logger.info('FEE_306 invoice=%s payment=%s note=%s ar=%s residual=%s matches=%s',
                         invoice.id, payment.id, tx.markup_fee_move_id.id, lines.account_id.id, residual,
                         [(p.id, p.debit_move_id.id, p.credit_move_id.id, p.amount) for p in matches])
            seen_notes.add(tx.markup_fee_move_id.id)
            seen_payments.add(payment.id)
        self.assertEqual((len(seen_notes), len(seen_payments), len(invoice.debit_note_ids)), (3, 3, 3))

    def test_installment_tax_and_prior_match(self):
        tax = self.env['account.tax'].create({'name': 'Mapped Fee Tax 10%', 'amount': 10,
            'amount_type': 'percent', 'type_tax_use': 'sale', 'company_id': self.company.id})
        source_tax = tax.copy({'name': 'Unmapped Fee Tax 5%', 'amount': 5})
        self.product.taxes_id = source_tax
        position = self.env['account.fiscal.position'].create({
            'name': 'Synthetic fee map', 'company_id': self.company.id,
        })
        tax.fiscal_position_ids = position
        tax.original_tax_ids = source_tax
        term = self.env['account.payment.term'].create({'name': 'Synthetic 3 terms', 'line_ids': [
            Command.create({'value': 'percent', 'value_amount': 25, 'nb_days': 0}),
            Command.create({'value': 'percent', 'value_amount': 25, 'nb_days': 120}),
            Command.create({'value': 'percent', 'value_amount': 50, 'nb_days': 150}),
        ]})
        invoice = self._invoice(400, invoice_payment_term_id=term.id, fiscal_position_id=position.id)
        terms = self._receivables(invoice).sorted('date_maturity')
        payment = self.env['account.payment'].create({'partner_id': self.partner_a.id,
            'payment_type': 'inbound', 'partner_type': 'customer', 'amount': 100,
            'journal_id': self.bank.id, 'payment_method_line_id': self.manual.id})
        payment.action_post()
        (terms[0] | self._receivables(payment.move_id)).reconcile()
        before = [(p.id, p.amount) for p in terms[0].matched_credit_ids]
        schedule = [(line.id, line.date_maturity) for line in terms]

        reference = invoice._get_invoice_next_payment_values()['next_payment_reference']
        self.assertNotEqual(reference, invoice.name)
        self.partner_a.with_company(self.company).property_payment_term_id = term
        tx = self._tx(invoice, 100, markup_installment_reference=reference)
        self.assertEqual(tx.markup_principal_allocation, [[terms[1].id, 100]])
        self.assertEqual((tx.markup_amount, tx.amount), (2.20, 102.20))
        self._finish(tx)
        self._assert_note(tx, invoice, 2.20, terms[1])
        note = tx.markup_fee_move_id
        self.assertEqual((note.amount_untaxed, note.amount_tax, note.invoice_line_ids.tax_ids), (2, .20, tax))
        self.assertEqual(invoice.state, 'posted')
        self.assertEqual(invoice.amount_total, 400)
        self.assertEqual([(line.id, line.date_maturity) for line in self._receivables(invoice).sorted('date_maturity')], schedule)
        self.assertEqual([(p.id, p.amount) for p in terms[0].matched_credit_ids], before)
        self.assertEqual(terms.mapped('amount_residual'), [0, 0, 200])

    def test_saved_card_frozen_quote_both_modes_and_refunds(self):
        for mode in ('reopen', 'debit_note'):
            self.method.write({'markup_posting_method': mode, 'markup_percent': 2, 'markup_product_id': self.product.id})
            invoice = self._split_invoice() if mode == 'debit_note' else self._invoice(100)
            tx = self._tx(invoice, 100, operation='online_token', token_id=self.token.id)
            self.method.write({'markup_posting_method': 'reopen' if mode == 'debit_note' else 'debit_note',
                               'markup_percent': 9, 'markup_product_id': self.product.copy().id})
            def send(record):
                self.assertEqual((record.token_id, record.amount, record.markup_posting_method), (self.token, 102, mode))
                record._set_done()
            with patch.object(type(tx), '_send_payment_request', autospec=True, side_effect=send) as transport:
                tx._charge_with_token()
                tx._charge_with_token()
                transport.assert_called_once()
            tx._post_process()
            paid = tx.payment_id
            before = self._receivables(paid.move_id).matched_debit_ids
            tx._post_process()
            self.assertEqual(self._receivables(paid.move_id).matched_debit_ids, before)
            self.assertEqual((invoice.amount_residual, paid.amount, paid.state, tx.payment_id), (0, 102, 'paid', paid))
            if mode == 'debit_note':
                self._assert_note(tx, invoice, 2, self._receivables(invoice))
                self.assertEqual(len(invoice.debit_note_ids), 1)
            else:
                self.assertEqual((invoice.amount_total, tx.markup_invoice_line_id.product_id), (102, self.product))
                self.assertFalse(invoice.debit_note_ids)
            def refund(record):
                self.assertEqual((record.amount, record.source_transaction_id, record.operation), (-20, tx, 'refund'))
                record._set_done()
            with patch.object(type(tx), '_send_refund_request', autospec=True, side_effect=refund) as transport:
                refund_tx = tx._refund(20)
                transport.assert_called_once()
            refund_tx._post_process()
            self.assertFalse(refund_tx.markup_amount or refund_tx.markup_fee_move_id)
            self.assertEqual((refund_tx.payment_id.payment_type, refund_tx.payment_id.amount), ('outbound', 20))
            self.assertEqual(refund_tx.payment_id.source_payment_id, paid)
            self.assertEqual(self._receivables(paid.move_id).matched_debit_ids, before)

    def test_native_register_payment_saved_card(self):
        method_model = self.env['account.payment.method'].sudo()
        inbound = method_model.search([('code', '=', self.provider.code), ('payment_type', '=', 'inbound')])
        inbound = inbound or method_model.create({
            'name': 'Synthetic token method', 'code': self.provider.code, 'payment_type': 'inbound',
        })
        gateway = self.env['account.payment.method.line'].sudo().create({
            'payment_method_id': inbound.id, 'payment_provider_id': self.provider.id, 'journal_id': self.bank.id,
            'payment_account_id': self.company_data['default_account_assets'].id,
        })
        for mode, split in (('debit_note', False), ('debit_note', True), ('reopen', False)):
            self.method.markup_posting_method = mode
            for principal, gross in ((100, 102), (40, 40.80)):
                with self.subTest(mode=mode, split=split, principal=principal):
                    invoice = self._split_invoice() if split else self._invoice(100)
                    wizard = self.env['account.payment.register'].with_context(
                        active_model='account.move', active_ids=invoice.ids,
                    ).create({'journal_id': self.bank.id, 'payment_method_line_id': gateway.id,
                              'payment_token_id': self.token.id, 'amount': principal})

                    def mock_provider(tx):
                        self.assertEqual((tx.operation, tx.token_id, tx.amount), ('offline', self.token, gross))
                        tx._set_done()

                    with patch.object(type(self.env['payment.transaction']), '_send_payment_request',
                                      autospec=True, side_effect=mock_provider) as transport:
                        payment = wizard._create_payments()
                        tx = payment.payment_transaction_id
                        tx._charge_with_token()
                        tx._post_process()
                        transport.assert_called_once()
                    self.assertEqual((tx.payment_id, payment.amount, payment.move_id.state, invoice.amount_residual),
                                     (payment, gross, 'posted', 100 - principal))
                    self.assertEqual(self.env['account.payment'].search_count([('payment_transaction_id', '=', tx.id)]), 1)
                    if mode == 'debit_note':
                        fee = self.usd.round(principal * .02)
                        self._assert_note(tx, invoice, fee, self._receivables(invoice))
                        self.assertEqual(invoice.debit_note_ids, tx.markup_fee_move_id)
                    else:
                        self.assertEqual((invoice.amount_total, tx.markup_invoice_line_id.product_id),
                                         (100 + self.usd.round(principal * .02), self.product))
                        self.assertFalse(invoice.debit_note_ids)
                    _logger.info('FEE_REGISTER mode=%s split=%s receipt=%s principal=%s residual=%s',
                                 mode, split, gross, principal, invoice.amount_residual)

    def test_foreign_currency_exact_document_amounts(self):
        eur = self.env.ref('base.EUR')
        eur.active = True
        today = fields.Date.today()
        rates = self.env['res.currency.rate'].create([
            {'name': today - timedelta(days=120), 'company_id': self.company.id, 'currency_id': eur.id, 'rate': 1},
            {'name': today - timedelta(days=1), 'company_id': self.company.id, 'currency_id': eur.id, 'rate': .8},
        ])
        for (old_rate, new_rate), split in product(((1, .8), (.8, 1)), (False, True)):
            rates[0].rate, rates[1].rate = old_rate, new_rate
            for principal, fee in ((100, 2), (40, .8)):
                with self.subTest(old_rate=old_rate, new_rate=new_rate, principal=principal, split=split):
                    make_invoice = self._split_invoice if split else self._invoice
                    invoice = make_invoice(100, currency_id=eur.id)
                    line = self._receivables(invoice)
                    tx = self._tx(invoice, principal)
                    self.assertEqual(tx._get_processing_values()['amount'], principal + fee)
                    receipt = self._receivables(self._finish(tx).move_id)
                    note = tx.markup_fee_move_id
                    fee_line = self._receivables(note)
                    matches = receipt.matched_debit_ids.sorted('id')
                    self.assertEqual(matches[0].debit_move_id, fee_line)
                    self.assertEqual(matches[0].credit_move_id.account_id, fee_line.account_id)
                    self.assertEqual(receipt.account_id, fee_line.account_id | line.account_id)
                    self.assertEqual((note.amount_total, note.amount_residual, invoice.amount_residual,
                                      sum(receipt.mapped('amount_residual_currency'))), (fee, 0, 100 - principal, 0))
                    self.assertTrue(all(receipt.mapped('reconciled')))
                    for aml, expected in ((fee_line, fee), (line, principal)):
                        parts = matches.filtered(lambda p: p.debit_move_id == aml)
                        self.assertEqual((sum(parts.mapped('debit_amount_currency')),
                                          sum(parts.mapped('credit_amount_currency'))), (expected, expected))
                    _logger.info('FEE_FX split=%s rates=%s->%s principal=%s fee=%s residual=%s exchange=%s',
                                 split, old_rate, new_rate, principal, fee, invoice.amount_residual,
                                 (matches.exchange_move_id | line.exchange_move_ids).ids)

    def _assert_captured_credit(self, tx, invoice, applied, credit, *, selected=None):
        payment = tx.payment_id
        receipts = self._receivables(payment.move_id)
        principal = selected if selected is not None else self._receivables(invoice)
        receipt = receipts.filtered(lambda line: line.account_id == principal.account_id)
        note = tx.markup_fee_move_id
        fee = self._receivables(note)
        matches = receipts.matched_debit_ids.sorted('id')
        self.assertEqual((payment.move_id.state, payment.amount, note.debit_origin_id, note.state, note.amount_residual),
                         ('posted', tx.amount, invoice, 'posted', 0))
        self.assertEqual(matches[0].credit_move_id.account_id, fee.account_id)
        self.assertEqual((matches[0].debit_move_id, matches[0].amount), (fee, tx.markup_amount))
        self.assertEqual(matches[1:].debit_move_id, principal if applied else self.env['account.move.line'])
        self.assertEqual(sum(matches[1:].mapped('amount')), applied)
        self.assertEqual(-receipt.amount_residual_currency, credit)
        tx._post_process()
        self.assertEqual((tx.payment_id, tx.markup_fee_move_id), (payment, note))
        _logger.info('FEE_CAPTURED_BALANCE receipt=%s fee=%s applied=%s open_credit=%s principal_left=%s',
                     payment.amount, note.amount_total, applied, credit, invoice.amount_residual)

    def test_post_capture_balance_drops_keep_cash_as_open_credit(self):
        unrelated = self._invoice(100)
        for amount, second_applied, credit in ((900, 0, 900), (600, 300, 300)):
            invoice = self._invoice()
            first, second = self._tx(invoice, amount), self._tx(invoice, amount)
            for tx in (first, second):
                tx._get_processing_values()
                tx._set_done()
            first._post_process()
            second._post_process()
            self._assert_captured_credit(first, invoice, amount, 0)
            self._assert_captured_credit(second, invoice, second_applied, credit)
            self.assertEqual(len(invoice.debit_note_ids), 2)
            self.assertEqual((invoice.amount_total, invoice.amount_residual, invoice.state), (900, 0, 'posted'))

        term = self.env['account.payment.term'].create({'name': 'Synthetic overdue and future', 'line_ids': [
            Command.create({'value': 'percent', 'value_amount': 50, 'nb_days': 0}),
            Command.create({'value': 'percent', 'value_amount': 50, 'nb_days': 120}),
        ]})
        invoice = self._split_invoice(1800, invoice_payment_term_id=term.id)
        selected, unselected = self._receivables(invoice).sorted('date_maturity')
        reference = invoice._get_invoice_next_payment_values()['next_payment_reference']
        tx = self._tx(invoice, 900, markup_installment_reference=reference)
        self.assertEqual(tx.markup_principal_allocation, [[selected.id, 900]])
        tx._get_processing_values()
        tx._set_done()
        manual = self.env['account.payment.register'].with_context(
            active_model='account.move.line', active_ids=selected.ids,
        ).create({'journal_id': self.bank.id, 'payment_method_line_id': self.manual.id, 'amount': 100})
        payment = manual._create_payments()
        prior_matches = self._receivables(payment.move_id).matched_debit_ids
        self.assertEqual(prior_matches.amount, 100)
        tx._post_process()
        self._assert_captured_credit(tx, invoice, 800, 100, selected=selected)
        self.assertEqual(self._receivables(payment.move_id).matched_debit_ids, prior_matches)
        self.assertEqual((selected.amount_residual, unselected.amount_residual, invoice.amount_residual,
                          unrelated.amount_residual), (0, 900, 900, 100))

    def test_preflight_failure_cancel_and_no_fee(self):
        invoice = self._invoice(100)
        with patch.object(type(self.env['payment.transaction']), '_send_payment_request', autospec=True) as transport:
            for amount, extra in [(0, {}), (-2, {}), (101, {}), (50, {'markup_installment_reference': 'stale'})]:
                with self.assertRaises(UserError), self.env.cr.savepoint():
                    self._tx(invoice, amount, operation='online_token', token_id=self.token.id, **extra)._charge_with_token()
            other = self._invoice(100)
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self._tx(invoice | other, 100, operation='online_token', token_id=self.token.id)._charge_with_token()
            stale = self._tx(invoice, 90, operation='online_token', token_id=self.token.id)
            self._finish(self._tx(invoice, 50))
            with self.assertRaises(UserError):
                stale._charge_with_token()
            transport.assert_not_called()
        for state in ('error', 'cancel'):
            failed = self._tx(invoice, 50)
            (failed._set_error if state == 'error' else failed._set_canceled)('Mock decline or cancel')
            failed._post_process()
            self.assertEqual(failed.state, state)
            self.assertFalse(failed.payment_id or failed.markup_fee_move_id)
        self.assertEqual((invoice.amount_residual, len(invoice.debit_note_ids)), (50, 1))
        self.method.markup_percent = 0
        self._finish(self._tx(invoice, 50))
        self.assertEqual((invoice.amount_residual, len(invoice.debit_note_ids)), (0, 1))

    def test_company_method_defaults_and_draft_and_standalone(self):
        company_b = self.env['res.company'].create({'name': 'Alternate fee company', 'currency_id': self.usd.id})
        self.assertEqual(self.method.with_company(company_b).markup_posting_method, 'reopen')
        self.assertEqual(self.env.ref('payment.payment_method_unknown').with_company(self.company).markup_posting_method, 'reopen')
        self.assertEqual(self.method.markup_posting_method, 'debit_note')
        draft = self._invoice(100, post=False)
        tx = self._tx(draft, 100)
        self._finish(tx)
        self.assertEqual((draft.state, draft.amount_total, draft.amount_residual), ('posted', 102, 0))
        self.assertFalse(draft.debit_note_ids)
        standalone = self._tx(None, 100, operation='online_redirect')
        self._finish(standalone)
        self.assertEqual(standalone.markup_fee_move_id.amount_total, 2)
        self.assertFalse(standalone.markup_fee_move_id.debit_origin_id)

    def test_ach_with_zero_markup_posts_only_principal(self):
        ach = self.env.ref('payment.payment_method_ach_direct_debit').with_company(self.company)
        ach.write({'markup_percent': 0, 'markup_product_id': self.product.id, 'markup_posting_method': 'debit_note'})
        invoice = self._split_invoice(300)
        tx = self._tx(invoice, 300, payment_method_id=ach.id)
        self.assertEqual(tx._get_processing_values()['amount'], 300)
        payment = self._finish(tx)
        self.assertEqual((payment.amount, payment.move_id.state, invoice.amount_residual), (300, 'posted', 0))
        self.assertFalse(tx.markup_amount or tx.markup_fee_move_id or invoice.debit_note_ids)

    def test_captured_split_receipt_cannot_be_reshaped_in_draft(self):
        invoice = self._split_invoice()
        tx = self._tx(invoice, 100)
        payment = self._finish(tx)
        payment.action_draft()
        with self.assertRaisesRegex(UserError, 'captured split checkout receipt'), self.env.cr.savepoint():
            payment.amount = 200
        self.assertEqual(payment.amount, 102)
        self.assertCountEqual(self._receivables(payment.move_id).mapped('balance'), [-100, -2])
