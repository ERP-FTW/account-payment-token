# Manual checkout markup

On the payment method, set **Markup (%)** and **Fee product**. Zero disables the fee. Checkout shows the fee and total using the product’s normal sales taxes.

When payment succeeds, a sales order gets an invoiceable fee product line. When paying an existing invoice, the fee goes on that invoice. For a posted invoice, Odoo reopens the original, adds the product, and reposts it before reconciling the payment. Odoo’s journal and period locks apply. This also applies to staff using the payment link or an invoice payment with a supported saved token.
