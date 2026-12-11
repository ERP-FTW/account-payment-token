/** @odoo-module **/
import { PaymentForm } from '@payment/interactions/payment_form';
import { patch } from '@web/core/utils/patch';
import { _t } from '@web/core/l10n/translation';
import '@payment_cardpointe/js/payment_form';

patch(PaymentForm.prototype, {
    async _cpPrepareToken(form) {
        const fields = form.querySelector('.o_cp_bank_fields');
        if (!fields) return super._cpPrepareToken(form);

        const routingInput = fields.querySelector('.o_cp_routing');
        const accountInput = fields.querySelector('.o_cp_account');
        const routing = routingInput.value.trim();
        const account = accountInput.value.trim();
        if (!/^\d{9}$/.test(routing) || !account || account.includes('/')) {
            return _t('Enter a nine-digit routing number and a separate bank account number.');
        }
        if (!fields.dataset.url) return _t('The bank payment service is unavailable.');

        try {
            const response = await fetch(fields.dataset.url, {
                method: 'POST',
                credentials: 'omit',
                redirect: 'error',
                referrerPolicy: 'no-referrer',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ account: routing + '/' + account }),
                signal: AbortSignal.timeout(20000),
            });
            const data = await response.json();
            if (!response.ok || String(data?.errorcode) !== '0' ||
                typeof data.token !== 'string' || !/^[A-Za-z0-9]{10,64}$/.test(data.token)) {
                return _t('Fiserv could not tokenize the bank details. Check both numbers and try again.');
            }
            if (!form.isConnected || this._cpSelectedForm() !== form ||
                routing !== routingInput.value.trim() || account !== accountInput.value.trim()) {
                return _t('The payment details changed. Review them and press Pay again.');
            }
            const error = this._cpFormError(form, false);
            if (error) return error;
            this._cpTokens.set(form, data.token);
            routingInput.value = accountInput.value = '';
            return null;
        } catch {
            return _t('Could not reach the bank payment service. Try again.');
        }
    },
    _cpFormError(form, retry) {
        const bank = form.querySelector('.o_cp_ach');
        if (bank && !retry && (!bank.querySelector('.o_cp_consent').checked ||
                              !bank.querySelector('.o_cp_account_class:checked'))) {
            return _t('Select a bank account type and authorize the displayed amount.');
        }
        return super._cpFormError(form, retry);
    },
    _cpFormValues(form) {
        const values = super._cpFormValues(form);
        const bank = form.querySelector('.o_cp_ach');
        if (bank) {
            values.consent = bank.querySelector('.o_cp_consent').checked;
            values.account_class = bank.querySelector('.o_cp_account_class:checked')?.value;
            values.consent_amount = bank.dataset.consentAmount;
            values.consent_version = bank.dataset.consentVersion;
        }
        return values;
    },
});
