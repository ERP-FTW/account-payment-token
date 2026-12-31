# Manual checkout markup

On the payment method, under **Checkout Fee**, set **Markup (%)**, **Fee product**, and **Fee posting method** for the active company. Zero disables the fee. Checkout shows the fee and total on the amount selected, using the fee product’s mapped sales taxes.

For a posted invoice:

- **Reopen Invoice** (default, including upgrades): reopen the original, add the fee line, and repost before reconciliation. Odoo’s journal and period locks apply.
- **Debit Note**: keep the original posted. On success, post one immediately due fee debit note linked to the original. Apply the receipt to the fee first, then to the selected principal receivables. Use an automatic-capture provider and pay one customer invoice in its own currency. For an invoice with several open payment terms, select the offered installment or the full amount rather than entering an ambiguous partial amount.

Sales orders without an invoice still get an invoiceable fee line, draft invoices still take the fee on the original, and standalone payment links keep their existing behavior. Refunds continue to use the provider's native refund flow; they do not create another fee.

For a staff invoice charge using the saved-token wizard, install the optional
`payment_token_invoice_markup` addon to control the exemption per payment method.
The wizard otherwise charges the entered invoice amount.
