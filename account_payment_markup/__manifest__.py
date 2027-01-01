{
    'name': 'Account Payment Markup',
    'version': '19.0.4.0.1',
    'category': 'Accounting/Payment Providers',
    'summary': 'Add the selected payment method’s fee product at checkout',
    'depends': ['account_payment', 'account_debit_note'],
    'data': ['views/online_method.xml', 'views/payment_portal_templates.xml'],
    'assets': {
        'web.assets_frontend': [
            'account_payment_markup/static/src/checkout.css',
            'account_payment_markup/static/src/payment_form.js',
        ],
    },
    'license': 'LGPL-3',
}
