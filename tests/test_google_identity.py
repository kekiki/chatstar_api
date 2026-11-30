from unittest.mock import MagicMock, Mock

import pytest
import requests

from app.security import google_identity


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setenv('GOOGLE_OAUTH_CLIENT_IDS', ' another-client, allowed-client ')
    session = MagicMock(spec=requests.Session)
    session.__enter__.return_value = session
    monkeypatch.setattr(google_identity.requests, 'Session', lambda: session)
    tokeninfo = Mock(status_code=200)
    tokeninfo.json.return_value = {
        'audience': 'allowed-client', 'issued_to': 'allowed-client',
        'expires_in': 300, 'user_id': 'google-user',
    }
    userinfo = Mock(status_code=200)
    userinfo.json.return_value = {
        'sub': 'google-user', 'name': 'Test', 'picture': 'https://example.com/picture',
        'email': 'test@example.com', 'email_verified': True,
    }
    session.request.side_effect = [tokeninfo, userinfo]
    return session, tokeninfo, userinfo


def test_verifies_chatstar_token_then_reads_identity_from_google(google):
    session, _, _ = google
    assert google_identity.verify_google_identity('fixture-token') == google_identity.GoogleIdentity(
        'google-user', 'Test', 'https://example.com/picture', 'test@example.com')
    first, second = session.request.call_args_list
    assert first.args == ('POST', 'https://www.googleapis.com/oauth2/v2/tokeninfo')
    assert first.kwargs == {'data': {'access_token': 'fixture-token'}, 'timeout': 5, 'allow_redirects': False}
    assert second.args == ('GET', 'https://openidconnect.googleapis.com/v1/userinfo')
    assert second.kwargs == {'headers': {'Authorization': 'Bearer fixture-token'}, 'timeout': 5, 'allow_redirects': False}
    assert session.trust_env is False


@pytest.mark.parametrize('field, value', [
    ('audience', 'another-app'), ('issued_to', 'another-app'),
    ('audience', None), ('issued_to', None), ('expires_in', 0), ('expires_in', True),
])
def test_rejects_untrusted_client_or_expired_token_before_userinfo(google, field, value):
    session, tokeninfo, _ = google
    tokeninfo.json.return_value[field] = value
    with pytest.raises(google_identity.GoogleIdentityInvalid):
        google_identity.verify_google_identity('fixture-token')
    assert session.request.call_count == 1


@pytest.mark.parametrize('sub', ['', 'different-user', None])
def test_rejects_missing_or_mismatched_google_subject(google, sub):
    _, _, userinfo = google
    userinfo.json.return_value['sub'] = sub
    with pytest.raises(google_identity.GoogleIdentityInvalid):
        google_identity.verify_google_identity('fixture-token')


def test_does_not_use_unverified_google_email(google):
    _, _, userinfo = google
    userinfo.json.return_value['email_verified'] = False
    assert google_identity.verify_google_identity('fixture-token').email is None


@pytest.mark.parametrize('endpoint', [1, 2])
@pytest.mark.parametrize('status, error', [
    (400, google_identity.GoogleIdentityInvalid), (401, google_identity.GoogleIdentityInvalid),
    (302, google_identity.GoogleIdentityUnavailable), (429, google_identity.GoogleIdentityUnavailable),
    (500, google_identity.GoogleIdentityUnavailable),
])
def test_handles_invalid_tokens_redirects_and_google_outages(google, endpoint, status, error):
    google[endpoint].status_code = status
    with pytest.raises(error):
        google_identity.verify_google_identity('fixture-token')
    assert google[0].request.call_count == endpoint


def test_fails_closed_when_no_google_client_configured(google, monkeypatch):
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_IDS')
    with pytest.raises(google_identity.GoogleIdentityUnavailable):
        google_identity.verify_google_identity('fixture-token')
    google[0].request.assert_not_called()


@pytest.mark.parametrize('token', ['', 'has whitespace', 'has\nnewline', 'x' * 8193])
def test_rejects_malformed_credentials_without_network_requests(google, token):
    with pytest.raises(google_identity.GoogleIdentityInvalid):
        google_identity.verify_google_identity(token)
    google[0].request.assert_not_called()


def test_google_network_error_does_not_expose_credential(google):
    google[0].request.side_effect = requests.Timeout('fixture-token')
    with pytest.raises(google_identity.GoogleIdentityUnavailable) as caught:
        google_identity.verify_google_identity('fixture-token')
    assert not str(caught.value)
    assert caught.value.__cause__ is None


def test_malformed_google_response_fails_closed(google):
    google[1].json.side_effect = ValueError('invalid JSON')
    with pytest.raises(google_identity.GoogleIdentityUnavailable):
        google_identity.verify_google_identity('fixture-token')
