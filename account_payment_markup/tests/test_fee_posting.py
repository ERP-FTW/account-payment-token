import logging
from datetime import timedelta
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
        return self._create_invoice(partner_id=self.partner_a.id, currency_id=self.usd.id,
            invoice_date=fields.Date.today() - timedelta(days=90), post=values.pop('post', True),
            invoice_line_ids=[self._prepare_invoice_line(price_unit=amount, tax_ids=[])], **values)

    def _tx(self, invoice, amount, **values):
        return self.env['payment.transaction'].create({
            'provider_id': self.provider.id, 'payment_method_id': self.method.id,
            'partner_id': self.partner_a.id, 'currency_id': self.usd.id,
            'invoice_ids': [Command.set(invoice.ids)] if invoice else [],
            'amount': amount, 'operation': 'online_direct', **values,
        })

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
        receipt = self._receivables(tx.payment_id.move_id)
        self.assertEqual(fee.account_id, receipt.account_id)
        self.assertEqual(principal_lines.account_id, receipt.account_id)
        self.assertEqual((fee.amount_residual, receipt.amount_residual), (0, 0))
        matches = receipt.matched_debit_ids.sorted('id')
        self.assertEqual(matches[0].debit_move_id, fee)
        self.assertEqual(matches[0].amount, expected)
        self.assertEqual(matches[1:].debit_move_id, principal_lines)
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
            invoice = self._invoice(100)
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
            tx._post_process()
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
