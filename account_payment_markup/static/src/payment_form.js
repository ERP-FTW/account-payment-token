import { patch } from '@web/core/utils/patch';
import { PaymentForm } from '@payment/interactions/payment_form';

patch(PaymentForm.prototype, {
    _prepareTransactionRouteParams() {
        const params = super._prepareTransactionRouteParams(...arguments);
        const reference = this.el.dataset.markupInstallmentReference;
        if (reference && this.el.closest('#pay_with')?.querySelector('#o_payment_installments_tab.active')) {
            params.name_next_installment = reference;
        }
        return params;
    },
});