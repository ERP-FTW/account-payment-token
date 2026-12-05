from odoo import fields, models


class PaymentMethod(models.Model):
    _inherit = "payment.method"

    # The fee rate and its staff exemption are both configured per company.
    markup_exemption = fields.Boolean(
        "Exempt saved-card invoice charge from fee",
        company_dependent=True,
        default=False,
        help=(
            "When enabled, staff using 'Charge with Saved Card' on a posted "
            "invoice with a token for this payment method skip the checkout "
            "fee configured above (Markup % / Fee product): the invoice is "
            "charged exactly the requested amount, with no fee added.\n"
            "Portal/online checkout always applies the configured fee, "
            "regardless of this setting -- it has a checkout screen to "
            "disclose the fee on, so it is never exempted here."
        ),
    )
