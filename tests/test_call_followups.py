from copy import deepcopy
from datetime import datetime

import pytest

from gullydesk.desk import Desk
from gullydesk.flood_phrase.contracts import InputProblem


CLOCK = '2030-06-05T14:00:00Z'
LATER = '2030-06-05T14:02:00Z'


def follow(payload, *, request_id, conversation, text='', at=LATER, facts=None):
    message = deepcopy(payload)
    message['request_id'] = request_id
    message['conversation'] = conversation
    message['text'] = text
    message['at'] = at
    if facts is not None:
        message['facts'] = facts
    return message


def first_call(payload, label, conversation):
    return follow(payload, request_id=label, conversation=conversation,
                  text=payload['text'], at=CLOCK, facts=payload['facts'])


def crew_ids(receipt):
    return [item['id'] for item in receipt['dispatch_crews']]


def test_depth_only_supplement_keeps_confirmed_location_and_recalls_pump(desk, payload, principal):
    opening = first_call(payload, 'call-1', 'hotline-a')
    first = desk.query(opening, principal)
    assert crew_ids(first) == ['pump-001']

    supplement = follow(payload, request_id='call-2', conversation='hotline-a',
                        facts={'water_cm': 45})
    updated = desk.query(supplement, principal)
    assert updated['action'] == 'route-flood-call'
    assert crew_ids(updated) == ['pump-001']
    assert updated['call_thread'] == {
        'conversation': 'hotline-a', 'turn': 2, 'superseded_receipts': [], 'crew_ids': ['pump-001']}
    # the earlier receipt stays live because the dispatchable slate did not change
    reread = desk.receipt(first['receipt'], payload['district'], principal)
    assert reread['receipt'] == first['receipt']


def test_excluded_confirmed_pump_disappears_from_followup_candidates(desk, payload, principal):
    desk.query(first_call(payload, 'call-1', 'hotline-b'), principal)
    exclusion = follow(payload, request_id='call-2', conversation='hotline-b', text='!ＷＧ－０４')
    result = desk.query(exclusion, principal)
    assert 'pump-001' not in crew_ids(result)


def test_slate_change_supersedes_prior_receipts_and_blocks_handover(desk, payload, principal):
    first = desk.query(first_call(payload, 'call-1', 'hotline-c'), principal)
    second = desk.query(follow(payload, request_id='call-2', conversation='hotline-c',
                               facts={'water_cm': 44}), principal)
    # identical slate: no supersession yet
    assert second['call_thread']['superseded_receipts'] == []

    exclusion = desk.query(follow(payload, request_id='call-3', conversation='hotline-c',
                                  text='!ＷＧ－０４', at='2030-06-05T14:04:00Z'), principal)
    assert exclusion['call_thread']['superseded_receipts'] == [first['receipt'], second['receipt']]

    for stale in (first['receipt'], second['receipt']):
        with pytest.raises(InputProblem, match='unknown_or_invalidated_receipt'):
            desk.receipt(stale, payload['district'], principal)
        with pytest.raises(InputProblem, match='unknown_or_invalidated_receipt'):
            desk.handover(stale, payload['district'], {'choice': 'pump-001'}, principal,
                          clock=datetime.fromisoformat('2030-06-05T14:05:00+00:00'))


def test_conflicting_location_clue_pauses_dispatch_instead_of_routing_to_wrong_gate(
        desk, payload, principal):
    desk.publish({'publication': 'second-gate', 'expected_cursor': 1, 'changes': [
        {'id': 'pump-002', 'kind': 'pump', 'op': 'put', 'body': {
            'label': 'WG-09 East Sluice pump', 'scope': 'west-gate',
            'text': 'east sluice turnout',
            'attributes': {'catchments': ['canal-west'], 'min_depth_cm': 5, 'max_depth_cm': 120,
                           'callout_minutes': 20, 'high_clearance': True,
                           'entry_gate': 'service-gate-e', 'marker': 'WG-09'}}},
        {'id': 'alias-002', 'kind': 'alias', 'op': 'put', 'body': {
            'scope': 'west-gate', 'target': 'pump-002', 'terms': ['ＷＧ－０９']}},
    ]})
    desk.query(first_call(payload, 'call-1', 'hotline-d'), principal)
    redirected = desk.query(follow(payload, request_id='call-2', conversation='hotline-d',
                                   text='ＷＧ－０９', at='2030-06-05T14:03:00Z'), principal)
    assert redirected['action'] == 'ask-for-pump-location'
    assert redirected['retrieval']['location_conflict'] is True
    assert redirected['retrieval']['locator_conflict'] == ['pump-001', 'pump-002']
    assert redirected['dispatch_crews'] == []


def test_thread_readback_returns_every_dispatch_and_its_confirmations(desk, payload, principal):
    first = desk.query(first_call(payload, 'call-1', 'hotline-e'), principal)
    second = desk.query(follow(payload, request_id='call-2', conversation='hotline-e',
                               facts={'water_cm': 41}), principal)
    handover = desk.handover(second['receipt'], payload['district'], {'choice': 'pump-001'},
                             principal, clock=datetime.fromisoformat('2030-06-05T14:05:00+00:00'))
    assert handover['changed']

    readback = desk.thread(payload['district'], 'hotline-e', principal)
    assert readback['turns'] == 2
    assert [entry['turn'] for entry in readback['readback']] == [1, 2]
    assert [entry['receipt'] for entry in readback['readback']] == [first['receipt'], second['receipt']]
    assert readback['readback'][0]['confirmations'] == []
    assert readback['readback'][1]['confirmations'][0]['pump_choice'] == 'pump-001'
    assert readback['readback'][1]['superseded'] is False

    with pytest.raises(InputProblem, match='unknown_conversation'):
        desk.thread(payload['district'], 'missing-thread', principal)


def test_thread_turn_is_idempotent_and_replays_after_restart(desk, payload, principal):
    desk.query(first_call(payload, 'call-1', 'hotline-f'), principal)
    supplement = follow(payload, request_id='call-2', conversation='hotline-f',
                        facts={'water_cm': 44})
    recorded = desk.query(deepcopy(supplement), principal)
    assert desk.query(deepcopy(supplement), principal) == recorded

    reopened = Desk(desk.editions.path)
    assert reopened.query(deepcopy(supplement), principal) == recorded
    readback = reopened.thread(payload['district'], 'hotline-f', principal)
    assert [entry['turn'] for entry in readback['readback']] == [1, 2]


def test_threads_are_scoped_by_subject_and_scope(desk, payload, principal):
    desk.query(first_call(payload, 'call-1', 'hotline-g'), principal)
    from dataclasses import replace
    outsider = replace(principal, subject='other-operator')
    with pytest.raises(InputProblem, match='unknown_conversation'):
        desk.thread(payload['district'], 'hotline-g', outsider)
