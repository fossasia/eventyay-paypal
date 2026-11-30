import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import DatabaseError
from django.test import RequestFactory
from django.utils.timezone import now
from django_scopes import scope
from eventyay.base.models import Event, LogEntry, Order, OrderPayment, Organizer

from eventyay_paypal import views
from eventyay_paypal.payment import Paypal
from eventyay_paypal.utils import paypal_captures


def test_shred_all_purchase_units_and_webhook_details(monkeypatch):
    monkeypatch.setattr("eventyay_paypal.payment.transaction", SimpleNamespace(atomic=nullcontext))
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
    provider.event = Mock()
    provider.shred_payment_info(payment)
    assert private not in payment.info + entry.data
    payment.info_data = json.loads(payment.info)
    assert provider.matching_id(payment) == "CAP-1"
    assert [c["amount"]["value"] for c in paypal_captures(payment.info_data)] == ["10", "10"]
    assert json.loads(entry.data)["resource"]["id"] == "CAP-1"
    original = payment.info
    provider.shred_payment_info(payment)
    assert payment.info == original


def test_verified_webhook_logs_only_reconciliation_fields(monkeypatch):
    event = Mock()
    order = Mock(is_anonymized=True)
    payment = Mock(order=order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    event_data = {
        "id": "HOOK-1",
        "resource_type": "capture",
        "event_type": "PAYMENT.CAPTURE.COMPLETED",
        "summary": "buyer@example.org",
        "resource": {"id": "CAP-1", "status": "COMPLETED", "payer": {"email": "buyer@example.org"}},
    }
    signature_check = Mock(return_value=True)
    monkeypatch.setattr(views, "Paypal", Mock())
    monkeypatch.setattr(views, "parse_webhook_event", Mock(return_value=(event, "CAP-1", None)))
    monkeypatch.setattr(views, "check_webhook_signature", signature_check)
    monkeypatch.setattr(views, "extract_order_and_payment", Mock(return_value=({"status": "COMPLETED"}, payment)))
    request = RequestFactory().post("/webhook/", event_data, content_type="application/json")

    assert views.webhook(request).status_code == 200

    assert signature_check.call_args.args[2] == event_data
    order.log_action.assert_called_once_with(
        "eventyay.plugins.eventyay_paypal.event",
        data={
            "id": "HOOK-1",
            "resource_type": "capture",
            "event_type": "PAYMENT.CAPTURE.COMPLETED",
            "resource": {"id": "CAP-1", "status": "COMPLETED"},
        },
    )


@pytest.mark.django_db
def test_scrub_rolls_back_payment_and_prior_log_writes(monkeypatch):
    organizer = Organizer.objects.create(name="Organizer", slug="organizer")
    event = Event.objects.create(organizer=organizer, name="Event", slug="event", date_from=now())
    action = "eventyay.plugins.eventyay_paypal.event"
    with scope(organizer=organizer, event=event):
        order = Order.objects.create(event=event, total=10, expires=now())
        payment = order.payments.create(provider="paypal", state=OrderPayment.PAYMENT_STATE_CONFIRMED, amount=10)
        payment.info_data = {"id": "ORDER-1", "payer": "buyer@example.org"}
        payment.save(update_fields=["info"])
        order.log_action(action, data={"id": "HOOK-1", "summary": "buyer@example.org"})
        order.log_action(action, data={"id": "HOOK-2", "summary": "buyer@example.org"})

        real_save = LogEntry.save
        completed_updates = 0

        def fail_on_second_update(entry, *args, **kwargs):
            nonlocal completed_updates
            if completed_updates:
                raise DatabaseError("Simulated failure")
            real_save(entry, *args, **kwargs)
            completed_updates += 1

        monkeypatch.setattr(LogEntry, "save", fail_on_second_update)
        with pytest.raises(DatabaseError, match="Simulated failure"):
            Paypal(event).shred_payment_info(payment)

        payment.refresh_from_db()
        assert payment.info_data == {"id": "ORDER-1", "payer": "buyer@example.org"}
        logs = order.all_logentries().filter(action_type=action)
        assert logs.count() == 2
        assert all(not log.shredded and log.parsed_data["summary"] == "buyer@example.org" for log in logs)
