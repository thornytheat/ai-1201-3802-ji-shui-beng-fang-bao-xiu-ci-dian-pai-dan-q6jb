from .handover import attach_handover, validity_evidence
from .contracts import Finding, inside, number, private_groups, supports
from ..pump_directory.contracts import reachable


def admit(candidate, view, request, groups):
    row = candidate.row
    if candidate.identity in view.masked:
        return Finding(candidate, False, 'operational_hold')
    if not reachable(row, request):
        return Finding(candidate, False, 'outside_effective_scope')
    required = private_groups(row)
    if required and required.isdisjoint(groups):
        return Finding(candidate, False, 'restricted_material')
    attributes = row.get('attributes', {})
    reason, value, evidence = check(attributes, request.facts, request.at)
    if reason:
        return Finding(candidate, False, reason)
    return attach_handover(Finding(candidate, True, 'admissible', value, 'catalog', evidence), request)


def evaluate(candidates, view, request, groups):
    return [validity_evidence(admit(candidate, view, request, groups), request) for candidate in candidates]


def check(station, incident, at):
    jurisdiction = incident.get('catchment')
    if not jurisdiction or not supports(station, jurisdiction, 'catchments'):
        return 'unconfirmed_drainage_catchment', None, None
    depth = incident.get('water_cm')
    minimum = number(station, 'min_depth_cm', maximum=300)
    maximum = number(station, 'max_depth_cm', maximum=500)
    if depth is None or not inside(minimum, maximum, depth):
        return 'crew_depth_band_mismatch', None, None
    callout = number(station, 'callout_minutes', maximum=240)
    if callout is None or callout > incident.get('minutes_left', 60):
        return 'callout_misses_response_window', None, None
    if incident.get('blocked_access') and station.get('high_clearance') is not True:
        return 'high_clearance_vehicle_required', None, None
    gate = station.get('entry_gate')
    if not isinstance(gate, str) or not gate:
        return 'entry_gate_unknown', None, None
    return None, callout, {'entry_gate': gate, 'catchment': jurisdiction, 'water_cm': depth}



def duty_review(findings, request):
    count = {}
    for finding in findings:
        if not finding.eligible:
            count[finding.reason] = count.get(finding.reason, 0) + 1
    result = {'observed':len(findings), 'admissible':len(findings)-sum(count.values())}
    if result['admissible']:
        return result
    missing = []
    intake = request.facts
    if 'catchment' not in intake:
        missing.append('catchment')
    if 'water_cm' not in intake:
        missing.append('water_cm')
    if 'minutes_left' not in intake:
        missing.append('minutes_left')
    highest = min(count, key=lambda reason: (-count[reason], reason), default='no_live_candidate')
    result.update(top_blocker=highest, unresolved_fields=missing, operator_action='请定位支渠入口、报告水深和预计可等时长')
    return result
