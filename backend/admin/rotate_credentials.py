"""Redacted rotation tooling; provider revocation is never inferred from code.

audit-env reports presence/fingerprints only. stage-jwt writes an exclusive,
private configuration file for a secret manager; it does not deploy it.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets

VARIABLES = ("JWT_SECRET", "JWT_KEYS_JSON", "GEMINI_API_KEY", "RESEND_API_KEY", "TURNSTILE_SECRET_KEY",
             "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY")


def audit_environment(environment):
    return {name: {"configured": bool(environment.get(name)),
                  "fingerprint": hashlib.sha256(environment[name].encode()).hexdigest()[:12] if environment.get(name) else None}
            for name in VARIABLES}


def stage_jwt(path, environment):
    target = Path(path).resolve()
    repository = Path(__file__).resolve().parents[2]
    if target == repository or repository in target.parents:
        raise ValueError("Secret output must be outside the source repository")
    previous = json.loads(environment.get('JWT_KEYS_JSON', '{}'))
    if environment.get('JWT_SECRET'):
        previous.setdefault('primary', environment['JWT_SECRET'])
    kid = 'rotation-' + secrets.token_hex(8)
    secret = secrets.token_urlsafe(64)
    payload = {'JWT_KEYS_JSON': json.dumps({kid: secret}), 'JWT_ACTIVE_KID': kid,
               'JWT_REVOKED_KIDS': ','.join(sorted(previous))}
    # Exclusive create prevents overwriting another staged secret.
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    if os.name == 'nt':
        # chmod does not restrict Windows ACLs. Restrict the newly created,
        # still-empty file before writing any secret values.
        import subprocess
        import getpass
        account = getpass.getuser()
        if environment.get('USERDOMAIN'):
            account = environment['USERDOMAIN'] + '\\' + account
        try:
            subprocess.run(['icacls', str(target), '/inheritance:r', '/grant:r', account + ':(F)'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            os.close(descriptor)
            target.unlink()
            raise RuntimeError('Could not restrict secret-file access')
    with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
        json.dump(payload, output, indent=2)
    return {'status': 'staged_only', 'active_kid': kid, 'fingerprint': hashlib.sha256(secret.encode()).hexdigest()[:12],
            'deployment': 'not_performed', 'provider_revocations': 'not_performed'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('audit-env')
    stage = commands.add_parser('stage-jwt')
    stage.add_argument('--output', required=True)
    args = parser.parse_args()
    result = audit_environment(os.environ) if args.command == 'audit-env' else stage_jwt(args.output, os.environ)
    print(json.dumps(result, indent=2))
