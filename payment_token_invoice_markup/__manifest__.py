{
    "name": "Payment Token Invoice Markup Exemption",
    "summary": "Per-payment-method opt-in checkout-fee exemption for staff Charge with Saved Card",
    "version": "19.0.1.0.0",
    "category": "Accounting/Payment Providers",
    "license": "LGPL-3",
    "author": "ERP-FTW",
    "depends": [
        "payment_token_invoice",
        "account_payment_markup",
    ],
    "data": [
        "views/payment_method_views.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": False,
}
