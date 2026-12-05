from odoo import _, api, fields, models
from odoo.exceptions import UserError


class AccountMove(models.Model):
    _inherit = "account.move"

    can_charge_saved_card = fields.Boolean(compute="_compute_can_charge_saved_card")

    @api.depends("move_type", "state", "amount_residual", "currency_id", "company_id",
                 "commercial_partner_id.payment_token_ids.active",
                 "commercial_partner_id.payment_token_ids.company_id")
    @api.depends_context("uid")
    def _compute_can_charge_saved_card(self):
        for invoice in self:
            invoice.can_charge_saved_card = (
                invoice.move_type == "out_invoice"
                and invoice.state == "posted"
                and invoice.currency_id.compare_amounts(invoice.amount_residual, 0) > 0
                and any(token.active and token.company_id == invoice.company_id
                        for token in invoice.commercial_partner_id.payment_token_ids)
            )

    def action_open_token_payment_wizard(self):
        self.ensure_one()
        if not self.can_charge_saved_card:
            raise UserError(_("A posted customer invoice with a balance due and an active saved payment method is required."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Charge with Saved Card"),
            "res_model": "account.invoice.token.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_invoice_id": self.id},
        }
