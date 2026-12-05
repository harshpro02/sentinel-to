import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess


def run(command, capture=False):
    completed = subprocess.run(command, stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)
    if completed.returncode:
        raise SystemExit('A release command failed; inspect service status without printing secret configuration.')
    return completed.stdout if capture else None


def ensure_swap():
    swap = Path('/swapfile')
    if swap.exists():
        return
    run(['fallocate', '-l', '1G', str(swap)])
    os.chmod(swap, 0o600)
    run(['mkswap', str(swap)])
    run(['swapon', str(swap)])
    with open('/etc/fstab', 'a') as table:
        table.write('/swapfile none swap defaults 0 0\n')
    Path('/etc/sysctl.d/90-portfolio-swap.conf').write_text('vm.swappiness=10\n')
    run(['sysctl', '-w', 'vm.swappiness=10'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--ip', required=True)
    parser.add_argument('--region', required=True)
    parser.add_argument('--registry-prefix', required=True)
    parser.add_argument('--sentinel-tag', required=True)
    parser.add_argument('--matching-tag', required=True)
    parser.add_argument('--guardian-tag', required=True)
    parser.add_argument('--alibi-tag', required=True)
    parser.add_argument('--bucket', required=True)
    parser.add_argument('--domain', default='')
    args = parser.parse_args()
    if args.domain and not re.fullmatch(r'[a-z0-9.-]+', args.domain):
        raise SystemExit('The domain must be a plain lowercase hostname.')
    sentinel_hosts = ([f'sentinel.{args.domain}'] if args.domain else []) + [f'sentinel.{args.ip}.sslip.io']
    matching_hosts = ([f'exchange.{args.domain}'] if args.domain else []) + [f'exchange.{args.ip}.sslip.io']
    guardian_hosts = ([f'guardian.{args.domain}'] if args.domain else []) + [f'guardian.{args.ip}.sslip.io']
    alibi_hosts = ([f'alibi.{args.domain}'] if args.domain else []) + [f'alibi.{args.ip}.sslip.io']
    root = Path('/opt/portfolio')
    config = root / '.env.production'
    values = {}
    if config.exists():
        for line in config.read_text().splitlines():
            key, _, value = line.partition('=')
            values[key] = value
    key = json.loads(run(['aws', 'ssm', 'get-parameter', '--region', args.region, '--name', '/portfolio-demo/ontario-511-key', '--with-decryption', '--query', 'Parameter.Value', '--output', 'json'], capture=True))
    if not re.fullmatch(r'[A-Za-z0-9_=.-]+', key):
        raise SystemExit('The feed key format needs manual review before writing deployment configuration.')
    gemini_key = json.loads(run(['aws', 'ssm', 'get-parameter', '--region', args.region, '--name', '/portfolio-demo/alibi-gemini-key', '--with-decryption', '--query', 'Parameter.Value', '--output', 'json'], capture=True))
    # Google AI Studio now issues keys like AQ.<token> as well as AIza...; both are shell- and dotenv-safe.
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', gemini_key):
        raise SystemExit('The Alibi relay key format needs manual review before writing deployment configuration.')
    for name in ['POSTGRES_PASSWORD', 'DATABASE_PASSWORD', 'MATCHING_DATABASE_PASSWORD']:
        values.setdefault(name, secrets.token_urlsafe(36))
    values.update(COMPOSE_PROJECT_NAME='portfolio-production', SITE_ADDRESS=', '.join(sentinel_hosts), MATCHING_SITE_ADDRESS=', '.join(matching_hosts), GUARDIAN_SITE_ADDRESS=', '.join(guardian_hosts), ALIBI_SITE_ADDRESS=', '.join(alibi_hosts), ALIBI_GEMINI_API_KEY=gemini_key, GUARDIAN_IMAGE_TAG=args.guardian_tag, ALIBI_IMAGE_TAG=args.alibi_tag, SENTINEL_ALLOWED_HOSTS=','.join(sentinel_hosts + ['api', '127.0.0.1']), ONTARIO_511_API_KEY=key, DATABASE_NAME='sentinel', DATABASE_USER='sentinel_app', IMAGE_REGISTRY_PREFIX=args.registry_prefix, IMAGE_TAG=args.sentinel_tag, MATCHING_IMAGE_TAG=args.matching_tag, HTTP_PORT='80', HTTPS_PORT='443', HTTP_BIND='0.0.0.0', SENTINEL_REQUESTS_PER_MINUTE='120')
    with os.fdopen(os.open(str(config), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as output:
        output.write(''.join(f'{name}={value}\n' for name, value in values.items()))
    ensure_swap()
    registry = args.registry_prefix.split('/')[0]
    password = run(['aws', 'ecr', 'get-login-password', '--region', args.region], capture=True)
    signed = subprocess.run(['docker', 'login', '--username', 'AWS', '--password-stdin', registry], input=password, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if signed.returncode:
        raise SystemExit('Registry authentication failed.')
    release = Path(__file__).resolve().parents[1]
    compose = ['docker', 'compose', '--env-file', str(config), '-f', str(release / 'compose.production.yaml'), '-f', str(release / 'deploy/with-matching.yaml'), '-f', str(release / 'deploy/with-showcase.yaml')]
    run(compose + ['pull', '--quiet'])
    run(['docker', 'logout', registry])
    run(compose + ['run', '--rm', '--no-deps', 'web', 'caddy', 'validate', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile'])
    run(compose + ['up', '-d', '--no-build', '--wait', '--wait-timeout', '360'])
    current = root / 'current'
    previous = root / 'previous'
    if current.is_symlink():
        previous.unlink(missing_ok=True)
        previous.symlink_to(current.resolve())
        current.unlink()
    current.symlink_to(release)
    backup_config = root / 'backup.json'
    backup_config.write_text(json.dumps({'bucket': args.bucket, 'region': args.region}))
    os.chmod(backup_config, 0o600)
    Path('/etc/cron.d/portfolio-backup').write_text('17 4 * * * root /usr/bin/python3 /opt/portfolio/current/deploy/backup_remote.py >> /var/log/portfolio-backup.log 2>&1\n')
    os.chmod('/etc/cron.d/portfolio-backup', 0o600)
    Path('/etc/logrotate.d/portfolio-backup').write_text('/var/log/portfolio-backup.log {\n daily\n rotate 7\n compress\n missingok\n notifempty\n copytruncate\n}\n')
    print(json.dumps({'released': True, 'sentinel': f'https://{sentinel_hosts[0]}', 'matching': f'https://{matching_hosts[0]}', 'guardian': f'https://{guardian_hosts[0]}', 'alibi': f'https://{alibi_hosts[0]}', 'sentinel_tag': args.sentinel_tag, 'matching_tag': args.matching_tag, 'guardian_tag': args.guardian_tag, 'alibi_tag': args.alibi_tag}))


if __name__ == '__main__':
    main()
