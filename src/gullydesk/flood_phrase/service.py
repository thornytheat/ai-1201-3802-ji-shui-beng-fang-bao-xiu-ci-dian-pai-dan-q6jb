from datetime import datetime, timezone
from dataclasses import replace
from .contracts import InputProblem, Request, Term, checked_facts, instant, key, tokenize


def encode_terms(terms):
    return [{'value': term.value, 'start': term.start, 'end': term.end,
             'excluded': term.excluded} for term in terms]


def decode_terms(rows):
    return tuple(Term(str(row['value']), int(row['start']), int(row['end']),
                      bool(row.get('excluded', False))) for row in rows)


def merge_facts(earlier, latest):
    merged = dict(earlier)
    merged.update(latest)
    return merged


def thread_request(current, prior_terms, prior_facts):
    """Fold a follow-up message onto the confirmed context from the same call.

    Earlier location terms are inherited (their ``!``/``-`` exclusions are
    dropped at inheritance time), and previously confirmed facts remain in
    force unless the supplementary report overrides them.
    """
    inherited = tuple(term for term in prior_terms if not term.excluded)
    terms = (*inherited, *current.terms)
    facts = merge_facts(prior_facts, current.facts)
    return replace(current, terms=terms, facts=facts)


def parse(payload, fields, *, clock=None):
    if not isinstance(payload, dict):
        raise InputProblem('expected_object', 'request')
    allowed = {'text', 'subject', 'district', 'at', 'facts', 'limit', 'conversation', 'request_id'}
    if extra := sorted(payload.keys() - allowed):
        raise InputProblem('unknown_request_field', extra[0])
    text = payload.get('text', '')
    if not isinstance(text, str) or len(text) > 1000:
        raise InputProblem('invalid_query_length', 'text')
    scope = key(payload.get('district'), 'district')
    subject = key(payload.get('subject'), 'subject')
    at = instant(payload['at']) if 'at' in payload else (clock or datetime.now(timezone.utc))
    limit = payload.get('limit', 5)
    if type(limit) is not int or not 1 <= limit <= 30:
        raise InputProblem('limit_out_of_range', 'limit')
    conversation = payload.get('conversation')
    request_id = payload.get('request_id')
    if conversation is not None:
        key(conversation, 'conversation')
    if request_id is not None:
        key(request_id, 'request_id')
    facts = checked_facts(payload.get('facts', {}), fields)
    apply_operational_fact_limits(facts, at)
    return Request(
        text, subject, scope, at, tokenize(text),
        facts,
        limit, conversation, request_id,
    )


def with_context(current, earlier_text):
    inherited = tuple(term for term in tokenize(earlier_text) if not term.excluded)
    return replace(current, terms=(*inherited, *current.terms))


def eligible_terms(request):
    forbidden = {term.value for term in request.terms if term.excluded}
    included = tuple(dict.fromkeys(term.value for term in request.terms if not term.excluded))
    return tuple(part for part in included if part not in forbidden), forbidden


def apply_operational_fact_limits(facts, moment):
    water_cm = facts.get('water_cm')
    if water_cm is not None and not 0 <= water_cm <= 500:
        raise InputProblem('outside_water_cm_range', 'water_cm')
    minutes_left = facts.get('minutes_left')
    if minutes_left is not None and not 1 <= minutes_left <= 240:
        raise InputProblem('outside_minutes_left_range', 'minutes_left')
    area = facts.get('catchment')
    if area and area.count('-') < 1:
        raise InputProblem('catchment_requires_sector', 'catchment')
    if facts.get('blocked_access') and facts.get('minutes_left', 60) < 5:
        raise InputProblem('invalid_emergency_arrival_window', 'minutes_left')


def classified_intent(request):
    return 'restricted-access' if request.facts.get('blocked_access') else 'standard-callout'
