from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    markup_amount = fields.Monetary(string='Payment fee', currency_field='currency_id', copy=False)
    markup_product_id = fields.Many2one('product.product', copy=False, ondelete='restrict')
    markup_price_unit = fields.Float(digits='Product Price', copy=False)
    markup_tax_ids = fields.Many2many('account.tax', copy=False)
    markup_fee_move_id = fields.Many2one('account.move', string='Fee invoice', copy=False)
    markup_invoice_id = fields.Many2one('account.move', string='Original fee-bearing invoice', copy=False)
    markup_invoice_line_id = fields.Many2one('account.move.line', copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        transactions = super().create(vals_list)
        if self.env.context.get('skip_payment_markup'):
            return transactions
        for tx in transactions:
            internal_payment = tx.operation == 'offline' and tx.payment_id and tx.payment_id.payment_type == 'inbound'
            if tx.source_transaction_id or (not internal_payment and tx.operation not in (
                'online_direct', 'online_redirect', 'online_token',
            )):
                continue
            order = tx._markup_sale_order()
            invoice = tx.invoice_ids[:1]
            if internal_payment and not invoice:
                invoice = tx.payment_id.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice')[:1]
                if not invoice:
                    continue
            already_invoiced = order and not invoice and order.invoice_status == 'invoiced'
            if already_invoiced:
                # A fully invoiced sale can be paid from the order as well as from its invoice.
                open_invoices = order.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice'
                    and m.state in ('draft', 'posted') and m.amount_residual > 0
                    and any(not line.is_downpayment for line in m.invoice_line_ids.sale_line_ids))
                if len(open_invoices) == 1:
                    invoice = open_invoices
            fee = tx.payment_method_id._checkout_markup(
                tx.provider_id, tx.amount, tx.currency_id, tx.partner_id, invoice or order)
            if fee:
                if already_invoiced and not invoice:
                    raise UserError(_("Open the invoice that should receive the fee and pay from that invoice."))
                tx._markup_check_invoice_amendable(invoice, tx.amount)
                tx.write({'amount': fee['total'], 'markup_amount': fee['fee'],
                          'markup_product_id': fee['product'].id, 'markup_price_unit': fee['unit'],
                          'markup_tax_ids': [Command.set(fee['taxes'].ids)], 'markup_invoice_id': invoice.id})
                if internal_payment:
                    tx.payment_id.amount = tx.amount
        return transactions

    def _markup_check_invoice_amendable(self, invoice, principal):
        """Use the same accounting checks when quoting and before a new authorization."""
        if invoice and invoice.state not in ('draft', 'posted'):
            raise UserError(_("Invoice %s cannot be amended in its current state.", invoice.display_name))
        if invoice and invoice.state == 'posted':
            if self.operation in ('online_direct', 'online_redirect', 'online_token'):
                currency = invoice.currency_id
                requested = self.currency_id._convert(
                    principal, currency, self.company_id, fields.Date.to_date(self.create_date))
                if currency.compare_amounts(requested, invoice.amount_residual) > 0:
                    raise UserError(_("The outstanding amount of %s has changed. Review the invoice before charging.",
                                      invoice.display_name))
            if not invoice.show_reset_to_draft_button:
                raise UserError(_("Odoo cannot reopen invoice %s to add the payment fee.", invoice.display_name))
            invoice._check_draftable()
            invoice._check_fiscal_lock_dates()
            invoice.line_ids._check_tax_lock_date()
            # Odoo reapplies outstanding credits up to the full open balance. An
            # unspent remainder or a shared bank match needs its existing allocation.
            for credit in invoice._get_reconciled_amls():
                statement = credit.statement_line_id
                if (credit.amount_residual or credit.amount_residual_currency
                        or (statement and statement.move_id._get_reconciled_amls().move_id - invoice)):
                    raise UserError(_("The fee cannot be added to %s automatically while preserving "
                                      "its existing credit allocation.", invoice.display_name))

    def _set_pending(self, *, state_message=None, extra_allowed_states=()):
        if self.env.context.get('starting_payment_authorization'):
            for tx in self.filtered(lambda t: t.markup_amount and not t.markup_invoice_line_id
                                    and not t.markup_fee_move_id):
                tx._markup_check_invoice_amendable(tx.markup_invoice_id or tx.invoice_ids[:1],
                                                  tx.amount - tx.markup_amount)
        return super()._set_pending(state_message=state_message, extra_allowed_states=extra_allowed_states)

    def _markup_sale_order(self):
        return self.sale_order_ids[:1] if 'sale_order_ids' in self._fields else False

    def _set_done(self, *, state_message=None, extra_allowed_states=()):
        done = super()._set_done(state_message=state_message, extra_allowed_states=extra_allowed_states)
        for tx in done.filtered('markup_amount'):
            if tx.markup_fee_move_id:
                # A fee invoice from a prior version can still be awaiting post-processing.
                tx.invoice_ids = [Command.link(tx.markup_fee_move_id.id)]
            elif not tx.markup_invoice_id and tx.invoice_ids:
                tx.markup_invoice_id = tx.invoice_ids[:1]
            elif not tx.markup_invoice_id:
                tx.with_company(tx.company_id)._add_markup_product()
        return done

    def _post_process(self):
        # The processor's approval is recorded independently of invoice posting.
        for tx in self.filtered(lambda t: t.state == 'done' and not t.is_post_processed
                                and t.markup_invoice_id and not t.markup_invoice_line_id):
            with self.env.cr.savepoint():
                tx.with_company(tx.company_id).with_context(skip_invoice_sync=False)._add_markup_product()
        return super()._post_process()

    def _add_markup_product(self):
        if self.markup_invoice_line_id or self.markup_fee_move_id or not self.markup_product_id:
            return
        line = {'product_id': self.markup_product_id.id, 'price_unit': self.markup_price_unit,
                'tax_ids': [Command.set(self.markup_tax_ids.ids)], 'discount': 0}
        invoice = self.markup_invoice_id
        order = self._markup_sale_order()
        if invoice and invoice.state not in ('draft', 'posted'):
            raise UserError(_("Invoice %s cannot be amended in its current state.", invoice.display_name))
        # A staff payment can be denominated in a different currency from its invoice.
        document_currency = (invoice or order).currency_id if invoice or order else self.currency_id
        rate_date = fields.Date.to_date(self.create_date)
        if document_currency != self.currency_id:
            line['price_unit'] = self.currency_id._convert(
                self.markup_price_unit, document_currency, self.company_id, rate_date, round=False)
        if order:
            sale_line = self.env['sale.order.line'].create(dict(line, order_id=order.id, product_uom_qty=1))
            if sale_line.qty_delivered_method == 'manual' and sale_line.product_id.invoice_policy == 'delivery':
                sale_line.qty_delivered = 1
            if not invoice:
                return
            line = sale_line._prepare_invoice_line(quantity=1)
        if not invoice:
            # A standalone payment link has no original billing document.
            fee_invoice = self.env['account.move'].create({
                'move_type': 'out_invoice', 'partner_id': self.partner_id.id,
                'company_id': self.company_id.id, 'currency_id': self.currency_id.id,
                'invoice_origin': self.reference, 'ref': self.reference,
                'invoice_line_ids': [Command.create(dict(line, quantity=1))],
            })
            self.write({'markup_fee_move_id': fee_invoice.id, 'invoice_ids': [Command.link(fee_invoice.id)]})
            return

        posted = invoice.state == 'posted'
        if posted:
            previous_due = invoice.amount_residual
            # Recomputing a payment-term line can release an earlier payment or credit.
            credits = {credit: (credit.amount_residual, credit.amount_residual_currency)
                       for credit in invoice._get_reconciled_amls()}
            invoice.button_draft()
        self.markup_invoice_line_id = self.env['account.move.line'].create(dict(line, move_id=invoice.id, quantity=1))
        if posted:
            invoice.action_post()
            for credit, prior_balance in credits.items():
                if (credit.amount_residual, credit.amount_residual_currency) != prior_balance:
                    invoice.js_assign_outstanding_line(credit.id)
            fee_in_invoice_currency = self.currency_id._convert(
                self.markup_amount, invoice.currency_id, self.company_id, rate_date)
            if (invoice.currency_id.compare_amounts(invoice.amount_residual, previous_due + fee_in_invoice_currency)
                    or any((credit.amount_residual, credit.amount_residual_currency) != prior_balance
                           for credit, prior_balance in credits.items())):
                raise UserError(_("The fee could not be posted while preserving the existing payment allocations on %s.",
                                  invoice.display_name))
        if invoice not in self.invoice_ids:
            self.invoice_ids = [Command.link(invoice.id)]
