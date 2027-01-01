from odoo import Command, _, fields, models
from odoo.exceptions import UserError


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    def _markup_select_principal(self, invoice):
        """Resolve Odoo's installment option once; never infer it from a tx reference."""
        self.ensure_one()
        if (invoice.move_type != 'out_invoice' or invoice.company_id != self.company_id
                or invoice.currency_id != self.currency_id
                or invoice.commercial_partner_id != self.partner_id.commercial_partner_id
                or (self.invoice_ids and self.invoice_ids != invoice)):
            raise UserError(_("Pay one posted customer invoice in its own currency to use a fee debit note."))

        terms = invoice.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        terms = terms.filtered(lambda line: not line.reconciled and line.amount_residual_currency > 0)
        currency = self.currency_id
        if self.markup_installment_reference and self.markup_installment_reference != invoice.name:
            next_payment = invoice._get_invoice_next_payment_values()
            if (self.markup_installment_reference != next_payment.get('next_payment_reference')
                    or currency.compare_amounts(self.amount, next_payment.get('next_amount_to_pay', 0))):
                raise UserError(_("The selected installment has changed. Reload the invoice before paying."))
            installments = next_payment['not_reconciled_installments']
            if next_payment['installment_state'] == 'overdue':
                installments = [item for item in installments if item['type'] == 'overdue']
            else:
                installments = installments[:1]
            terms = terms & self.env['account.move.line'].concat(*(item['line'] for item in installments))
        elif self.operation == 'offline' and self.env.context.get('active_model') == 'account.move.line':
            active_ids = self.env.context.get('active_ids', [])
            if set(active_ids) - set(terms.ids):
                raise UserError(_("Select only open receivable lines on this invoice."))
            terms = terms.filtered(lambda line: line.id in active_ids)

        due = sum(terms.mapped('amount_residual_currency'))
        comparison = currency.compare_amounts(self.amount, due)
        if not terms or comparison > 0 or (comparison < 0 and len(terms) > 1):
            raise UserError(_("Select an open installment or pay the full open balance of the selected lines."))
        return [[line.id, self.amount if len(terms) == 1 else line.amount_residual_currency] for line in terms]

    def _markup_lock(self, records):
        if records.try_lock_for_update(allow_referencing=True) != records:
            raise UserError(_("Another payment is updating this transaction or its receivables. Try again shortly."))

    def _markup_check_debit_note(self, *, lock=False, before_capture=True):
        self.ensure_one()
        invoice = self.markup_invoice_id
        currency = self.currency_id
        plan = self.markup_principal_allocation or []
        lines = self.env['account.move.line'].browse([line_id for line_id, _amount in plan]).exists()
        if not invoice or not lines or len(lines) != len(plan):
            raise UserError(_("The selected invoice receivables no longer exist."))
        if lock:
            self._markup_lock(invoice)
            self._markup_lock(lines)
            invoice.invalidate_recordset(['state'])
            lines.invalidate_recordset(['amount_residual_currency', 'reconciled', 'account_id'])
        account = lines.account_id
        if (invoice.state != 'posted' or invoice.company_id != self.company_id
                or invoice.currency_id != currency or lines.move_id != invoice
                or len(account) != 1 or account.account_type != 'asset_receivable' or not account.reconcile
                or any(line.display_type != 'payment_term' for line in lines)
                or any(currency.compare_amounts(amount, 0) <= 0 for _id, amount in plan)
                or currency.compare_amounts(self.markup_principal_amount, sum(amount for _id, amount in plan))
                or currency.compare_amounts(self.amount, self.markup_principal_amount + self.markup_amount)
                or currency.compare_amounts(self.markup_amount, 0) <= 0):
            raise UserError(_("The selected receivables no longer support this fee and principal allocation."))
        if before_capture and self.provider_id.capture_manually:
            raise UserError(_("A fee debit note requires a provider configured for automatic capture."))
        company_tx = self.with_company(self.company_id)
        product = company_tx.markup_product_id
        position = invoice.fiscal_position_id
        if not (product.product_tmpl_id.get_product_accounts(fiscal_pos=position)['income']
                or invoice.journal_id.default_account_id):
            raise UserError(_("Configure an income account for the fee product before charging."))
        fee = company_tx.markup_tax_ids.compute_all(
            self.markup_price_unit, currency=currency, product=product, partner=invoice.partner_id,
        )['total_included']
        if currency.compare_amounts(fee, self.markup_amount):
            raise UserError(_("The fee taxes no longer match the quoted amount."))
        if before_capture:
            for line, (_line_id, amount) in zip(lines, plan):
                residual_diff = currency.compare_amounts(line.amount_residual_currency, amount)
                if line.reconciled or residual_diff < 0 or (len(lines) > 1 and residual_diff):
                    raise UserError(_("The selected installment balance has changed. Reload the invoice before paying."))

        if self.payment_id:
            if self.payment_id.destination_account_id != account:
                raise UserError(_("The payment and the selected invoice lines must use the same receivable account."))
        elif not self._markup_debit_payment_method_line():
            raise UserError(_("Configure an inbound journal payment method for this provider before charging."))
        return lines, account

    def _markup_debit_payment_method_line(self):
        return self.provider_id.journal_id.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == self.provider_id)

    def _markup_create_debit_note(self):
        invoice = self.markup_invoice_id
        today = fields.Date.context_today(self)
        note = self.env['account.move'].create({
            'move_type': 'out_invoice', 'debit_origin_id': invoice.id,
            'company_id': invoice.company_id.id, 'journal_id': invoice.journal_id.id,
            'partner_id': invoice.partner_id.id, 'currency_id': invoice.currency_id.id,
            'fiscal_position_id': invoice.fiscal_position_id.id,
            'invoice_date': today, 'invoice_date_due': today, 'invoice_payment_term_id': False,
            'invoice_origin': invoice.name, 'ref': self.reference,
            'invoice_line_ids': [Command.create({
                'product_id': self.markup_product_id.id, 'quantity': 1, 'discount': 0,
                'price_unit': self.markup_price_unit, 'tax_ids': [Command.set(self.markup_tax_ids.ids)],
            })],
        })
        note.action_post()
        # Keep the note's native company/partner/fiscal-position receivable.
        fee_line = note.line_ids.filtered(lambda line: line.display_type == 'payment_term')
        if (len(fee_line) != 1 or fee_line.date_maturity != note.invoice_date
                or fee_line.account_id.account_type != 'asset_receivable' or not fee_line.account_id.reconcile
                or self.currency_id.compare_amounts(fee_line.amount_residual_currency, self.markup_amount)):
            raise UserError(_("The posted fee debit note does not match the quoted fee or due date."))
        return note, fee_line

    def _markup_post_debit_note_payment(self, **extra_create_values):
        self.ensure_one()
        if self.state != 'done':
            raise UserError(_("Only a successful payment can post a fee debit note."))
        self._markup_lock(self)
        self.invalidate_recordset(['payment_id', 'markup_fee_move_id'])
        if self.markup_fee_move_id:
            return self.payment_id
        # Another payment may have cleared the selected lines since capture.
        # Record the captured funds even if part of the principal stays open as credit.
        principal_lines, account = self._markup_check_debit_note(lock=True, before_capture=False)
        invoice = self.markup_invoice_id
        note, fee_line = self._markup_create_debit_note()
        payment = self.payment_id
        if not payment:
            # The native transaction helper reconciles all invoices in one batch. Keep
            # that path unchanged elsewhere and use the native payment model here.
            payment = self.env['account.payment'].create({
                **extra_create_values,
                'amount': self.amount, 'payment_type': 'inbound', 'partner_type': 'customer',
                'currency_id': self.currency_id.id, 'company_id': self.company_id.id,
                'partner_id': self.partner_id.commercial_partner_id.id,
                'journal_id': self.provider_id.journal_id.id,
                'payment_method_line_id': self._markup_debit_payment_method_line().id,
                'payment_token_id': self.token_id.id, 'payment_transaction_id': self.id,
                'memo': f'{self.reference} - {self.provider_reference or ""}',
                'invoice_ids': [Command.set((invoice | note).ids)],
                'destination_account_id': account.id,
            })
        else:
            payment.invoice_ids = [Command.link(invoice.id), Command.link(note.id)]
        post_payment = payment.state == 'draft'
        if fee_line.account_id != account:
            payment._markup_split_debit_note_receipt(fee_line, self.markup_amount)
        if post_payment:
            payment.action_post()
        # Register Payment can set the payment in process while its entry is draft.
        if payment.move_id.state == 'draft':
            payment.move_id.action_post()

        _liquidity, receipts, _writeoff = payment._seek_for_lines()
        receipt = receipts.filtered(lambda line: line.account_id == account)
        fee_receipt = receipts.filtered(lambda line: line.account_id == fee_line.account_id)
        currency = self.currency_id
        expected_receipt = self.amount if fee_receipt == receipt else self.markup_principal_amount
        if (payment.move_id.state != 'posted' or len(receipt) != 1 or len(fee_receipt) != 1
                or receipts != (receipt | fee_receipt) or receipts.matched_debit_ids
                or currency.compare_amounts(-receipt.amount_residual_currency, expected_receipt)
                or (fee_receipt != receipt and currency.compare_amounts(
                    -fee_receipt.amount_residual_currency, self.markup_amount))):
            raise UserError(_("The posted receipt does not match the checkout total."))
        (fee_receipt | fee_line).reconcile()
        if (not fee_line.reconciled or (fee_receipt != receipt and not fee_receipt.reconciled)
                or currency.compare_amounts(-receipt.amount_residual_currency, self.markup_principal_amount)):
            raise UserError(_("The receipt could not settle the fee before allocating the principal."))
        expected = {fee_line.id: self.markup_amount}
        remaining = self.markup_principal_amount
        caps = dict(self.markup_principal_allocation)
        # Reconcile within the quoted line caps. Apply lines covered by their cap
        # first, then any whose cap covers the remaining credit. If a prior match
        # was reversed, never let native reconciliation take more than the cap.
        for line in principal_lines.sorted(
            key=lambda line: currency.compare_amounts(line.amount_residual_currency, caps[line.id]) > 0
        ):
            amount = min(line.amount_residual_currency, remaining)
            if (line.reconciled or currency.compare_amounts(amount, 0) <= 0
                    or currency.compare_amounts(amount, caps[line.id]) > 0):
                continue
            (receipt | line).reconcile()
            expected[line.id] = amount
            remaining = currency.round(remaining - amount)

        matches = receipts.matched_debit_ids
        # Odoo may match its exchange entry to the receipt in company currency.
        # Count only document allocations; an FX match must consume no receipt currency.
        exchange_moves = matches.exchange_move_id
        matches = matches.filtered(lambda match: not (
            match.debit_move_id.move_id in exchange_moves and currency.is_zero(match.credit_amount_currency)
        ))
        if (currency.compare_amounts(-receipt.amount_residual_currency, remaining)
                or (currency.is_zero(remaining) and not receipt.reconciled)
                or set(matches.debit_move_id.ids) != set(expected)
                or any(currency.compare_amounts(
                    sum(line_matches.mapped(amount_field)), expected[line_id],
                ) for line_id, line_matches in matches.grouped(lambda match: match.debit_move_id.id).items()
                    for amount_field in ('debit_amount_currency', 'credit_amount_currency'))):
            raise UserError(_("The receipt did not match the quoted fee and selected principal lines exactly."))
        self.write({
            'payment_id': payment.id, 'markup_fee_move_id': note.id,
            'invoice_ids': [Command.link(invoice.id), Command.link(note.id)],
        })
        return payment


class AccountPayment(models.Model):
    _inherit = 'account.payment'

    def _markup_split_debit_note_receipt(self, fee_line, fee_amount):
        self.ensure_one()
        # The saved-token wizard may already have made the draft move. Generate
        # one natively if needed so liquidity, date and currency stay native.
        if not self.move_id:
            self._generate_journal_entry()
        _liquidity, counterpart, _writeoff = self._seek_for_lines()
        if (self.move_id.state != 'draft' or len(counterpart) != 1
                or counterpart.account_id != self.destination_account_id
                or self.currency_id.compare_amounts(-counterpart.amount_currency, self.amount)):
            raise UserError(_("The fee and principal must be allocated before posting the receipt."))
        # Convert at receipt date, not at the invoice or note rate. Assign
        # rounding to principal so the original outstanding debit is unchanged.
        fee_balance = self.currency_id._convert(-fee_amount, self.company_id.currency_id, self.company_id, self.date)
        self.move_id.write({'line_ids': [
            Command.update(counterpart.id, {
                'amount_currency': counterpart.amount_currency + fee_amount,
                'balance': counterpart.balance - fee_balance,
            }),
            Command.create({
                'name': counterpart.name,
                'account_id': fee_line.account_id.id,
                'partner_id': counterpart.partner_id.id,
                'date_maturity': counterpart.date_maturity,
                'currency_id': counterpart.currency_id.id,
                'amount_currency': -fee_amount,
                'balance': fee_balance,
            }),
        ]})

    def _synchronize_to_moves(self, changed_fields):
        # Native draft synchronization assumes a single counterpart. Refuse
        # edits that would reshape an existing split capture after a draft reset.
        if set(self._get_trigger_fields_to_synchronize()).intersection(changed_fields):
            for payment in self.filtered(lambda pay: pay.move_id.state == 'draft'):
                if (len(payment._seek_for_lines()[1].account_id) > 1
                        and payment.payment_transaction_id.sudo().markup_posting_method == 'debit_note'):
                    raise UserError(_("You cannot change the accounting details of a captured split checkout receipt."))
        return super()._synchronize_to_moves(changed_fields)