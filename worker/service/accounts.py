"""Short-lived provider access from the native launcher. No guest dependencies."""
from getpass import getpass
import http.client
import json
import sys
from urllib.parse import urlsplit
from uuid import UUID

from worker.service.credentials import validate


def request(url, method, path, expected, *, payload=None, bearer=None, enrollment=None):
    # Never redirect, log response bodies or retry a non-idempotent exchange.
    parsed = urlsplit(url)
    if parsed.scheme != 'https' and (bearer or payload and 'password' in payload):
        if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
            raise SystemExit('Use HTTPS for credentials, or a loopback URL for a local controller.')
    connection = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    client = connection(parsed.hostname, parsed.port, timeout=15)
    headers = {'Content-Type': 'application/json'}
    if bearer:
        headers['Authorization'] = 'Bearer ' + validate(bearer.encode('ascii')).decode('ascii')
    if enrollment:
        headers['X-MeshCompute-Enrollment'] = validate(enrollment.encode('ascii')).decode('ascii')
    try:
        client.request(method, parsed.path.rstrip('/') + '/v1/' + path,
                       json.dumps(payload) if payload is not None else None, headers)
        response = client.getresponse()
        if response.status != expected:
            raise SystemExit(f'{method} {path} failed (HTTP {response.status}).')
        if expected != 204:
            return json.loads(response.read(1024 * 1024))
    finally:
        client.close()


def enrollment_token(value):
    if value is None:
        if not sys.stdin.isatty():
            raise SystemExit('Set MESHCOMPUTE_ENROLLMENT_TOKEN or run interactively.')
        value = getpass('One-time device enrollment token: ')
    return validate(value.encode('ascii')).decode('ascii')


def add_commands(parser, endpoint):
    parser.add_argument('operation', choices=('register', 'devices', 'enrollment', 'pending', 'cancel', 'revoke'))
    parser.add_argument('--controller-url', type=endpoint, required=True)
    parser.add_argument('--username', required=True)
    parser.add_argument('--id', type=UUID, help='Enrollment ID to cancel or device ID to revoke')


def manage(args):
    if (args.operation in ('cancel', 'revoke')) != bool(args.id):
        raise SystemExit('Supply --id only for cancel and revoke.')
    if not sys.stdin.isatty():
        raise SystemExit('Run in a terminal to enter the provider password.')
    url = args.controller_url
    login = {'username': args.username, 'password': getpass('Provider password: ')}
    if args.operation == 'register':
        if login['password'] != getpass('Confirm password: '):
            raise SystemExit('Passwords do not match.')
        result = request(url, 'POST', 'providers/register', 201, payload=login)
        print('Registered provider', result['username'])
        return

    session = request(url, 'POST', 'providers/login', 200, payload=login)['token']
    try:
        method, path, expected = {
            'devices': ('GET', 'devices', 200),
            'enrollment': ('POST', 'enrollments', 201),
            'pending': ('GET', 'enrollments', 200),
            'cancel': ('DELETE', f'enrollments/{args.id}', 204),
            'revoke': ('POST', f'devices/{args.id}/revoke', 200),
        }[args.operation]
        result = request(url, method, 'providers/' + path, expected, bearer=session)
        if args.operation == 'enrollment':
            print('Keep this one-time enrollment token private.', file=sys.stderr)
        print(json.dumps(result, indent=2) if result is not None else 'Enrollment cancelled.')
    finally:
        request(url, 'POST', 'providers/logout', 204, bearer=session)
