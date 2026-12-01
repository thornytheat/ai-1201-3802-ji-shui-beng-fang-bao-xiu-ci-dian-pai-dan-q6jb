import json
from secrets import token_hex
from .contracts import audience_signature, input_signature, same_edition, same_principal, ticket_id
from ..flood_phrase.contracts import InputProblem
from ..flood_phrase.service import decode_terms, encode_terms
from ..catchment_lexicon.contracts import ShiftConflict, serialize


LOG_DDL = """
CREATE TABLE IF NOT EXISTS pump_receipts (
    ticket TEXT PRIMARY KEY, subject TEXT NOT NULL, scope TEXT NOT NULL,
    audience TEXT NOT NULL, generation INTEGER NOT NULL, cursor INTEGER NOT NULL,
    safety_epoch INTEGER NOT NULL, request_hash TEXT NOT NULL, created TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pump_subject_receipts ON pump_receipts(scope, subject, cursor, created);
"""


THREAD_DDL = """
CREATE TABLE IF NOT EXISTS pump_call_threads (
    scope TEXT NOT NULL, subject TEXT NOT NULL, audience TEXT NOT NULL,
    conversation TEXT NOT NULL, turn INTEGER NOT NULL, ticket TEXT NOT NULL,
    terms TEXT NOT NULL, facts TEXT NOT NULL, crew_ids TEXT NOT NULL,
    action TEXT NOT NULL, created TEXT NOT NULL,
    PRIMARY KEY(scope, subject, audience, conversation, turn)
);
CREATE TABLE IF NOT EXISTS pump_superseded_receipts (
    ticket TEXT PRIMARY KEY REFERENCES pump_receipts(ticket) ON DELETE CASCADE,
    conversation TEXT NOT NULL, replaced_by TEXT NOT NULL, replaced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS pump_thread_lookup ON pump_call_threads(scope, subject, audience, conversation, turn);
"""


def setup(con):
    con.executescript(LOG_DDL)
    con.executescript(OPERATIONS_DDL)
    con.executescript(FOLLOWUP_DDL)
    con.executescript(THREAD_DDL)



def look_up(con, ticket):
    return con.execute('SELECT * FROM pump_receipts WHERE ticket=?', (ticket,)).fetchone()


def check_replay(con, request, principal, view, payload):
    identity = ticket_id(request, principal, view) if request.request_id is not None else token_hex(14)
    existing = look_up(con, identity)
    if existing is None:
        return identity, None
    if not same_principal(existing, principal) or not same_edition(existing, view):
        raise ShiftConflict('receipt_identity_conflict', head=view.cursor)
    if existing['request_hash'] != input_signature(payload):
        raise ShiftConflict('request_id_reused', head=view.cursor)
    if is_superseded(con, identity):
        raise ShiftConflict('request_receipt_superseded', head=view.cursor)
    recorded = json.loads(existing['result'])
    if safety_changed(recorded, view) or potential_expiry(recorded, request.at):
        raise ShiftConflict('request_receipt_expired', head=view.cursor)
    return identity, recorded


def file_receipt(con, evidence, request, principal, view, payload, ticket):
    result = dict(evidence, receipt=ticket)
    con.execute('INSERT INTO pump_receipts VALUES (?,?,?,?,?,?,?,?,?,?)',
                (ticket, principal.subject, request.scope, audience_signature(principal.groups),
                 view.generation, view.cursor, view.safety_epoch, input_signature(payload),
                 request.at.isoformat(), serialize(result)))
    store_duty_projection(con, ticket, result)
    return result


def open_receipt(con, ticket, principal, view):
    if is_superseded(con, ticket):
        return None
    stored = look_up(con, ticket)
    if stored is not None and same_principal(stored, principal) and same_edition(stored, view):
        saved = json.loads(stored['result'])
        if not safety_changed(saved, view):
            return saved
    return None


def summarize(con, principal, scope, view):
    counters = {}
    for row in con.execute('SELECT result FROM pump_receipts WHERE scope=? AND subject=? AND audience=? AND cursor=? LIMIT 500',
                           (scope, principal.subject, audience_signature(principal.groups), view.cursor)):
        action = json.loads(row['result'])['action']
        counters[action] = counters.get(action, 0) + 1
    return {'counts': counters, 'cursor': view.cursor, 'generation': view.generation,
            'duty_readings': duty_readings(con, scope, principal, view.cursor),
            'recent_handovers': handover_history(con, principal, scope, view.cursor)}


OPERATIONS_DDL = """
CREATE TABLE IF NOT EXISTS pump_duty_projection (
    receipt TEXT NOT NULL REFERENCES pump_receipts(ticket) ON DELETE CASCADE,
    choice_id TEXT NOT NULL, choice_position INTEGER NOT NULL,
    label TEXT NOT NULL, source TEXT, operational_value REAL,
    access_gate TEXT,
    catchment_name TEXT,
    standing_water_cm REAL,
    PRIMARY KEY(receipt, choice_id)
);
"""


def operational_evidence(item):
    source = item['evidence']
    access_gate = source.get('entry_gate')
    catchment_name = source.get('catchment')
    standing_water_cm = source.get('water_cm')
    return (
        access_gate,
        catchment_name,
        standing_water_cm,
    )


def store_duty_projection(con, ticket, outcome):
    for position, choice in enumerate(outcome['dispatch_crews'], start=1):
        detail = operational_evidence(choice)
        con.execute(
            'INSERT INTO pump_duty_projection VALUES (?,?,?,?,?,?,?,?,?)',
            (ticket, choice['id'], position, choice['label'], choice['source'], choice['value'], *detail),
        )


def duty_readings(con, scope, principal, cursor):
    return dict(con.execute("""
        SELECT COUNT(*) AS offered_choices,
            COUNT(DISTINCT access_gate) AS distinct_access_gate,
            COUNT(DISTINCT catchment_name) AS distinct_catchment_name,
            MAX(standing_water_cm) AS standing_water_cm
        FROM pump_duty_projection offer
        JOIN pump_receipts review ON review.ticket=offer.receipt
        WHERE review.scope=? AND review.subject=? AND review.audience=? AND review.cursor=?
        """, (scope, principal.subject, audience_signature(principal.groups), cursor)).fetchone())


from ..flood_phrase.contracts import key


FOLLOWUP_DDL = """
CREATE TABLE IF NOT EXISTS pump_duty_acceptance (
    origin TEXT NOT NULL REFERENCES pump_receipts(ticket),
    pump_choice TEXT NOT NULL, operator_subject TEXT NOT NULL,
    checked_at TEXT NOT NULL, routing_priority TEXT NOT NULL,
    PRIMARY KEY(origin, pump_choice)
);
CREATE INDEX IF NOT EXISTS pump_handover_clock ON pump_duty_acceptance(checked_at);
"""


def register_handover(con, receipt, choice, scope, view, principal, moment):
    key(choice, 'pump_choice')
    source = open_receipt(con, receipt, principal, view)
    if source is None or source['district'] != scope:
        raise InputProblem('unknown_or_invalidated_receipt', 'receipt')
    limit = source['decision_window']['valid_by_choice'].get(choice)
    if limit is not None and not source['as_of'] <= moment.isoformat() < limit:
        raise InputProblem('handover_outside_current_proof_window', 'choice')
    if choice in view.masked:
        raise ShiftConflict('pump_choice_on_operational_hold', head=view.cursor)
    candidates = [entry for entry in source['dispatch_crews'] if entry['id'] == choice]
    if len(candidates) != 1:
        raise InputProblem('not_on_pump_decision', 'choice')
    evidence = candidates[0]['evidence']
    if 'routing_priority' not in evidence:
        raise InputProblem('missing_routing_priority', 'evidence')
    marker = serialize(evidence['routing_priority'])
    sql = ('INSERT OR IGNORE INTO pump_duty_acceptance '
           '(origin,pump_choice,operator_subject,checked_at,routing_priority) VALUES (?,?,?,?,?)')
    status = con.execute(sql, (receipt, choice, principal.subject, moment.isoformat(), marker))
    recorded = con.execute('SELECT * FROM pump_duty_acceptance WHERE origin=? AND pump_choice=?',
                           (receipt, choice)).fetchone()
    return {'receipt': receipt, 'pump_choice': choice, 'action': 'confirm-gate', 'label': '值守车辆交接',
             'first_checked_at': recorded['checked_at'], 'changed':status.rowcount == 1,
             'routing_priority':json.loads(recorded['routing_priority']), 'cursor':view.cursor}


def handover_history(con, principal, scope, cursor):
    query = """SELECT h.pump_choice, h.checked_at, h.routing_priority
        FROM pump_duty_acceptance h JOIN pump_receipts r ON r.ticket=h.origin
        WHERE r.scope=? AND r.subject=? AND r.audience=? AND r.cursor=?
        ORDER BY h.checked_at DESC, h.pump_choice LIMIT 40"""
    values = con.execute(query, (scope, principal.subject, audience_signature(principal.groups), cursor))
    return [dict(row) | {'routing_priority':json.loads(row['routing_priority'])} for row in values]



def safety_changed(result, view):
    return any(choice['id'] in view.masked for choice in result.get('dispatch_crews', ()))


def potential_expiry(result, at):
    deadline = result.get('decision_window', {}).get('earliest_recheck_at')
    return deadline is not None and at.isoformat() >= deadline


def _storable_facts(facts):
    safe = {}
    for name, value in facts.items():
        safe[name] = getattr(value, 'isoformat', lambda: value)()
    return safe


def _restored_facts(rows):
    from ..flood_phrase.contracts import instant
    facts = dict(rows)
    if 'at' in facts:
        facts['at'] = instant(facts['at'])
    return facts


def thread_signature(con, scope, principal, conversation):
    return (con.execute(
        'SELECT scope, subject, audience, conversation FROM pump_call_threads '
        'WHERE scope=? AND subject=? AND audience=? AND conversation=? LIMIT 1',
        (scope, principal.subject, audience_signature(principal.groups), conversation)).fetchone())


def load_thread_context(con, request, principal):
    """Return the latest confirmed context of a call, or None for a new thread."""
    if request.conversation is None:
        return None
    row = con.execute(
        'SELECT * FROM pump_call_threads WHERE scope=? AND subject=? AND audience=? AND conversation=? '
        'ORDER BY turn DESC LIMIT 1',
        (request.scope, principal.subject, audience_signature(principal.groups),
         request.conversation)).fetchone()
    if row is None:
        return None
    return {
        'turn': row['turn'],
        'terms': decode_terms(json.loads(row['terms'])),
        'facts': _restored_facts(json.loads(row['facts'])),
        'crew_ids': tuple(json.loads(row['crew_ids'])),
    }


def crew_slate(decision):
    return tuple(entry['id'] for entry in decision.get('dispatch_crews', ()))


def record_thread_turn(con, request, principal, ticket, decision, effective_terms, effective_facts):
    """Persist a supplementary report turn and supersede prior receipts whose crew slate changed."""
    if request.conversation is None:
        return None
    audience = audience_signature(principal.groups)
    latest = con.execute(
        'SELECT turn, ticket, crew_ids FROM pump_call_threads '
        'WHERE scope=? AND subject=? AND audience=? AND conversation=? ORDER BY turn DESC LIMIT 1',
        (request.scope, principal.subject, audience, request.conversation)).fetchone()
    turn = 1 if latest is None else latest['turn'] + 1
    slate = list(crew_slate(decision))
    con.execute(
        'INSERT INTO pump_call_threads VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (request.scope, principal.subject, audience, request.conversation, turn, ticket,
         serialize(encode_terms(effective_terms)), serialize(_storable_facts(effective_facts)),
         serialize(slate), decision['action'], request.at.isoformat()))
    superseded = []
    if latest is not None and json.loads(latest['crew_ids']) != slate:
        prior = con.execute(
            'SELECT ticket, crew_ids FROM pump_call_threads WHERE scope=? AND subject=? AND audience=? '
            'AND conversation=? ORDER BY turn ASC',
            (request.scope, principal.subject, audience, request.conversation)).fetchall()
        for entry in prior:
            if json.loads(entry['crew_ids']) != slate and not con.execute(
                    'SELECT 1 FROM pump_superseded_receipts WHERE ticket=?', (entry['ticket'],)).fetchone():
                con.execute(
                    'INSERT INTO pump_superseded_receipts VALUES (?,?,?,?)',
                    (entry['ticket'], request.conversation, ticket, request.at.isoformat()))
                superseded.append(entry['ticket'])
    return {'conversation': request.conversation, 'turn': turn,
            'superseded_receipts': list(superseded), 'crew_ids': list(slate)}


def is_superseded(con, ticket):
    return con.execute(
        'SELECT 1 FROM pump_superseded_receipts WHERE ticket=?', (ticket,)).fetchone() is not None


def thread_history(con, scope, principal, conversation):
    if thread_signature(con, scope, principal, conversation) is None:
        raise InputProblem('unknown_conversation', 'conversation')
    audience = audience_signature(principal.groups)
    rows = con.execute(
        'SELECT * FROM pump_call_threads WHERE scope=? AND subject=? AND audience=? AND conversation=? '
        'ORDER BY turn ASC',
        (scope, principal.subject, audience, conversation)).fetchall()
    entries = []
    for row in rows:
        ticket = row['ticket']
        handover = con.execute(
            'SELECT pump_choice, checked_at FROM pump_duty_acceptance WHERE origin=? ORDER BY checked_at',
            (ticket,)).fetchall()
        entries.append({
            'turn': row['turn'],
            'receipt': ticket,
            'action': row['action'],
            'dispatch_crews': json.loads(row['crew_ids']),
            'superseded': is_superseded(con, ticket),
            'confirmations': [dict(item) for item in handover],
            'as_of': row['created'],
        })
    return {'conversation': conversation, 'district': scope, 'turns': len(entries), 'readback': entries}
