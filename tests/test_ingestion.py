import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
import feedparser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lambda-getfeed'))
os.environ.update(dynamo_region='eu-west-1', dynamo_table='test',
                  s3bucket='test-bucket', AWS_DEFAULT_REGION='eu-west-1',
                  sendemails='y', fromemail='sender@example.com',
                  toemail='recipient@example.com')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    with patch('boto3.client'), patch('boto3.resource'):
        spec.loader.exec_module(module)
    return module


crawl = load('crawl', 'lambda-crawl/crawl.py')
feed = load('getfeed', 'lambda-getfeed/getfeed.py')
alert = load('alert', 'lambda-alert/alert.py')


class IngestionTests(unittest.TestCase):
    def test_backfill_is_compact_and_quiet(self):
        result = crawl.handler({'msg': {'days': 365}}, None)
        self.assertEqual(result['sendemail'], 'n')
        self.assertNotIn('guids', result)
        self.assertEqual(result['results'][0]['daystoretrieve'], 365)

    def test_explicit_notification_options(self):
        for value, expected in [('n', 'n'), ('yes', 'y'), ('YES', 'y'), (' No ', 'n'), (False, 'n')]:
            self.assertEqual(crawl.handler({'msg': {'days': 365, 'email': value}}, None)['sendemail'], expected)
        self.assertEqual(crawl.handler({'msg': {}}, None)['sendemail'], 'y')

    def test_invalid_window(self):
        for bad_days in (0, -1, True):
            with self.assertRaises(ValueError):
                crawl.handler({'msg': {'days': bad_days}}, None)

    def test_invalid_email_option_rejects_integers(self):
        for bad_email in (1, 0, 'maybe'):
            with self.assertRaises(ValueError):
                crawl.handler({'msg': {'days': 1, 'email': bad_email}}, None)

    def test_feeds_list_matches_providers_and_has_no_duplicates(self):
        providers = json.loads((ROOT / 'lambda-getfeed/providers.json').read_text())
        known_sources = {source for sources in providers.values() for source in sources}
        raw_lines = (ROOT / 'lambda-crawl/feeds.txt').read_text().splitlines()
        seen_sources = set()
        seen_urls = set()
        for line in raw_lines:
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            self.assertEqual(line, line.strip(), f'Trailing/leading whitespace in feeds.txt: {line!r}')
            source, url = [part.strip() for part in line.split(',', 1)]
            self.assertNotIn(source, seen_sources, f'Duplicate blogsource: {source}')
            self.assertNotIn(url, seen_urls, f'Duplicate feed URL: {url}')
            self.assertIn(source, known_sources, f'Feed {source} missing from providers.json')
            seen_sources.add(source)
            seen_urls.add(url)

    def test_existing_articles_paginates(self):
        with patch.object(feed, 'ddb') as table:
            table.query.side_effect = [
                {'Items': [{'guid': 'a', 'link': 'https://a'}], 'LastEvaluatedKey': {'guid': 'a'}},
                {'Items': [{'guid': 'b'}]}]
            self.assertEqual(feed.existing_articles('source'), ({'a', 'b'}, {'https://a'}))
            self.assertIn('ExclusiveStartKey', table.query.call_args.kwargs)

    def run_feed(self, entries, guids=(), links=(), email='y', primary_count=0, rss_extra=None):
        feed.days_to_retrieve = 365
        feed.send_mail = email
        rss_payload = {'entries': entries}
        if rss_extra:
            rss_payload.update(rss_extra)
        with patch.object(feed, 'existing_articles', return_value=(set(guids), set(links))), \
             patch.object(feed, 'get_rss', return_value=rss_payload), \
             patch.object(feed, 'ddb') as table, \
             patch.object(feed, 'put_dynamo', return_value=True) as put, \
             patch.object(feed, 'send_email') as send, \
             patch.object(feed, 'refresh_counter') as refresh:
            table.query.return_value = {'Count': primary_count}
            result = feed.get_feed('https://feed', 'source')
            return result, put, send, refresh

    def test_existing_guid_or_link_never_emails(self):
        result, put, send, _ = self.run_feed([
            {'guid': 'known', 'link': 'https://one'},
            {'guid': 'changed', 'link': 'https://known'}], ['known'], ['https://known'])
        self.assertEqual((put.call_count, send.call_count), (0, 0))
        self.assertEqual(result[1]['duplicates'], 2)

    def test_primary_lookup_covers_index_delay(self):
        _, put, send, _ = self.run_feed([{'guid': 'known', 'link': 'https://one'}], primary_count=1)
        self.assertEqual((put.call_count, send.call_count), (0, 0))

    def test_new_article_inserted_once_and_quiet(self):
        entry = {'guid': 'new', 'link': 'https://new', 'title': 'New', 'published_parsed': time.gmtime()}
        result, put, send, _ = self.run_feed([entry, entry], email='n')
        self.assertEqual((put.call_count, send.call_count), (1, 0))
        self.assertEqual(result[1]['inserted'], 1)
        self.assertEqual(result[1]['duplicates'], 1)

    def test_undated_entries_are_skipped_without_blocking_valid_entries(self):
        now = time.gmtime()
        entries = [
            {'guid': 'before', 'link': 'https://example.com/before', 'title': 'Before', 'published_parsed': now},
            {'link': 'https://example.com/undated-1', 'title': 'Undated 1'},
            {'link': 'https://example.com/undated-2', 'title': 'Undated 2'},
            {'guid': 'after', 'link': 'https://example.com/after', 'title': 'After', 'published_parsed': now},
        ]
        result, put, _, refresh = self.run_feed(entries, email='n')
        self.assertEqual(put.call_count, 2)
        self.assertEqual(result[1]['inserted'], 2)
        self.assertEqual(result[1]['skipped'], 2)
        refresh.assert_called_once_with('source')

    def test_missing_guid_and_link_entry_is_skipped(self):
        now = time.gmtime()
        entries = [
            {'title': 'Broken item with no link or guid', 'published_parsed': now},
            {'guid': 'valid', 'title': 'Valid without link', 'published_parsed': now},
        ]
        result, put, _, _ = self.run_feed(entries, email='n')
        self.assertEqual(put.call_count, 1)
        self.assertEqual(result[1]['inserted'], 1)
        self.assertEqual(result[1]['skipped'], 1)

    def test_all_invalid_entries_raises_error(self):
        with self.assertRaises(ValueError):
            self.run_feed([{'link': 'https://example.com/no-date', 'title': 'No date'}], email='n')

    def test_http_error_or_empty_bozo_feed_raises(self):
        with self.assertRaises(RuntimeError):
            self.run_feed([], rss_extra={'status': 404})
        with self.assertRaises(RuntimeError):
            self.run_feed([], rss_extra={'status': 200, 'bozo': True, 'bozo_exception': ValueError('bad xml')})
        # Encoding override warnings on valid feeds remain allowed.
        result, _, _, _ = self.run_feed(
            [{'guid': 'ok', 'link': 'https://ok', 'title': 'Ok', 'published_parsed': time.gmtime()}],
            email='n',
            rss_extra={'status': 200, 'bozo': True, 'bozo_exception': feedparser.CharacterEncodingOverride('utf-8')},
        )
        self.assertEqual(result[1]['inserted'], 1)

    def test_get_rss_fails_fast_on_404_and_retries_transient_503(self):
        not_found = urllib.error.HTTPError('https://feed', 404, 'Not Found', {}, None)
        with patch.object(feed.urllib.request, 'urlopen', side_effect=not_found) as mock_open:
            with self.assertRaises(RuntimeError):
                feed.get_rss('https://feed')
            self.assertEqual(mock_open.call_count, 1)

        transient = urllib.error.HTTPError('https://feed', 503, 'Unavailable', {}, None)
        ok_resp = MagicMock()
        ok_resp.read.return_value = b'<rss version="2.0"><channel><item><title>Hi</title></item></channel></rss>'
        ok_resp.status = 200
        ok_resp.headers.items.return_value = [('Content-Type', 'application/xml; charset=utf-8')]
        ok_resp.__enter__.return_value = ok_resp
        with patch.object(feed.urllib.request, 'urlopen', side_effect=[transient, ok_resp]) as mock_open, \
             patch.object(feed.time, 'sleep'):
            parsed = feed.get_rss('https://feed')
            self.assertEqual(mock_open.call_count, 2)
            self.assertEqual(parsed['status'], 200)
            self.assertEqual(len(parsed['entries']), 1)

    def test_description_preserves_words_and_strips_scripts(self):
        entry = {
            'guid': 'desc-test',
            'link': 'https://example.com/desc',
            'title': 'Multi\nline   title',
            'description': '<p>Build sandbox apps</p><script>evil()</script><p>Next&nbsp;steps</p>',
            'tags': [{'term': 'cloud'}, {}],
            'published_parsed': time.gmtime(),
        }
        _, put, _, _ = self.run_feed([entry], email='n')
        args = put.call_args.args
        # put_dynamo(timest_post, title, description, link, blogsource, author, guid, tags, category, datestr_post)
        self.assertEqual(args[1], 'Multi line title')
        self.assertEqual(args[2], 'Build sandbox apps Next steps')
        self.assertEqual(args[8], 'cloud')

    def test_send_email_sanitizes_newlines_in_subject(self):
        with patch.object(feed, 'ses') as ses:
            feed.send_email('to@example.com', 'Line 1\r\nLine 2', 'goog-cloud', 'Author', 'Body', 'https://x', '22-12-2026 12:00')
            subject = ses.send_email.call_args.kwargs['Message']['Subject']['Data']
            self.assertNotIn('\n', subject)
            self.assertNotIn('\r', subject)
            self.assertEqual(subject, 'GOOG-CLOUD - Line 1 Line 2')

    def test_get_table_json_self_heals_lagging_export_without_listing_bucket(self):
        feed.days_to_retrieve = 1
        old_ts = int(time.time()) - 5 * 86400
        mid_ts = int(time.time()) - 3 * 86400
        existing_payload = json.dumps([{'guid': 'old', 'timest': str(old_ts), 'blogsource': 'goog-cloud'}]).encode()
        with patch.object(feed, 's3') as s3, patch.object(feed, 'ddb') as table:
            s3.get_object.return_value = {'Body': io.BytesIO(existing_payload)}
            table.query.return_value = {'Items': [
                {'guid': 'mid', 'timest': mid_ts, 'blogsource': 'goog-cloud', 'title': 'Mid', 'description': None}
            ]}
            items = feed.get_table_json('goog-cloud')
            s3.list_objects_v2.assert_not_called()
            self.assertEqual({item['guid'] for item in items}, {'old', 'mid'})
            # Query must start at or before old_ts - 1 so mid_ts (3 days old) is recovered.
            cond = table.query.call_args.kwargs['KeyConditionExpression']
            self.assertEqual(cond._values[1]._values[1], old_ts - 1)

    def test_get_table_json_handles_missing_s3_object(self):
        feed.days_to_retrieve = 1
        no_such_key = ClientError({'Error': {'Code': 'NoSuchKey', 'Message': 'Not found'}}, 'GetObject')
        with patch.object(feed, 's3') as s3, patch.object(feed, 'ddb') as table:
            s3.get_object.side_effect = no_such_key
            table.query.return_value = {'Items': []}
            items = feed.get_table_json('new-feed')
            self.assertEqual(items, [])
            cond = table.query.call_args.kwargs['KeyConditionExpression']
            self.assertEqual(cond._values[1]._values[1], 0)

    def test_make_json_sorts_numerically_by_timest(self):
        items = [
            {'blogsource': 'src', 'timest': '999999999', 'guid': 'older'},
            {'blogsource': 'src', 'timest': '1797872400', 'guid': 'newer'},
        ]
        with patch.object(feed, 'open', create=True) as mock_open:
            buf = io.StringIO()
            buf.close = lambda: None
            mock_open.return_value.__enter__.return_value = buf
            feed.make_json(items, 'src')
            written = json.loads(buf.getvalue())
            self.assertEqual([item['guid'] for item in written], ['newer', 'older'])

    def test_combined_refresh_preserves_window(self):
        with patch.object(feed, 'refresh_counter'), patch.object(feed, 'update_json_s3') as update:
            feed.handler({'msg': 'all', 'daystoretrieve': 365}, None)
            self.assertEqual(feed.days_to_retrieve, 365)
            update.assert_called_once_with('all')

    def test_alert_uses_configured_sender_and_formats_epoch_timestamps(self):
        with patch.object(alert, 'ses') as ses:
            ses.send_email.return_value = {'MessageId': 'mock-only'}
            alert.handler({
                'detail': {
                    'status': 'FAILED',
                    'name': 'exec-1',
                    'startDate': 1797937250495,
                    'stopDate': 1797937265369,
                    'error': 'FeedItemsFailed',
                    'cause': 'Failed feeds (1/27): goog-cloud',
                }
            }, None)
            kwargs = ses.send_email.call_args.kwargs
            self.assertEqual(kwargs['Source'], os.environ['fromemail'])
            self.assertEqual(kwargs['Message']['Subject']['Charset'], 'UTF-8')
            text_body = kwargs['Message']['Body']['Text']['Data']
            self.assertIn('Started: 2026-12-22T11:00:50Z', text_body)
            self.assertIn('Stopped: 2026-12-22T11:01:05Z', text_body)


if __name__ == '__main__':
    unittest.main()
