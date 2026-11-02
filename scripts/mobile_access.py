"""Prepare local secrets and synchronize the temporary public URL without logging credentials."""
import argparse
import json
import re
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def update_env(values):
    path = ROOT / '.env.local'
    content = path.read_text(encoding='utf-8-sig')
    for key, value in values.items():
        line = f'{key}={value}'
        pattern = rf'(?m)^{re.escape(key)}=.*$'
        content = re.sub(pattern, lambda _: line, content) if re.search(pattern, content) else content.rstrip() + '\n' + line + '\n'
    temporary = path.with_suffix('.local.tmp')
    temporary.write_text(content, encoding='utf-8')
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'url'])
    parser.add_argument('url', nargs='?')
    args = parser.parse_args()
    if args.action == 'url':
        if not re.fullmatch(r'https://[a-z0-9-]+\.trycloudflare\.com', args.url or ''):
            raise ValueError('Expected an HTTPS Quick Tunnel hostname')
        update_env({'APP_BASE_URL': args.url})
        print(args.url)
        return
    folder = ROOT / 'secrets'
    folder.mkdir(exist_ok=True)
    path = folder / 'mobile-login.json'
    if path.exists():
        login = json.loads(path.read_text(encoding='utf-8'))
    else:
        login = {'username': 'quotation', 'password': secrets.token_urlsafe(24)}
        path.write_text(json.dumps(login, indent=2), encoding='utf-8')
    if login['username'] != 'quotation' or not re.fullmatch(r'[A-Za-z0-9_-]{32,}', login['password']):
        raise ValueError('Invalid local mobile credentials')
    update_env({'WEB_LOGIN_USERNAME': login['username'], 'WEB_LOGIN_PASSWORD': login['password']})
    print('Credentials prepared: secrets/mobile-login.json. WEB_LOGIN_ENABLED controls whether sign-in is required.')


if __name__ == '__main__':
    main()
