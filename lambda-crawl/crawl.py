"""Build a compact feed worklist; workers check DynamoDB themselves."""
import os
from pathlib import Path


def _parse_email_option(value):
    if isinstance(value, bool):
        return 'y' if value else 'n'
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('y', 'yes'):
            return 'y'
        if normalized in ('n', 'no'):
            return 'n'
    raise ValueError('email must be y/n, yes/no, or a boolean')


def handler(event, context):
    options = event.get('msg', event) if isinstance(event, dict) else {}
    if not isinstance(options, dict):
        options = {}
    raw_days = options.get('days', 1)
    if isinstance(raw_days, bool):
        raise ValueError('days must be a positive integer')
    days = int(raw_days)
    if days < 1:
        raise ValueError('days must be a positive integer')
    # Backfills are quiet unless explicitly requested otherwise.
    email = options.get('email', 'n' if days > 1 else os.environ['sendemails'])
    sendemail = _parse_email_option(email)
    feeds = []
    for line_no, line in enumerate(Path(__file__).with_name('feeds.txt').read_text().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if ',' not in line:
            raise ValueError(f'Invalid feeds.txt line {line_no}: expected "source, url"')
        source, url = line.split(',', 1)
        source, url = source.strip(), url.strip()
        if not source or not url:
            raise ValueError(f'Invalid feeds.txt line {line_no}: empty source or url')
        feeds.append({'url': url, 'blogsource': source, 'daystoretrieve': days})
    return {'results': feeds, 'daystoretrieve': days, 'sendemail': sendemail}
