import json
from secrets import token_hex
from .contracts import audience_signature, input_signature, same_edition, same_principal, ticket_id
from ..flood_phrase.contracts import InputProblem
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


def setup(con):
    con.executescript(LOG_DDL)
    con.executescript(OPERATIONS_DDL)
    con.executescript(FOLLOWUP_DDL)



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
