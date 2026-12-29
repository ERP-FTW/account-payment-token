{'name': 'CardPointe One-time ACH',
 'version': '19.0.1.1.0',
 'license': 'LGPL-3',
 'author': 'ERP-FTW',
 'depends': ['payment_cardpointe'],
 'data': ['data/payment_method.xml', 'views/payment_provider.xml', 'views/payment_templates.xml'],
 'installable': True,
 'assets': {'web.assets_frontend': ['payment_cardpointe_ach/static/src/js/ach.js']}}
