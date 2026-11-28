import json
from unittest.mock import Mock

from eventyay_paypal.payment import Paypal
from eventyay_paypal.utils import paypal_captures


def test_shred_all_purchase_units_and_webhook_details():
    private = "buyer@example.org"
    capture = {
        "id": "CAP-1",
        "status": "COMPLETED",
        "amount": {"value": "10", "currency_code": "EUR"},
        "note_to_payer": private,
    }
    unit = {"payee": {"email_address": private}, "payments": {"captures": [capture]}}
    payment = Mock(info_data={"id": "ORDER-1", "payer": private, "purchase_units": [unit, unit]})
    entry = Mock(parsed_data={"id": "HOOK-1", "summary": private, "resource": capture})
    payment.order.all_logentries.return_value.filter.return_value.exclude.return_value = [entry]
    provider = Paypal.__new__(Paypal)
    provider.shred_payment_info(payment)
    assert private not in payment.info + entry.data
    payment.info_data = json.loads(payment.info)
    assert provider.matching_id(payment) == "CAP-1"
    assert [c["amount"]["value"] for c in paypal_captures(payment.info_data)] == ["10", "10"]
    assert json.loads(entry.data)["resource"]["id"] == "CAP-1"
    original = payment.info
    provider.shred_payment_info(payment)
    assert payment.info == original
