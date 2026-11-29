"""Upload TCX files to the athlete who authorized this local Strava app."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


AUTH_URL = 'https://www.strava.com/oauth/token'
API_URL = 'https://www.strava.com/api/v3'
MAX_TCX_BYTES = 25 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
POLL_ATTEMPTS = 12
POLL_SECONDS = 2


class StravaUploadError(RuntimeError):
    """A safe message for errors the user needs to fix before continuing."""


class _PauseBatch(StravaUploadError):
    pass


class _FileRejected(StravaUploadError):
    pass


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = build_opener(ProxyHandler({}), _RejectRedirects())


def _multipart(filename, data, fields):
    boundary = secrets.token_hex(24)
    form = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"'
            f'\r\n\r\n{value}\r\n'
        ).encode('utf-8')
        for key, value in fields.items()
    ]
    form.extend((
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: application/xml\r\n\r\n'
        ).encode('ascii'),
        data,
        f'\r\n--{boundary}--\r\n'.encode('ascii'),
    ))
    return b''.join(form), f'multipart/form-data; boundary={boundary}'


def _request_json(url, *, form=None, access_token=None, upload=None):
    headers = {'Accept': 'application/json', 'User-Agent': 'NRCToStrava/1'}
    data = None
    if access_token:
        headers['Authorization'] = f'Bearer {access_token}'
    if form is not None:
        data = urlencode(form).encode('ascii')
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if upload is not None:
        data, headers['Content-Type'] = _multipart(*upload)
    request = Request(url, data=data, headers=headers)
    try:
        with _opener.open(request, timeout=25) as response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        with error:
            if error.code == 429:
                raise _PauseBatch(
                    'Strava’s request limit paused the batch. Run it again after the limit resets.'
                ) from None
            if error.code >= 500:
                raise _PauseBatch('Strava is temporarily unavailable. Run the batch again later.') from None
            if url == AUTH_URL:
                raise StravaUploadError('Strava rejected the app credentials or refresh token.') from None
            if error.code in (401, 403):
                raise StravaUploadError('Authorize your Strava app with activity:write access.') from None
            if upload is not None and error.code in (400, 409, 413, 422):
                if re.search(rb'\bduplicate\b', error.read(MAX_RESPONSE_BYTES), re.IGNORECASE):
                    return {'error': 'duplicate'}
                raise _FileRejected('Strava rejected the TCX file.') from None
            if error.code == 404 and url.startswith(f'{API_URL}/uploads/'):
                raise _FileRejected('Strava no longer has a status for this upload.') from None
            raise _PauseBatch('Strava could not confirm the upload status. Try the batch again later.') from None
    except (URLError, OSError):
        raise _PauseBatch('Could not reach Strava. Check your connection and run the batch again.') from None

    if len(payload) <= MAX_RESPONSE_BYTES:
        try:
            value = json.loads(payload)
            if isinstance(value, dict):
                return value
        except (UnicodeError, ValueError):
            pass
    raise _PauseBatch('Strava returned an unexpected response. Run the batch again later.')


def _open_ledger(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    os.close(fd)
    connection = sqlite3.connect(path)
    try:
        connection.execute('''
            CREATE TABLE IF NOT EXISTS uploads (
                athlete TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('pending', 'uploaded', 'duplicate')),
                upload_id TEXT,
                PRIMARY KEY (athlete, fingerprint)
            )
        ''')
        return connection
    except sqlite3.Error:
        connection.close()
        raise


def _record(ledger, athlete, fingerprint, outcome, upload_id=None):
    with ledger:
        ledger.execute('''
            INSERT INTO uploads (athlete, fingerprint, outcome, upload_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (athlete, fingerprint) DO UPDATE
            SET outcome = excluded.outcome, upload_id = excluded.upload_id
            WHERE uploads.outcome = 'pending'
        ''', (athlete, fingerprint, outcome, upload_id))


def _activity_name(filename):
    match = re.search(r'(?:^|_)[0-9]{4}-[0-9]{2}-[0-9]{2}_([0-9]{2})-[0-9]{2}-[0-9]{2}', filename)
    if match:
        hour = int(match.group(1))
        for end, name in ((12, 'Morning Run'), (14, 'Lunch Run'), (17, 'Afternoon Run'),
                          (21, 'Evening Run'), (24, 'Night Run')):
            if hour < end:
                return name
    return 'Run'


def _positive_id(value):
    digits = str(value)
    return digits if re.fullmatch(r'[1-9][0-9]{0,19}', digits) else None


def _outcome(value):
    error = value.get('error')
    if error:
        if isinstance(error, str) and re.search(r'\bduplicate\b', error, re.IGNORECASE):
            return 'duplicate'
        raise _FileRejected('Strava could not process the TCX file.')
    if _positive_id(value.get('activity_id')):
        return 'uploaded'
    return None


def _submit_and_confirm(ledger, athlete, path, data, fingerprint, upload_id, access_token):
    if upload_id is None:
        external_id = f'nrc-{fingerprint}'
        fields = {'data_type': 'tcx', 'name': _activity_name(path.name), 'external_id': external_id,
                  'visibility': 'only_me'}
        response = _request_json(f'{API_URL}/uploads', access_token=access_token,
                                 upload=(f'{external_id}.tcx', data, fields))
        outcome = _outcome(response)
        if outcome:
            return outcome
        upload_id = _positive_id(response.get('id_str')) or _positive_id(response.get('id'))
        if upload_id is None:
            raise _PauseBatch('Strava did not return an upload reference. Try the batch again later.')
        _record(ledger, athlete, fingerprint, 'pending', upload_id)

    for _ in range(POLL_ATTEMPTS):
        time.sleep(POLL_SECONDS)
        response = _request_json(f'{API_URL}/uploads/{upload_id}', access_token=access_token)
        outcome = _outcome(response)
        if outcome:
            return outcome
    raise _PauseBatch('Strava is still processing a run. Try again to check its status and continue.')


def upload_tcx(
    paths: Sequence[Path],
    client_id: str,
    client_secret: str,
    refresh_token: str,
    ledger_path: Path,
    progress: Callable[[str], None],
    *,
    on_refresh: Optional[Callable[[str], None]] = None,
) -> dict:
    """Upload private activities and persist only resumable, non-credential state."""
    if not re.fullmatch(r'[0-9]{1,20}', client_id) or not client_secret or not refresh_token:
        raise StravaUploadError('Enter the Strava client ID, client secret, and refresh token.')
    counts = {'uploaded': 0, 'duplicates': 0, 'skipped': 0, 'failed': 0, 'remaining': len(paths),
              'paused': False, 'message': ''}
    if not paths:
        return counts

    try:
        with closing(_open_ledger(ledger_path)) as ledger:
            progress('Authorizing your Strava app…')
            auth = _request_json(AUTH_URL, form={
                'client_id': client_id, 'client_secret': client_secret,
                'refresh_token': refresh_token, 'grant_type': 'refresh_token',
            })
            access_token = auth.get('access_token')
            if not isinstance(access_token, str) or not access_token:
                raise StravaUploadError('Strava did not return an access token.')
            latest_refresh = auth.get('refresh_token')
            if on_refresh and isinstance(latest_refresh, str) and latest_refresh:
                on_refresh(latest_refresh)
            scope = auth.get('scope')
            if isinstance(scope, str) and 'activity:write' not in re.split(r'[,\s]+', scope):
                raise StravaUploadError('Authorize your Strava app with activity:write access.')
            athlete_info = _request_json(f'{API_URL}/athlete', access_token=access_token)
            athlete_id = _positive_id(athlete_info.get('id'))
            if athlete_id is None:
                raise StravaUploadError('Could not verify which Strava athlete authorized this batch.')
            athlete = hashlib.sha256(athlete_id.encode('ascii')).hexdigest()

            for index, path in enumerate(paths, 1):
                progress(f'Checking run {index} of {len(paths)}…')
                try:
                    with path.open('rb') as file:
                        data = file.read(MAX_TCX_BYTES + 1)
                    if not data or len(data) > MAX_TCX_BYTES or path.suffix.lower() != '.tcx':
                        raise _FileRejected('The selected file is not a supported TCX file.')
                    fingerprint = hashlib.sha256(data).hexdigest()
                    row = ledger.execute(
                        'SELECT outcome, upload_id FROM uploads WHERE athlete = ? AND fingerprint = ?',
                        (athlete, fingerprint),
                    ).fetchone()
                    if row and row[0] != 'pending':
                        counts['skipped'] += 1
                    else:
                        upload_id = row[1] if row else None
                        try:
                            outcome = _submit_and_confirm(
                                ledger, athlete, path, data, fingerprint, upload_id, access_token,
                            )
                        except _FileRejected:
                            with ledger:
                                ledger.execute(
                                    "DELETE FROM uploads WHERE athlete = ? AND fingerprint = ? AND outcome = 'pending'",
                                    (athlete, fingerprint),
                                )
                            raise
                        _record(ledger, athlete, fingerprint, outcome)
                        counts['duplicates' if outcome == 'duplicate' else 'uploaded'] += 1
                except (_FileRejected, OSError):
                    counts['failed'] += 1
                counts['remaining'] -= 1
    except _PauseBatch as error:
        counts['paused'] = True
        counts['message'] = str(error)
    except (OSError, sqlite3.Error):
        raise StravaUploadError('Could not save Strava upload progress on this computer.') from None

    return counts
