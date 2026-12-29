# Payment Token Invoice Markup Exemption

Bridges `account_payment_markup` (the checkout fee) and `payment_token_invoice`
(the staff "Charge with Saved Card" backend wizard).

On its own, `payment_token_invoice`'s wizard always charges the exact invoice
amount, with no checkout fee, because that backend route has no checkout
screen to disclose a fee on. Installing this module turns that into a
default-off, per-payment-method choice: **Exempt saved-card invoice charge
from fee**, next to **Markup (%)** on the payment method form.

- Off (default): the staff wizard charges the configured fee too, same as a
  portal/online charge through that method.
- On: the staff wizard charges exactly the invoice amount, with no fee.

Portal/online checkout is never affected by this setting in either case: it
always shows and charges the configured fee.
