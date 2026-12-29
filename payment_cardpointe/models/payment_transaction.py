# Part of Odoo. See LICENSE file for full copyright and licensing details.
import re
import math
import uuid
from odoo import _, fields, models
from odoo.exceptions import ValidationError
from odoo.addons.payment import utils


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    cp_order_id = fields.Char(readonly=True, copy=False, index=True)
    cp_merchant_id = fields.Char(readonly=True, copy=False)
    cp_submitted_amount = fields.Monetary(readonly=True, copy=False)
    cp_submitted_at = fields.Datetime(readonly=True, copy=False)
    cp_currency_id = fields.Many2one('res.currency', readonly=True, copy=False)

    _cp_order_unique = models.Constraint('unique(cp_order_id)', 'Gateway order reference must be unique.')

    def _get_specific_processing_values(self, processing_values):
        values = super()._get_specific_processing_values(processing_values)
        if self.provider_code == 'cardpointe':
            values['access_token'] = utils.generate_access_token(self.reference, self.partner_id.id, self.amount, self.currency_id.id, self.provider_id.id)
        return values

    def _cp_prepare_authorization(self, token, options):
        if self.payment_method_id.code != 'card':
            raise ValidationError('Unsupported CardPointe payment method.')
        return None, {}

    def _cp_process(self, token=None, *, durable=False, **options):
        self.ensure_one()
        self.env.cr.execute('SELECT id FROM payment_transaction WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        p = self.provider_id
        cfg = p.cardpointe_merchant_config_id
        mid = cfg.mid if cfg else p.cardpointe_mid
        if self.provider_code != 'cardpointe' or p.company_id != self.company_id or (cfg and cfg.company_id != self.company_id):
            raise ValidationError('Payment merchant/company mismatch.')
        if self.state in ('done', 'authorized', 'error', 'cancel'):
            return {'state': self.state, 'redirect_url': '/payment/status'}
        if self.cp_order_id:
            try:
                response = p._cp_online_request('GET', 'inquireByOrderid/%s/%s' % (self.cp_order_id, self.cp_merchant_id))
            except Exception:
                response = {}
            self._cp_apply_response(response)
            return {'state': self.state, 'redirect_url': '/payment/status'}
        # 'validation' is Contacts > Add Card (payment_token_partner_form): a card-on-file
        # verification with no purchase, submitted through this same hosted form/endpoint.
        is_validation = self.operation == 'validation'
        if (p.state not in ('enabled', 'test') or self.operation not in ('online_direct', 'validation')
                or not mid):
            raise ValidationError('Online payment is not available.')
        if not is_validation and self.amount <= 0:
            raise ValidationError('Online payment is not available.')
        if self.payment_method_id not in p.payment_method_ids or not self.payment_method_id.active:
            raise ValidationError('This payment method is not enabled.')
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9]{10,64}', token):
            raise ValidationError('Complete the secure hosted payment form.')
        result, extra = self._cp_prepare_authorization(token, options)
        if result:
            return result
        self.with_context(starting_payment_authorization=True)._set_pending(
            state_message='Waiting for CardPointe to confirm this payment.')
        self.write({
            'cp_order_id': 'CP' + uuid.uuid4().hex[:16],
            'cp_merchant_id': mid,
            'cp_submitted_amount': self.amount,
            'cp_submitted_at': fields.Datetime.now(),
            'cp_currency_id': self.currency_id.id,
        })
        payload = {'merchid': mid, 'orderid': self.cp_order_id, 'amount': '%.2f' % self.amount, 'currency': self.currency_id.name, 'account': token, 'capture': 'n' if is_validation else 'y', 'ecomind': 'E', **extra}
        if is_validation:
            # Processor-supported card-on-file verification: ask CardPointe for a reusable
            # gateway profile without capturing a purchase (customer-initiated, unscheduled).
            payload.update(profile='Y', cof='C', cofscheduled='N')
        if durable:
            self.env.cr.commit()  # Save the order before sending the debit.
        try:
            response = p._cp_online_request('PUT', 'auth', payload)
        except Exception:
            # An exception after send is UNKNOWN, never a decline or permission to retry.
            response = {}
        finally:
            payload.pop('account', None)
        self._cp_apply_response(response, direct=True)
        return {'state': self.state, 'redirect_url': '/payment/status'}

    def _cp_apply_response(self, response, *, direct=False):
        self.env.cr.execute('SELECT id FROM payment_transaction WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if self.state in ('done', 'authorized', 'error', 'cancel') or not response:
            return
        if not response.get('ok'):
            status = response.get('http_status')
            if direct and status in (400, 401, 403, 404, 405, 406, 415, 422):
                self._set_error(f'CardPointe rejected the authorization request (HTTP {status}).')
            return
        data = response.get('data')
        if not isinstance(data, dict):
            return

        # Direct replies belong to this HTTP request. Inquiries must identify the saved order.
        # BPAY can return its processor MID for ACH on both paths. Keep using the saved
        # request MID for inquiries; equality with the response MID is not expected.
        order_ids = [data[k] for k in ('orderId', 'orderid') if k in data]
        if not direct and (not order_ids or not data.get('merchid')):
            return
        if any(value != self.cp_order_id for value in order_ids):
            return
        if data.get('retref'):
            self._cardpointe_set_provider_reference(data)
        self._process('cardpointe', data)

    def _extract_amount_data(self, payment_data):
        if self.provider_code != 'cardpointe':
            return super()._extract_amount_data(payment_data)
        if payment_data.get('respstat') != 'A' or not payment_data.get('retref'):
            return None
        try:
            amount = float(payment_data['amount'])
        except (KeyError, ValueError, TypeError):
            amount = 0.0
        return {
            'amount': amount if math.isfinite(amount) else 0.0,
            'currency_code': payment_data.get('currency') or self.cp_currency_id.name,
        }

    def _apply_updates(self, payment_data):
        if self.provider_code != 'cardpointe':
            return super()._apply_updates(payment_data)
        status = payment_data.get('respstat')
        # A processor description can include the rejected account number.
        description = re.sub(r'\d{6,}', '***', str(payment_data.get('resptext') or '')[:180])
        detail = ' '.join(str(item) for item in
                          (payment_data.get('respproc'), payment_data.get('respcode'), description) if item)
        message = f'CardPointe: {detail}' if detail else ''
        if status == 'A' and payment_data.get('retref'):
            self._set_done(state_message=message or 'CardPointe accepted the payment.')
        elif status == 'C':
            self._set_error(message or 'CardPointe declined the payment.')
        elif message:
            self.state_message = message

    def _cp_mask_account(self, payment_data):
        """A display-safe last4 derived from the gateway's own masked account echo.

        CardPointe never returns the raw PAN once a hosted token is used; this only
        keeps the last digits for the token's display name, never the account value.
        """
        digits = re.sub(r'\D', '', str(payment_data.get('account') or ''))
        return digits[-4:] if len(digits) >= 4 else '0000'

    def _extract_token_values(self, payment_data):
        if self.provider_code != 'cardpointe':
            return super()._extract_token_values(payment_data)
        # The reusable credential is the gateway profile/account pair, kept distinct
        # from this transaction's own retrieval reference (retref, on provider_reference).
        profile_id = payment_data.get('profileid') or payment_data.get('profile_id')
        account_id = payment_data.get('acctid') or payment_data.get('accountid') or payment_data.get('account_id')
        if not profile_id or not account_id:
            return {}
        return {
            'payment_details': _('Card •••• %s', self._cp_mask_account(payment_data)),
            'provider_ref': '%s/%s' % (profile_id, account_id),
        }

    def _send_payment_request(self):
        """Hook used by Odoo to charge a saved CardPointe payment token (e.g. the
        invoice token wizard). Builds and sends its own gateway request rather than
        delegating to `_cp_process`, which only accepts a fresh hosted-form token.
        """
        super()._send_payment_request()
        if self.provider_code != 'cardpointe':
            return
        self.ensure_one()
        self.env.cr.execute('SELECT id FROM payment_transaction WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if self.state in ('done', 'authorized', 'error', 'cancel'):
            return
        token = self.token_id
        p = self.provider_id
        cfg = p.cardpointe_merchant_config_id
        mid = cfg.mid if cfg else p.cardpointe_mid
        if not token or not token.active:
            raise ValidationError(_('CardPointe: a saved payment method is required for this charge.'))
        if (token.provider_id != p or not self.partner_id
                or token.partner_id != self.partner_id.commercial_partner_id
                or token.company_id != self.company_id):
            raise ValidationError(_(
                'CardPointe: the saved payment method does not belong to this customer.'
            ))
        if p.state not in ('enabled', 'test') or not mid:
            raise ValidationError(_('Online payment is not available.'))
        if self.amount <= 0:
            raise ValidationError(_('The amount to charge must be strictly positive.'))
        if not self.payment_method_id or not self.payment_method_id.active:
            raise ValidationError(_('This payment method is not enabled.'))
        if self.cp_order_id:
            # A retry of this exact transaction is resolved by inquiry; never resent blind.
            try:
                response = p._cp_online_request(
                    'GET', 'inquireByOrderid/%s/%s' % (self.cp_order_id, self.cp_merchant_id)
                )
            except Exception:
                response = {}
            self._cp_apply_response(response)
            return
        profile_ref = (token.provider_ref or '').strip()
        if '/' not in profile_ref:
            raise ValidationError(_(
                'CardPointe: the saved payment method is missing its gateway profile reference.'
            ))
        self.with_context(starting_payment_authorization=True)._set_pending(
            state_message='Waiting for CardPointe to confirm this payment.')
        self.write({
            'cp_order_id': 'CP' + uuid.uuid4().hex[:16],
            'cp_merchant_id': mid,
            'cp_submitted_amount': self.amount,
            'cp_submitted_at': fields.Datetime.now(),
            'cp_currency_id': self.currency_id.id,
        })
        payload = {
            'merchid': mid, 'orderid': self.cp_order_id, 'amount': '%.2f' % self.amount,
            'currency': self.currency_id.name, 'profile': profile_ref, 'capture': 'y',
            # Merchant-initiated, one-time use of a stored credential: this is an
            # operator-triggered on-demand invoice charge, not a recurring billing
            # schedule, so cofscheduled must be 'N' and ecomind must not be 'R'
            # (recurring). 'T' (Telephone/Mail) matches this module's existing
            # ecomind vocabulary (see pos_cardpointe_poc) for a merchant-keyed,
            # card-not-present charge that is neither an interactive ecommerce
            # session nor a scheduled/recurring payment.
            'ecomind': 'T', 'cof': 'M', 'cofscheduled': 'N',
        }
        try:
            response = p._cp_online_request('PUT', 'auth', payload)
        except Exception:
            # An exception after send is UNKNOWN, never a decline or permission to retry.
            response = {}
        self._cp_apply_response(response, direct=True)
