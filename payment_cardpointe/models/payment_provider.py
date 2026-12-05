# Part of Odoo. See LICENSE file for full copyright and licensing details.
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from odoo import _, api, models
from odoo.addons.payment import utils as payment_utils


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    def _get_default_payment_method_codes(self):
        return ['card'] if self.code == 'cardpointe' else super()._get_default_payment_method_codes()

    @api.depends('code')
    def _compute_feature_support_fields(self):
        super()._compute_feature_support_fields()
        self.filtered(lambda provider: provider.code == 'cardpointe').support_tokenization = True

    @api.model
    def _get_compatible_providers(
        self, company_id, partner_id, amount, currency_id=None, force_tokenization=False,
        is_express_checkout=False, is_validation=False, report=None, **kwargs
    ):
        providers = super()._get_compatible_providers(
            company_id, partner_id, amount, currency_id=currency_id, force_tokenization=force_tokenization,
            is_express_checkout=is_express_checkout, is_validation=is_validation, report=report, **kwargs)
        unavailable = providers.filtered(lambda p: p.code == 'cardpointe' and not p._cp_tokenizer_url('card'))
        payment_utils.add_to_report(report, unavailable, available=False,
                                    reason=_("Configure the CardPointe merchant’s hosted tokenizer URL."))
        return providers - unavailable

    def _cp_tokenizer_url(self, method_code):
        self.ensure_one()
        cfg = self.cardpointe_merchant_config_id
        url = ((cfg.tokenizer_url if cfg else self.cardpointe_tokenizer_url) or '').strip()
        gateway = cfg.gateway_base_url if cfg else self.cardpointe_api_base
        source = url or (gateway or '').strip()
        try:
            parts = urlsplit(source)
            if (parts.scheme != 'https' or not (parts.hostname or '').endswith('.cardconnect.com')
                    or parts.username is not None or '\\' in source):
                return False
            port = parts.port
        except ValueError:
            return False
        origin = f'{parts.hostname}:{port}' if port is not None else parts.hostname
        # An explicit tokenizer keeps its options. Otherwise use the hosted form on this gateway site.
        path = parts.path if url else '/itoke/ajax-tokenizer.html'
        params = dict(parse_qsl(parts.query)) if url else {'useexpiry': 'true', 'usecvv': 'true'}
        params.update(enhancedresponse='true', tokenizewheninactive='true', inactivityto='1000')
        return urlunsplit((parts.scheme, origin, path, urlencode(params), ''))

    def _cp_online_request(self, method, endpoint, payload=None):
        self.ensure_one()
        return self.with_context(cardpointe_online_private=True)._cardpointe_request(method, endpoint, payload=payload)
