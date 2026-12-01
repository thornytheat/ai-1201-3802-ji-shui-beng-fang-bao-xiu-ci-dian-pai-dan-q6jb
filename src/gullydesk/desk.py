import json
from datetime import datetime, timezone
from pathlib import Path
from .settings import REQUEST_FIELDS
from .flood_phrase.contracts import InputProblem, key
from .flood_phrase.service import classified_intent, parse, thread_request
from .catchment_lexicon.service import Editions
from .pump_directory.service import recall_channel_receipt, retrieve
from .jurisdiction_gate.service import duty_review, evaluate
from .dispatch_order.contracts import Principal
from .dispatch_order.service import approval_deadline, choose, decision_envelope, review_offer, verify_handover
from .call_journal import service as journal


class Desk:
    def __init__(self, db):
        self.editions = Editions(db, journal.setup)

    def publish(self, payload):
        if not isinstance(payload, dict):
            raise InputProblem('expected_object', 'publication')
        if set(payload) - {'publication', 'expected_cursor', 'changes'}:
            raise InputProblem('unexpected_publication_field', 'publication')
        return self.editions.publish(payload)

    def status(self):
        with self.editions.connection() as con:
            return self.editions.status(con)

    def history(self):
        with self.editions.connection() as con:
            return self.editions.history(con)

    def rollback(self, generation, cursor):
        return self.editions.rollback(generation, cursor)

    def query(self, payload, principal):
        request = parse(payload, REQUEST_FIELDS)
        if request.subject != principal.subject:
            raise InputProblem('subject_mismatch', 'subject')
        if 'at' in payload and not principal.operator:
            raise InputProblem('clock_override_requires_operator', 'at')
        with self.editions.connection(write=True) as con:
            view = self.editions.view(con, request.at, request.scope)
            identity, prior = journal.check_replay(con, request, principal, view, payload)
            if prior is not None:
                return prior

            context = journal.load_thread_context(con, request, principal)
            if context is not None:
                effective = thread_request(request, context['terms'], context['facts'])
            else:
                effective = request
            effective_terms = effective.terms
            effective_facts = effective.facts

            candidates, metadata = retrieve(request=effective, view=view, groups=principal.groups)

            metadata['intent'] = classified_intent(effective)
            metadata['source_tally'] = recall_channel_receipt(candidates, view)
            findings = evaluate(candidates, view, effective, principal.groups)
            metadata['intake_review'] = duty_review(findings, effective)
            chosen = choose(findings, effective, metadata, {})
            decision = decision_envelope(chosen, effective, view, metadata)
            decision['handover'] = review_offer(chosen, effective)
            decision['handover_check'] = verify_handover(decision)
            decision['decision_window'] = approval_deadline(decision)

            thread = journal.record_thread_turn(
                con, request, principal, identity, decision, effective_terms, effective_facts)
            if thread is not None:
                decision['call_thread'] = thread
            return journal.file_receipt(con, decision, request, principal, view, payload, identity)

    def receipt(self, ticket, scope, principal, *, clock=None):
        key(scope, 'district')
        key(ticket, 'receipt')
        with self.editions.connection() as con:
            moment = clock or datetime.now(timezone.utc)
            view = self.editions.view(con, moment, scope)
            saved = journal.open_receipt(con, ticket, principal, view)
            if saved is None or saved['district'] != scope or journal.potential_expiry(saved, moment):
                raise InputProblem('unknown_or_invalidated_receipt', 'receipt')
            return saved

    def activity(self, scope, principal):
        key(scope, 'district')
        with self.editions.connection() as con:
            view = self.editions.view(con, datetime.now(timezone.utc), scope)
            return journal.summarize(con, principal, scope, view)

    def thread(self, scope, conversation, principal):
        key(scope, 'district')
        key(conversation, 'conversation')
        with self.editions.connection() as con:
            return journal.thread_history(con, scope, principal, conversation)

    def seed(self, data_dir):
        source = Path(data_dir) / 'pump-opening.json'
        with source.open(encoding='utf-8') as stream:
            return self.publish(json.load(stream))

    def handover(self, ticket, scope, payload, principal, *, clock=None):
        key(scope, 'district')
        key(ticket, 'receipt')
        if not principal.operator and principal.subject == 'public':
            raise InputProblem('authenticated_handover_required', 'subject')
        if not isinstance(payload, dict) or set(payload) != {'choice'}:
            raise InputProblem('expected_handover_choice', 'choice')
        moment = clock or datetime.now(timezone.utc)
        with self.editions.connection(write=True) as con:
            view = self.editions.view(con, moment, scope)
            return journal.register_handover(con, ticket, payload['choice'], scope, view, principal, moment)



def demonstration(data_dir, db):
    root = Path(data_dir)
    desk = Desk(db)
    def file(name):
        return json.loads((root / name).read_text(encoding='utf-8'))
    published = desk.seed(root)
    request = file('first-pump-request.json')
    identity = Principal(request['subject'], frozenset(('pump-desk',)), True)
    baseline = desk.query(request, identity)
    incident = desk.publish(file('pump-change-notice.json'))
    later = desk.query(request, identity)
    outcome = desk.rollback(published['generation'], incident['cursor'])
    restored = desk.query(request, identity)
    return {'opening': published, 'normal': baseline, 'incident': incident,'degraded': later,
            'switch': outcome, 'after_switch': restored}
