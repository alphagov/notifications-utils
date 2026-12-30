import urllib

import pytest
from cryptography.fernet import Fernet
from itsdangerous import BadSignature, SignatureExpired

from notifications_utils.url_safe_token import check_token, disallowed_characters_re, generate_token


def test_should_return_payload_from_signed_and_encrypted_token():
    payload = "email@something.com"
    key = Fernet.generate_key().decode()
    token = generate_token(payload, "secret-key", "dangerous-salt", key)
    token = urllib.parse.unquote(token)
    assert payload == check_token(token, "secret-key", "dangerous-salt", 30, key)


def test_return_none_when_token_is_expired_and_encrypted():
    max_age = -1000
    payload = "some_payload"
    key = Fernet.generate_key().decode()
    token = generate_token(payload, "secret-key", "dangerous-salt", key)
    token = urllib.parse.unquote(token)
    try:
        assert check_token(token, "secret-key", "dangerous-salt", max_age, key) is None
        pytest.fail("Expected a SignatureExpired exception")
    except SignatureExpired:
        pass


def test_should_throw_exception_when_encryped_token_is_tampered_with():

    key = Fernet.generate_key().decode()
    try:
        check_token("1", "secret-key", "dangerous-salt", 30, key)
        pytest.fail()
    except BadSignature:
        pass


def test_should_return_payload_from_signed_and_not_encrypted_token_even_when_encryption_possible():
    payload = "email@something.com"
    key = Fernet.generate_key().decode()
    token = generate_token(payload, "secret-key", "dangerous-salt")
    token = urllib.parse.unquote(token)
    assert payload == check_token(token, "secret-key", "dangerous-salt", 30, key)


def test_should_return_payload_from_signed_token():
    payload = "email@something.com"
    token = generate_token(payload, "secret-key", "dangerous-salt")
    token = urllib.parse.unquote(token)
    assert payload == check_token(token, "secret-key", "dangerous-salt", 30)


def test_should_throw_exception_when_token_is_tampered_with():
    import uuid

    token = generate_token(str(uuid.uuid4()), "secret-key", "dangerous-salt")
    try:
        check_token(token + "qerqwer", "secret-key", "dangerous-salt", 30)
        pytest.fail()
    except BadSignature:
        pass


def test_return_none_when_token_is_expired():
    max_age = -1000
    payload = "some_payload"
    token = generate_token(payload, "secret-key", "dangerous-salt")
    token = urllib.parse.unquote(token)
    try:
        assert check_token(token, "secret-key", "dangerous-salt", max_age) is None
        pytest.fail("Expected a SignatureExpired exception")
    except SignatureExpired:
        pass


@pytest.mark.parametrize(
    "token,expect_search_result",
    (
        ("blah/", True),
        ("+", True),
        ("%20", True),
        ("?&yes!", True),
        ("", False),
        ("asdf1234...ASDF-_", False),
        ("12=", False),
        (".", False),
    ),
)
def test_disallowed_characters_re_search(token, expect_search_result):
    assert bool(disallowed_characters_re.search(token)) == expect_search_result
