from unittest.mock import patch

import pytest
import requests
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.http import QueryDict

from accounts.forms import RegistrationForm
from messages.forms import MessageReplyFormWithCaptcha
from sounds.forms import FlagForm
from support.forms import ContactForm
from utils.turnstile import RESPONSE, check_configuration


@pytest.fixture
def provider(settings):
    settings.TURNSTILE_TEST_MODE = False
    settings.TURNSTILE_PRODUCTION = True
    settings.TURNSTILE_HOSTNAME = "freevs.com.br"
    settings.TURNSTILE_SITE_KEY = "fixture"
    settings.TURNSTILE_SECRET_KEY = settings.TURNSTILE_SITE_KEY
    with patch("utils.turnstile.requests.post") as post:
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"success": True, "hostname": "freevs.com.br", "action": "contact"}
        yield post


@pytest.mark.parametrize(
    "form,action",
    [
        (RegistrationForm, "register"),
        (ContactForm, "contact"),
        (MessageReplyFormWithCaptcha, "private_message"),
        (FlagForm, "sound_flag"),
    ],
)
def test_action(provider, form, action):
    provider.return_value.json.return_value["action"] = action
    assert form.base_fields["turnstile"].clean("token") == "token"
    provider.assert_called_once()


@pytest.mark.parametrize("values", [[], [""], [" "], ["a", "b"], ["x" * 2049]])
def test_local_rejection(provider, values):
    data = QueryDict(mutable=True)
    data.setlist(RESPONSE, values)
    assert ContactForm(data).has_error("turnstile")
    provider.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        {"success": False},
        {"success": 1},
        {"action": "register"},
        {"hostname": "www.freevs.com.br"},
        {"success": False, "error-codes": ["timeout-or-duplicate"]},
        None,
        [],
    ],
)
def test_rejection(provider, invalid):
    result = provider.return_value.json
    result.return_value = {**result.return_value, **invalid} if isinstance(invalid, dict) else invalid
    with pytest.raises(ValidationError):
        ContactForm.base_fields["turnstile"].clean("token")
    provider.assert_called_once()


@pytest.mark.parametrize("failure", [requests.Timeout(), requests.ConnectionError(), 503, 302, ValueError()])
def test_unavailable(provider, failure):
    if isinstance(failure, int):
        provider.return_value.status_code = failure
    elif isinstance(failure, ValueError):
        provider.return_value.json.side_effect = failure
    else:
        provider.side_effect = failure
    with pytest.raises(ValidationError):
        ContactForm.base_fields["turnstile"].clean("token")
    provider.assert_called_once()


def test_configuration(provider, settings):
    check_configuration()
    for key in ["", " ", "1x000-test", "2x000-test", "3x000-test"]:
        settings.TURNSTILE_SECRET_KEY = key
        with pytest.raises(ImproperlyConfigured):
            check_configuration()


@pytest.mark.django_db
def test_registration_email_error(client, provider):
    provider.return_value.json.return_value["action"] = "register"
    response = client.post(
        "/home/registration_modal/",
        {
            "email1": "invalid",
            "email2": "clear@example.org",
            RESPONSE: "one-use",
        },
    )
    assert response.status_code == 200
    assert b"clear@example.org" not in response.content and b"one-use" not in response.content
    provider.assert_called_once()


@pytest.mark.django_db
def test_contact(client, provider, settings):
    settings.USE_ZENDESK_FOR_SUPPORT_REQUESTS = False
    data = {"your_email": "user@example.org", "subject": "Test", "message": "Test"}
    with patch("support.views.send_email_to_support", return_value=True) as send:
        client.post("/contact/", data)
        send.assert_not_called()
        client.post("/contact/", {**data, RESPONSE: "token"})
        send.assert_called_once()


@pytest.mark.django_db
def test_flag(client, provider, load_fixtures):
    from sounds.models import Flag, Sound

    load_fixtures(["licenses", "sounds"])
    sound = Sound.objects.filter(moderation_state="OK", processing_state="OK").first()
    url = f"/people/{sound.user.username}/sounds/{sound.id}/flag/?ajax=1"
    data = {"email": "user@example.org", "reason_type": "I", "reason": "Test", RESPONSE: "token"}
    count = Flag.objects.count()
    with patch("sounds.views.send_mail_template_to_support") as notify:
        rejected = client.post(url, data)
        assert rejected.status_code == 200
        assert b"data-native-select" in rejected.content
        assert rejected.context["flag_form"]["reason_type"].value() == "I"
        notify.assert_not_called()
        assert Flag.objects.count() == count
        provider.return_value.json.return_value["action"] = "sound_flag"
        assert client.post(url, data).json()["success"]
        notify.assert_called_once()
        assert Flag.objects.count() == count + 1


@pytest.mark.django_db
def test_messages(client, provider, django_user_model):
    from django.urls import reverse

    from messages.models import Message

    sender = django_user_model.objects.create_user(username="sender", email="sender@example.org")
    django_user_model.objects.create_user(username="receiver", email="receiver@example.org")
    client.force_login(sender)
    data = {"to": "receiver", "subject": "Message test", "body": "Draft text", RESPONSE: "token"}
    with patch.object(type(sender.profile), "is_blocked_for_spam_reports", return_value=True):
        assert b"Draft text" in client.post(reverse("messages-new"), data).content
        provider.assert_not_called()
    client.post(reverse("messages-new"), data)
    provider.assert_called_once()
    assert not Message.objects.exists()
    provider.return_value.json.return_value["action"] = "private_message"
    with patch("messages.views.send_mail_template") as notify:
        assert client.post(reverse("messages-new"), data).status_code == 302
        notify.assert_called_once()
        assert Message.objects.count() == 2


@pytest.mark.django_db
def test_registration_redirect(client, provider, django_user_model, mailoutbox):
    provider.return_value.json.return_value["action"] = "register"
    data = {
        "username": "testregister",
        "email1": "new@example.org",
        "email2": "new@example.org",
        "accepted_tos": "on",
        "password1": "passw0rd!XYZ",
        RESPONSE: "token",
    }
    response = client.post(
        "/home/registration_modal/?next=%2F%3Fregistration%3D1%26artista%3D1%26feedbackRegistration%3D1%23faixas",
        data,
    )
    assert response.json()["redirectURL"] == "/?artista=1&feedbackRegistration=1#faixas"
    assert django_user_model.objects.filter(username="testregister").count() == 1
    assert len(mailoutbox) == 1
    provider.assert_called_once()


@pytest.mark.django_db
def test_contact_authenticated(client, provider, django_user_model, settings):
    settings.USE_ZENDESK_FOR_SUPPORT_REQUESTS = True
    user = django_user_model.objects.create_user(username="tester", email="tester@example.org")
    client.force_login(user)
    data = {"your_email": user.email, "subject": "Test", "message": "Test", RESPONSE: "token"}
    with patch("support.views.send_to_zendesk", return_value=True) as send:
        provider.return_value.status_code = 500
        client.post("/contact/", data)
        send.assert_not_called()
        provider.return_value.status_code = 200
        client.post("/contact/", data)
        send.assert_called_once()
