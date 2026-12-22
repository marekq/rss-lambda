#!/usr/bin/python

from datetime import datetime, timezone
import html
import os

import boto3


ses = boto3.client('ses')


def _value(detail, key, fallback='unknown'):
	value = detail.get(key)
	return str(value) if value not in (None, '') else fallback


def _format_timestamp(value, fallback='unknown'):
	if value in (None, ''):
		return fallback
	if isinstance(value, (int, float)) and not isinstance(value, bool):
		seconds = value / 1000.0 if abs(value) >= 1e11 else float(value)
		return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
	if isinstance(value, str) and value.isdigit():
		num = int(value)
		seconds = num / 1000.0 if num >= 10**11 else float(num)
		return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
	return str(value)


def _clean_single_line(value):
	return ' '.join(str(value).split())


def handler(event, context):
	detail = event.get('detail') or {}
	status = _clean_single_line(_value(detail, 'status'))
	state_machine = _value(detail, 'stateMachineArn')
	execution_arn = _value(detail, 'executionArn')
	execution_name = _clean_single_line(_value(detail, 'name'))
	start = _format_timestamp(detail.get('startDate'), _value(event, 'time'))
	stop = _format_timestamp(detail.get('stopDate'), _value(event, 'time'))
	error = _value(detail, 'error', 'none')
	cause = _value(detail, 'cause', 'none')
	# Keep alerts readable and bounded even when a service emits a long cause.
	cause = cause[:4000]

	subject = f'RSS workflow {status}: {execution_name}'[:150]
	body = (
		'The RSS Step Functions workflow did not complete successfully.\n\n'
		f'Status: {status}\n'
		f'State machine: {state_machine}\n'
		f'Execution: {execution_arn}\n'
		f'Execution name: {execution_name}\n'
		f'Started: {start}\n'
		f'Stopped: {stop}\n'
		f'Error: {error}\n'
		f'Cause: {cause}\n'
	)
	html_body = '<html><body><p>The RSS Step Functions workflow did not complete successfully.</p><ul>'
	for label, value in (
		('Status', status),
		('State machine', state_machine),
		('Execution', execution_arn),
		('Execution name', execution_name),
		('Started', start),
		('Stopped', stop),
		('Error', error),
		('Cause', cause),
	):
		html_body += f'<li><strong>{html.escape(label)}:</strong> {html.escape(value)}</li>'
	html_body += '</ul></body></html>'

	response = ses.send_email(
		Source=os.environ['fromemail'],
		Destination={'ToAddresses': [os.environ['toemail']]},
		Message={
			'Subject': {'Data': subject, 'Charset': 'UTF-8'},
			'Body': {
				'Text': {'Data': body, 'Charset': 'UTF-8'},
				'Html': {'Data': html_body, 'Charset': 'UTF-8'},
			},
		},
	)
	print(f"sent workflow failure alert for {execution_arn}: {response.get('MessageId', 'unknown')}")
	return {'messageId': response.get('MessageId')}
