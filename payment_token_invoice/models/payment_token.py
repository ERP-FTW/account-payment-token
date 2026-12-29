from odoo import fields, models


class PaymentToken(models.Model):
    _inherit = 'payment.token'

    def _search_display_name(self, operator, value):
        # The invoice already scopes the customer. Searching the masked details
        # avoids a provider-name lookup that billing users cannot perform.
        if value and self.env.context.get('invoice_token_picker'):
            return fields.Domain('payment_details', operator, value)
        return super()._search_display_name(operator, value)
