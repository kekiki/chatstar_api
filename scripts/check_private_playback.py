"""Verify a configured pilot object rejects unsigned GET and accepts signed Range GET.

Read-only; neither URLs containing credentials nor response bodies are printed.
"""
import argparse
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.private_playback import sign_private_playback_url


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe(url):
    request = Request(url, headers={'Range': 'bytes=0-0'}, method='GET')
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            return response.status, response.headers.get('Content-Range', '').startswith('bytes 0-0/'), False
    except HTTPError as error:
        with error:
            # The R2 S3 endpoint can respond with 400 InvalidArgument/Authorization
            # rather than 403 when there is no Authorization header or signature.
            missing_auth = False
            if error.code == 400:
                try:
                    body = ElementTree.fromstring(error.read(4096))
                    missing_auth = (body.findtext('Code') == 'InvalidArgument'
                                    and body.findtext('Message') == 'Authorization')
                except ElementTree.ParseError:
                    pass
            return error.code, False, missing_auth
    except (URLError, TimeoutError):
        return None, False, False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('object_key', help='One of the configured private playback pilot keys')
    key = parser.parse_args().object_key
    try:
        signed_url = sign_private_playback_url(key)
    except Exception:
        parser.exit(1, 'Could not sign the configured object. Check pilot configuration.\n')
    signed = urlsplit(signed_url)
    unsigned_url = urlunsplit(signed._replace(query=''))
    unsigned_status, _, missing_auth = probe(unsigned_url)
    signed_status, signed_range, _ = probe(signed_url)
    denied = unsigned_status in (401, 403) or missing_auth
    print(f'unsigned_status={unsigned_status} unsigned_denied={denied} '
          f'signed_status={signed_status} signed_range={signed_range}')
    return 0 if denied and signed_status == 206 and signed_range else 1


if __name__ == '__main__':
    sys.exit(main())
