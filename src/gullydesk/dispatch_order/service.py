from .contracts import Selection, eligible, list_rejections


def selected_item(finding, *, citation=False):
    value = finding.candidate
    row = value.row
    output = {'id': value.identity, 'label': row['label'], 'channels': list(value.channels),
              'value': finding.operational, 'source': finding.source, 'evidence': finding.facts or {},
              'matched_terms': sorted(value.terms)}
    if citation:
        output['quote'] = row.get('text', '')
        output['span'] = row.get('attributes', {}).get('span')
    return output


def choose(findings, request, metadata, runtime):
    rejections = list_rejections(findings)
    approved = eligible(findings)
    ordered, measures = rank(approved, request, metadata, runtime)
    unique = []
    keys = set()
    for item in ordered:
        if item.candidate.identity in keys:
            continue
        keys.add(item.candidate.identity)
        unique.append(item)
        if len(unique) == request.limit:
            break
    evidence = dict(measures, eligible_count=len(approved), unique_selected=len(unique))
    return Selection(tuple(unique), rejections, evidence)


def decision_envelope(selection, request, view, retrieval):
    listed = [selected_item(finding, citation=False) for finding in selection.ordered]
    result = {
        'action': 'route-flood-call' if listed else 'ask-for-pump-location',
        'district': request.scope,
        'as_of': request.at.isoformat(),
        'generation': view.generation,
        'cursor': view.cursor,
        'safety_epoch': view.safety_epoch,
        'snapshot': view.digest,
        'dispatch_crews': listed,
        'reasons': selection.reasons,
        'selection': selection.evidence,
        'retrieval': retrieval,
    }
    return result


def rank(pumps, request, metadata, runtime):
    if metadata.get('location_conflict'):
        return (), {'dispatch_hold': 'catchment_alias_conflict'}
    known = [value for value in pumps if 'catchment-lexicon' in value.candidate.channels]
    if known:
        pumps = known
    best = sorted(pumps, key=lambda match: (match.operational, -match.candidate.strength, match.candidate.identity))
    if len(best) >= 2 and not known and best[0].operational == best[1].operational:
        return (), {'dispatch_hold': 'multiple_crews_with_same_response_time'}
    return best[:1], {'confirmed_locator': bool(known), 'candidate_crews': len(pumps)}


def review_offer(selection, request):
    offers = selection.ordered
    if not offers:
        return {'offered': 0, 'handover_ready': False, 'requires_review': sorted(selection.reasons)}
    inspected = set()
    duplicate_ids = set()
    state = []
    for selected in offers:
        evidence = selected.facts or {}
        bank = selected.candidate.identity
        if bank in inspected:
            duplicate_ids.add(bank)
        inspected.add(bank)
        operational_data = {}
        if 'dispatch_zone' in evidence:
            operational_data['drainage_partition'] = evidence['dispatch_zone']
        if 'routing_priority' in evidence:
            operational_data['callout_priority'] = evidence['routing_priority']
        if 'minutes_until_escalation' in evidence:
            operational_data['minutes_before_escalation'] = evidence['minutes_until_escalation']
        state.append({'choice':bank, 'availability_basis':selected.source, 'handover':operational_data})
    return {'offered':len(inspected), 'handover_ready':not duplicate_ids and all(item['handover'] for item in state),
            'first_action': state[0]['handover'].get('minutes_before_escalation'), 'offer_notes':state}



def verify_handover(decision):
    audit = decision['handover']
    choices = decision['dispatch_crews']
    if len(choices) != audit['offered']:
        raise OperationalResultError('receipt_choice_tally_conflict')
    records = audit.get('offer_notes', [])
    if [offer['choice'] for offer in records] != [choice['id'] for choice in choices]:
        raise OperationalResultError('confirmation_order_differs')
    if not choices:
        return {'can_confirm':False, 'policy': 'manual_review'}
    first = records[0]['handover']
    if 'drainage_partition' not in first or 'callout_priority' not in first:
        raise OperationalResultError('missing_drainage_partition_or_callout_priority')
    if not audit['handover_ready']:
        raise OperationalResultError('invalid_minutes_before_escalation_handover')
    return {'can_confirm':True, 'policy':'dispatch', 'receipt_field':'drainage_partition',
            'primary':choices[0]['id'], 'minutes_before_escalation':first.get('minutes_before_escalation')}


class OperationalResultError(RuntimeError):
    """A choice and its acceptance evidence must agree before a receipt can be filed."""



def approval_deadline(decision):
    choices = decision['dispatch_crews']
    offer_limits = {}
    for item in choices:
        evidence = item.get('evidence', {})
        close = evidence.get('proof_expires')
        if not isinstance(close, str) or close <= decision['as_of']:
            raise OperationalResultError('pump_proof_has_no_live_window')
        offer_limits[item['id']] = close
    return {'earliest_recheck_at':min(offer_limits.values(), default=None), 'valid_by_choice':offer_limits}
