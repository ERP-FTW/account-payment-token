from odoo import models


class AccountInvoiceTokenWizard(models.TransientModel):
    _inherit = "account.invoice.token.wizard"

    def _invoice_token_charge_context(self, token):
        """Make the backend saved-card charge's fee exemption opt-in.

        ``payment_token_invoice`` on its own unconditionally exempts this
        wizard's charge from ``account_payment_markup``'s checkout fee
        (there is no checkout screen here to disclose a fee on). With this
        bridge installed, that exemption is applied only when the SELECTED
        TOKEN's own payment method has been explicitly configured with
        ``markup_exemption`` enabled; otherwise the staff charge takes the
        same configured fee a portal/online charge would.

        Only this wizard calls this hook (see
        ``AccountInvoiceTokenWizard.action_charge_with_token``), so no other
        payment route is affected: portal/online checkout, and any other
        caller of ``payment.transaction.create()``, never consult this
        field and always keep the baseline checkout-fee behavior.
        """
        method = token.payment_method_id.sudo().with_company(
            self.company_id or token.company_id or self.env.company
        )
        if method.markup_exemption:
            return {"skip_payment_markup": True}
        return {}
