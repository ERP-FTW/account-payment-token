from odoo.addons.account_payment.controllers.payment import PaymentPortal


class MarkupPaymentPortal(PaymentPortal):

    def _create_transaction(self, *args, custom_create_values=None, **kwargs):
        # Odoo otherwise uses this choice only to build the transaction reference.
        if 'name_next_installment' in kwargs:
            custom_create_values = {
                **(custom_create_values or {}),
                'markup_installment_reference': kwargs['name_next_installment'],
            }
        return super()._create_transaction(*args, custom_create_values=custom_create_values, **kwargs)