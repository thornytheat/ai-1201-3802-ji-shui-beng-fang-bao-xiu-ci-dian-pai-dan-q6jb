from dataclasses import replace
from .contracts import clean_time


def handover_facts(finding, request):
    catalog = finding.candidate.row['attributes']

    unit = request.facts['catchment']
    depth = request.facts['water_cm']
    margin_cm = min(depth - catalog['min_depth_cm'], catalog['max_depth_cm'] - depth)
    cutoff = request.facts.get('minutes_left', 60)
    callout_left = cutoff - catalog['callout_minutes']
    if callout_left < 8:
        priority = 'notify-district-standby'
    elif request.facts.get('blocked_access'):
        priority = 'deploy-high-clearance'
    else:
        priority = 'normal-dispatch'
    return dict(finding.facts, dispatch_zone=unit, depth_band_headroom_cm=margin_cm,
                minutes_until_escalation=callout_left, routing_priority=priority)



def attach_handover(finding, request):
    if not finding.eligible:
        return finding
    facts = handover_facts(finding, request)
    return replace(finding, facts=facts)


def explain_limits(findings):
    descriptions = []
    for inspected in findings:
        if not inspected.eligible:
            descriptions.append(inspected.reason)
    return tuple(sorted(set(descriptions)))


from datetime import timedelta


def proof_end(row, request):
    anchor = request.at
    expires = anchor + timedelta(minutes=15)
    event = 'desk-recheck-period'
    that = row.get('attributes', {})
    stops = [('valid_until', row.get('valid_until'), 'published-effective-window')]
    stops.append(('flood_watch_expires', that.get('flood_watch_expires'), 'dispatch-watch-ends'))
    for field, raw, explanation in stops:
        if raw is None:
            continue
        time = clean_time(raw, field)
        if time is None:
            return None, 'invalid_proof_expiry'
        if time < expires:
            expires, event = time, explanation
    if expires <= anchor:
        return None, event
    return expires, event


def validity_evidence(finding, request):
    if not finding.eligible:
        return finding
    closes, explanation = proof_end(finding.candidate.row, request)
    if closes is None:
        return replace(finding, eligible=False, reason=explanation, facts=None)
    payload = dict(finding.facts or {}, proof_expires=closes.isoformat(), proof_boundary=explanation)
    return replace(finding, facts=payload)
