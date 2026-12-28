import hashlib
import json
import time
from contextlib import closing, contextmanager
from email.headerregistry import Address
from pathlib import Path
from uuid import UUID

from audit import connect, execute_once
from audit_report import audited
from message_body import render_body

def load_policy(config):
    p = dict(config.get('security') or {})
    p.setdefault('operator_approval', True)
    p.setdefault('approval_for_all', True)
    for key in ('approval_for_untrusted', 'approval_for_bcc'):
        p.setdefault(key, True)
        if type(p[key]) is not bool:
            raise ValueError('Invalid security policy: ' + key)
    if type(p.get('send_enabled')) is not bool:
        raise ValueError('Invalid send_enabled')
    if type(p['operator_approval']) is not bool:
        raise ValueError('Invalid operator_approval')
    if type(p['approval_for_all']) is not bool:
        raise ValueError('Invalid approval_for_all')
    for key in ('hourly_limit', 'daily_limit', 'max_recipients', 'approval_above', 'expiry_minutes'):
        if type(p[key]) is not int or p[key] < 1:
            raise ValueError('Invalid security policy: ' + key)
    p.setdefault('trusted_recipients', [])
    if not isinstance(p['trusted_recipients'], list):
        raise ValueError('Invalid trusted_recipients')
    p['trusted_recipients'] = {address(v).lower() for v in p['trusted_recipients']}
    return p


def policy_hash(p):
    normalized = {k: (sorted(v) if k == 'trusted_recipients' else v) for k, v in p.items()}
    return hashlib.sha256(canonical(normalized).encode()).hexdigest()


def address(value):
    if not isinstance(value, str) or not value.isascii() or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('Invalid or unsupported email address')
    a = Address(addr_spec=value)
    if not a.username or not a.domain or a.addr_spec != value:
        raise ValueError('Invalid or unsupported email address')
    return a.addr_spec


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'))


def request_key(value):
    return str(UUID(value))


def normalize(config, to, subject, body, cc, bcc, identity, body_format):
    identity = identity or config['default_identity']
    sender = config['identities'][identity]
    signing = sender.get('signing')
    if signing is not None and (not isinstance(signing, dict) or signing.get('enabled') is not True or signing.get('policy') != 'always'):
        raise ValueError('Configured signing must be enabled and mandatory')
    sign = signing is not None
    signing_binding = hashlib.sha256(canonical({'signing': signing, 'identity': identity, 'email': sender['email'], 'name': sender['name'], 'signature': sender.get('signature')}).encode()).hexdigest()
    if not to or body_format not in ('plain', 'html'):
        raise ValueError('Invalid message')
    if not isinstance(subject, str) or not isinstance(body, str) or len(subject) > 500 or any(ord(c) < 32 or ord(c) == 127 for c in subject) or len(body.encode('utf-8')) > 200000:
        raise ValueError('Invalid subject or message too large')
    body = render_body(body, body_format, sender.get('signature'))
    if not isinstance(body, str) or len(body.encode('utf-8')) > 200000:
        raise ValueError('Invalid subject or message too large')
    to, cc, bcc = ([address(a) for a in group] for group in (to, cc or [], bcc or []))
    recipients = to + cc + bcc
    if len(set(a.lower() for a in recipients)) != len(recipients):
        raise ValueError('Duplicate recipients across headers')
    return {'sender': {'email': sender['email'], 'name': sender['name'], 'identity': identity, 'signing_binding': signing_binding}, 'message': {'to': to, 'cc': cc, 'bcc': bcc, 'subject': subject, 'body': body, 'identity': identity, 'body_format': body_format, 'sign': sign}}


def risk(payload, p):
    msg = payload['message']
    recipients = msg['to'] + msg['cc'] + msg['bcc']
    if len(recipients) > p['max_recipients']:
        raise ValueError('Recipient limit exceeded')
    if not p['operator_approval']:
        return []
    reasons = []
    if p['approval_for_all']:
        reasons.append('approval_required_by_policy')
    if p['approval_for_untrusted'] and any(a.lower() not in p['trusted_recipients'] for a in recipients):
        reasons.append('untrusted_recipient')
    if p['approval_for_bcc'] and msg['bcc']:
        reasons.append('bcc_present')
    if len(recipients) > p['approval_above']:
        reasons.append('multiple_recipients')
    return reasons


@contextmanager
def transaction(config):
    with closing(connect(config)) as db:
        db.execute('PRAGMA secure_delete=ON')
        db.execute('''CREATE TABLE IF NOT EXISTS prepared_requests (
            request_id TEXT PRIMARY KEY, digest TEXT NOT NULL,
            created_at REAL NOT NULL, expires_at REAL NOT NULL,
            payload_json TEXT, requires_approval INTEGER NOT NULL,
            approved_at REAL, claimed_at REAL, state TEXT NOT NULL
        )''')
        db.execute('''CREATE TABLE IF NOT EXISTS prepared_approval_policy (request_id TEXT PRIMARY KEY, policy_hash TEXT NOT NULL)''')
        db.commit()
        with db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            db.execute("UPDATE prepared_requests SET state='expired', payload_json=NULL WHERE state='pending' AND expires_at<=?", (now,))
            yield db, now


def get_row(db, rid):
    return db.execute('SELECT * FROM prepared_requests WHERE request_id=?', (rid,)).fetchone()


def status(db, row, rid):
    if row is None:
        return {'request_id': rid, 'status': 'not_found'}
    if row['state'] == 'claimed':
        entry = db.execute('SELECT result_json FROM send_requests WHERE request_id=?', (rid,)).fetchone()
        if entry and entry['result_json']:
            result = json.loads(entry['result_json'])
            result['replayed'] = True
            return result
        return {'request_id': rid, 'status': 'processing_or_unknown', 'warning': 'Do not resend.'}
    state = row['state']
    if state == 'pending':
        state = 'awaiting_approval' if row['requires_approval'] and row['approved_at'] is None else 'ready'
    return {'request_id': rid, 'status': state, 'sha256': row['digest'], 'expires_at_epoch': row['expires_at']}


def _reconcile(db, row, p, reasons):
    """Apply the current policy to a pending request. An approval only counts for the policy it was given under."""
    rid = row['request_id']
    if p['operator_approval'] and reasons and not row['requires_approval']:
        db.execute('UPDATE prepared_requests SET requires_approval=1, approved_at=NULL WHERE request_id=?', (rid,))
        db.execute('DELETE FROM prepared_approval_policy WHERE request_id=?', (rid,))
        row = get_row(db, rid)
    elif not p['operator_approval'] and row['requires_approval']:
        db.execute('UPDATE prepared_requests SET requires_approval=0 WHERE request_id=?', (rid,))
        row = get_row(db, rid)
    if p['operator_approval'] and row['requires_approval'] and row['approved_at'] is not None:
        approved = db.execute('SELECT policy_hash FROM prepared_approval_policy WHERE request_id=?', (rid,)).fetchone()
        if not approved or approved['policy_hash'] != policy_hash(p):
            db.execute('UPDATE prepared_requests SET approved_at=NULL WHERE request_id=?', (rid,))
            db.execute('DELETE FROM prepared_approval_policy WHERE request_id=?', (rid,))
            row = get_row(db, rid)
    return row


def get_status(config, request_id):
    rid = request_key(request_id)
    with transaction(config) as (db, now):
        return status(db, get_row(db, rid), rid)


def _prepare(config, request_id, to, subject, body, cc=None, bcc=None, identity=None, body_format='plain', forward=None, excerpt=None):
    rid = request_key(request_id)
    payload = normalize(config, to, subject, body, cc, bcc, identity, body_format)
    if forward is not None:
        payload['message']['forward'] = forward
        # Kept outside 'message': execute_once stores message metadata permanently.
        payload['excerpt'] = excerpt
    encoded = canonical(payload)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    p = load_policy(config)
    reasons = risk(payload, p)
    requires_approval = p['operator_approval'] and bool(reasons)
    with transaction(config) as (db, now):
        row = get_row(db, rid)
        if row:
            if row['digest'] != digest:
                return {'request_id': rid, 'status': 'idempotency_conflict'}
            if row['state'] == 'pending' and requires_approval and not row['requires_approval']:
                db.execute('UPDATE prepared_requests SET requires_approval=1, approved_at=NULL WHERE request_id=?', (rid,))
                row = get_row(db, rid)
        else:
            if db.execute('SELECT 1 FROM send_requests WHERE request_id=?', (rid,)).fetchone():
                return {'request_id': rid, 'status': 'idempotency_conflict'}
            if db.execute("SELECT COUNT(*) FROM prepared_requests WHERE state='pending'").fetchone()[0] >= 50:
                return {'request_id': rid, 'status': 'pending_limit_reached'}
            db.execute('INSERT INTO prepared_requests VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)', (rid, digest, now, now + 60*p['expiry_minutes'], encoded, int(requires_approval), 'pending'))
            row = get_row(db, rid)
        result = status(db, row, rid)
        if row['state'] == 'pending':
            result.update(preview=payload, risk_reasons=reasons)
        return result


def _dispatch(config, request_id, operation):
    rid = request_key(request_id)
    with transaction(config) as (db, now):
        row = get_row(db, rid)
        if not row or row['state'] != 'pending':
            return status(db, row, rid)
        p = load_policy(config)
        if not p['send_enabled']:
            return {'request_id': rid, 'status': 'sending_disabled'}
        payload = json.loads(row['payload_json'])
        if hashlib.sha256(canonical(payload).encode()).hexdigest() != row['digest']:
            return {'request_id': rid, 'status': 'payload_integrity_error'}
        sender = config['identities'][payload['message']['identity']]
        signing = sender.get('signing')
        if signing is not None and (not isinstance(signing, dict) or signing.get('enabled') is not True or signing.get('policy') != 'always'):
            return {'request_id': rid, 'status': 'sender_configuration_changed'}
        signing_binding = hashlib.sha256(canonical({'signing': signing, 'identity': payload['message']['identity'], 'email': sender['email'], 'name': sender['name'], 'signature': sender.get('signature')}).encode()).hexdigest()
        expected_sender = {'email': sender['email'], 'name': sender['name'], 'identity': payload['message']['identity'], 'signing_binding': signing_binding}
        if payload['sender'] != expected_sender:
            return {'request_id': rid, 'status': 'sender_configuration_changed'}
        reasons = risk(payload, p)
        row = _reconcile(db, row, p, reasons)
        if p['operator_approval'] and row['requires_approval'] and row['approved_at'] is None:
            return {'request_id': rid, 'status': 'awaiting_approval', 'risk_reasons': reasons}
        for seconds, limit in ((3600, p['hourly_limit']), (86400, p['daily_limit'])):
            count = db.execute('SELECT COUNT(*) FROM prepared_requests WHERE claimed_at>?', (now-seconds,)).fetchone()[0]
            if count >= limit:
                return {'request_id': rid, 'status': 'rate_limited', 'window_seconds': seconds}
        db.execute("UPDATE prepared_requests SET state='claimed', claimed_at=?, payload_json=NULL WHERE request_id=?", (now, rid))
    try:
        return execute_once(config, rid, payload['message'], lambda: operation(**payload['message']))
    except Exception:
        return {'request_id': rid, 'status': 'processing_or_unknown', 'warning': 'Do not resend.'}



def prepare(config, request_id, to, subject, body, cc=None, bcc=None, identity=None, body_format='plain', forward=None, excerpt=None):
    return audited(config, 'prepare', request_id, lambda: _prepare(
        config, request_id, to, subject, body, cc, bcc, identity, body_format, forward, excerpt))


def dispatch(config, request_id, operation):
    return audited(config, 'dispatch', request_id, lambda: _dispatch(config, request_id, operation))


def list_pending(config):
    """Return all prepared messages that still wait for approval or for the agent."""
    policy = load_policy(config)
    result = []
    with transaction(config) as (db, now):
        for row in db.execute("SELECT * FROM prepared_requests WHERE state='pending' ORDER BY created_at").fetchall():
            payload = json.loads(row['payload_json'])
            try:
                reasons = risk(payload, policy)
            except ValueError:
                reasons = ['recipient_limit_exceeded']
            row = _reconcile(db, row, policy, reasons)
            result.append({**status(db, row, row['request_id']), 'created_at': row['created_at'],
                           'payload': payload, 'risk_reasons': reasons})
    return result


def reject(config, request_id, digest):
    """Withdraw a prepared message for good and delete its content."""
    rid = request_key(request_id)
    with transaction(config) as (db, now):
        row = get_row(db, rid)
        if not row or row['state'] != 'pending' or row['digest'] != digest:
            raise ValueError('Request no longer available or changed')
        db.execute("UPDATE prepared_requests SET state='rejected', payload_json=NULL, approved_at=NULL WHERE request_id=?", (rid,))
        db.execute('DELETE FROM prepared_approval_policy WHERE request_id=?', (rid,))
        return status(db, get_row(db, rid), rid)


def approval_preview(config, request_id):
    rid = request_key(request_id)
    with transaction(config) as (db, now):
        row = get_row(db, rid)
        if not row or row['state'] != 'pending':
            raise ValueError('Request not pending')
        return row['digest'], json.loads(row['payload_json'])


def approve(config, request_id, digest):
    rid = request_key(request_id)
    with transaction(config) as (db, now):
        row = get_row(db, rid)
        if not row or row['state'] != 'pending' or row['digest'] != digest:
            raise ValueError('Request no longer available or changed')
        db.execute('UPDATE prepared_requests SET approved_at=? WHERE request_id=? AND approved_at IS NULL', (now, rid))
        if load_policy(config)['operator_approval']:
            db.execute('INSERT OR REPLACE INTO prepared_approval_policy VALUES (?, ?)', (rid, policy_hash(load_policy(config))))
        return status(db, get_row(db, rid), rid)
