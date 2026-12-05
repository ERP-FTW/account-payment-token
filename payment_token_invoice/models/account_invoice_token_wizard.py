import logging

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo import Command

_logger = logging.getLogger(__name__)


class AccountInvoiceTokenWizard(models.TransientModel):
    _name = "account.invoice.token.wizard"
    _description = "Charge Invoice with Saved Payment Token"

    invoice_id = fields.Many2one(
        "account.move",
        string="Invoice",
        required=True,
        readonly=True,
        domain=[("move_type", "=", "out_invoice")],
    )
    partner_id = fields.Many2one(
        "res.partner",
        string="Customer",
        related="invoice_id.commercial_partner_id",
        store=False,
        readonly=True,
    )
    company_id = fields.Many2one(
        "res.company",
        string="Company",
        related="invoice_id.company_id",
        store=False,
        readonly=True,
    )
    currency_id = fields.Many2one(
        "res.currency",
        string="Currency",
        related="invoice_id.currency_id",
        store=False,
        readonly=True,
    )
    amount = fields.Monetary(
        string="Amount to Charge",
        required=True,
        currency_field="currency_id",
    )
    token_id = fields.Many2one(
        "payment.token",
        string="Payment Method (Token)",
        required=True,
        domain="[('partner_id', '=', partner_id), ('company_id', '=', company_id)]",
    )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        invoice_id = self.env.context.get("default_invoice_id")
        if invoice_id:
            invoice = self.env["account.move"].browse(invoice_id).exists()
            if invoice and "amount" in fields_list:
                res.setdefault("amount", invoice.amount_residual)
        return res

    def _check_preconditions(self):
        """Basic sanity checks before attempting a charge.

        Keep this small and readable; we'll extend it later if needed.
        """
        self.ensure_one()
        invoice = self.invoice_id
        if not invoice:
            raise UserError(_("No invoice selected."))

        invoice.check_access("write")

        if invoice.state != "posted":
            raise UserError(_("Only posted invoices can be charged."))

        if invoice.move_type != "out_invoice":
            raise UserError(_("Only customer invoices can be charged with a token."))

        if invoice.amount_residual <= 0:
            raise UserError(_("The invoice has no outstanding amount to charge."))

        # Refuse a new charge while an earlier attempt on this invoice is
        # still in progress (draft/pending/authorized). Native online/portal
        # payments hide "Pay" while a transaction is pending for the same
        # reason: residual is unchanged until the in-flight transaction
        # reaches a final state (done/cancel/error), so without this guard a
        # resubmit would create a second transaction for the same residual
        # and both could later settle, charging the customer twice.
        in_progress_tx = invoice.transaction_ids.filtered(
            lambda tx: tx.state in ("draft", "pending", "authorized")
        )
        if in_progress_tx:
            raise UserError(_(
                "A payment attempt for this invoice is already in progress "
                "(transaction %(ref)s, status: %(state)s). Wait for it to "
                "complete before charging again."
            ) % {
                "ref": in_progress_tx[0].reference,
                "state": in_progress_tx[0].state,
            })

        if self.amount <= 0:
            raise UserError(_("The amount to charge must be strictly positive."))

        # Don't allow charging more than residual, with a tiny tolerance
        if self.amount - invoice.amount_residual > 1e-6:
            msg = _(
                "You cannot charge more than the remaining amount on the invoice.\n"
                "Amount to charge: %(charge).2f, Residual: %(residual).2f"
            ) % {"charge": self.amount, "residual": invoice.amount_residual}
            raise UserError(msg)

        if not self.token_id:
            raise UserError(_("Please select a saved payment method (token)."))

        if not self.token_id.active or self.token_id.company_id != invoice.company_id:
            raise UserError(_("Select an active payment method for the invoice company."))
        if self.token_id.partner_id != invoice.partner_id.commercial_partner_id:
            raise UserError(
                _(
                    "The selected token belongs to a different customer than the invoice."
                )
            )

    def _invoice_token_charge_context(self, token):
        """Context flags applied to the backend token-charge transaction.

        Standalone default (no markup-exemption bridge installed): this
        staff-initiated backend wizard has no checkout screen to disclose a
        markup fee on, so it unconditionally exempts the charge from
        ``account_payment_markup``'s checkout fee via ``skip_payment_markup``.
        ``payment_token_invoice_markup`` overrides this hook to make that
        exemption an opt-in, per payment method, setting instead.
        """
        return {"skip_payment_markup": True}

    def action_charge_with_token(self):
        """Create a payment.transaction and send a token payment request.

        We rely entirely on the standard payment framework and provider
        implementation. This wizard only wires the invoice + token into it,
        and logs everything for traceability.
        """
        self.ensure_one()
        self._check_preconditions()

        invoice = self.invoice_id
        token = self.token_id
        # payment.provider and payment.transaction are base.group_system-only in native
        # Odoo ACLs (addons/payment/security/ir.model.access.csv); native portal
        # controllers (addons/payment/controllers/portal.py) read/create these the same
        # way, in sudo mode, for a logged-in portal user. An ordinary internal billing
        # user (e.g. account.group_account_invoice, which only implies base.group_user)
        # needs the same treatment to charge a saved token from this backend wizard:
        # read the provider via sudo() here (only provider.id/display_name are read,
        # never credentials), and create/drive the transaction itself via sudo() below
        # so every subsequent call on that same recordset (_send_payment_request,
        # _post_process, state reads) inherits the sudoed environment.
        provider = token.sudo().provider_id

        if not provider:
            raise UserError(_("The selected token is not linked to a payment provider."))

        # NEW: Odoo 18 requires payment_method_id on payment.transaction
        payment_method = token.payment_method_id
        if not payment_method:
            raise UserError(_(
                "The selected token has no Payment Method set, so Odoo cannot create a transaction.\n"
                "Recreate the token via an online payment flow with 'Save payment method'."
            ))

        # Log intent before creating the transaction
        _logger.info(
            "Attempting backend token charge for invoice %s (id=%s) using token %s (id=%s) "
            "via provider %s (id=%s), payment_method=%s (id=%s) for amount %s %s",
            invoice.display_name,
            invoice.id,
            token.display_name,
            token.id,
            provider.display_name,
            provider.id,
            payment_method.display_name,
            payment_method.id,
            self.amount,
            invoice.currency_id.name,
        )

        invoice.message_post(
            body=_(
                "Attempting token charge of %(amount).2f %(currency)s using saved payment method "
                "'%(token)s' (provider: %(provider)s, payment method: %(pm)s)."
            )
                 % {
                     "amount": self.amount,
                     "currency": invoice.currency_id.name,
                     "token": token.display_name,
                     "provider": provider.display_name,
                     "pm": payment_method.display_name,
                 }
        )

        tx_vals = {
            "provider_id": provider.id,
            "payment_method_id": payment_method.id,  # <-- NEW (required)
            "token_id": token.id,
            "partner_id": invoice.partner_id.commercial_partner_id.id,
            "amount": self.amount,
            "currency_id": invoice.currency_id.id,
            "operation": "online_token",
            "invoice_ids": [Command.set([invoice.id])],
            "company_id": invoice.company_id.id,
        }

        # skip_payment_markup: an optional checkout-fee module (account_payment_markup)
        # may add a disclosed surcharge for a payer completing checkout themselves.
        # This wizard is a staff-initiated backend charge for the exact amount on an
        # already-posted invoice, with no checkout screen to disclose a fee on, so the
        # amount charged here must stay exactly "amount" with no fee added on top.
        # The exact context is resolved by _invoice_token_charge_context so an optional
        # bridge module (payment_token_invoice_markup) can make the exemption
        # conditional on the selected token's payment method without touching this
        # method; the standalone default below preserves the unconditional exemption.
        tx = self.env["payment.transaction"].sudo().with_context(
            **self._invoice_token_charge_context(token)
        ).create(tx_vals)

        # We log the transaction reference early for easier tracing
        _logger.info(
            "Created payment.transaction %s (id=%s) for invoice %s (id=%s)",
            tx.reference,
            tx.id,
            invoice.display_name,
            invoice.id,
        )

        invoice.message_post(
            body=_(
                "Created payment transaction %(tx)s (ID: %(tx_id)s) for backend token charge."
            )
                 % {"tx": tx.reference, "tx_id": tx.id}
        )

        # Request provider to perform the token payment.
        tx._send_payment_request()

        # This backend wizard has no browser polling the payment status page
        # (payment.controllers.post_processing.PaymentPostProcessing.poll_status)
        # and no guarantee the post-processing cron runs before the user looks
        # at the invoice, so neither of the two paths that normally invoke
        # native post-processing fires here. Trigger it synchronously instead,
        # exactly as the transaction form's "Process Transaction" button does
        # (payment.models.payment_transaction: action_post_process ->
        # _post_process()). _post_process() only acts on transactions already
        # in a final 'done'/'cancel' state and is otherwise a no-op, so a
        # pending or failed outcome is left untouched, and it is idempotent
        # (account_payment's override only creates the payment once, guarded
        # by tx.payment_id) if post-processing later runs again for the same
        # transaction (manual button, cron retry, or a replayed call).
        if not tx.is_post_processed:
            tx._post_process()

        # Provider may update state sync/async; we record current state for visibility
        invoice.message_post(
            body=_(
                "Sent payment request for transaction %(tx)s. Current state: %(state)s."
            )
                 % {"tx": tx.reference, "state": tx.state}
        )

        _logger.info(
            "Sent payment request for transaction %s (id=%s); state=%s",
            tx.reference,
            tx.id,
            tx.state,
        )

        # Close wizard and return to invoice
        action = invoice.action_view_invoice() if hasattr(invoice, "action_view_invoice") else None
        return action or {"type": "ir.actions.act_window_close"}
