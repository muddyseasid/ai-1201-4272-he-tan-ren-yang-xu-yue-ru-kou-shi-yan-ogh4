from ..schema import active, key, strings
from ..schema import number
from .contracts import applicable


def organization_of(frame):
    return frame.demand.renewal_facts.get('agreement')


def evaluate_mutex(frame, policies):
    assignment = frame.intake_trace.get('experiment')
    if not assignment:
        return
    rules = applicable(frame, policies)
    taken = set(strings(frame.demand.renewal_facts.get('campaigns', []), 'campaigns', key))
    organization = organization_of(frame)
    conflicts = []
    cross_domain = []
    organization_hits = []

    def note(lock, why, cross=False):
        namespace = lock.values['namespace']
        conflicts.append(namespace)
        if cross and lock.lane not in ('global', frame.demand.scope):
            cross_domain.append(namespace)
            organization_hits.append({'namespace': namespace, 'lane': lock.lane, 'reason': why})

    # Same-domain (and global) leases: campaign tags carried by the renewal request
    # and principals explicitly reserved by the lease.
    for lock in rules:
        ns = lock.values['namespace']
        external = lock.values['flag']
        reserved = lock.values['reserved']
        if ns in taken or external in taken or frame.demand.actor in reserved:
            note(lock, 'campaign_tag_or_reserved_actor')

    # Cross-domain occupancy: a concurrent activity in another business domain can
    # still occupy the same organisation. Every active lease (any lane) that reserves
    # this organisation or matches one of its concurrent campaign tags blocks the
    # pilot. The allocator bucket in ``assignment`` is deliberately left untouched.
    for lock in policies:
        if not active(lock, frame.demand.at):
            continue
        reserved = set(lock.values['reserved'])
        cross_lane = lock.lane not in ('global', frame.demand.scope)
        if organization is not None and organization in reserved:
            note(lock, 'reserved_organization', cross=cross_lane)
        elif lock.values['namespace'] in taken or lock.values['flag'] in taken:
            note(lock, 'concurrent_campaign_tag', cross=cross_lane)

    if conflicts:
        assignment['arm'] = assignment['control']
        assignment['reason'] = 'conflicting_campaign'
        frame.intake_trace['blocked_namespaces'] = sorted(set(conflicts))
        frame.renewal_blocks['conflicting_campaign'] += 1
        if cross_domain:
            frame.intake_trace['cross_domain_occupancy'] = sorted(
                (hit for hit in organization_hits if hit['namespace'] in set(cross_domain)),
                key=lambda item: (item['lane'], item['namespace']))
            frame.renewal_blocks['cross_domain_occupancy'] += 1




def check_overlapping_campaigns(record, maximum):
    measured = record.renewal_facts.get('overlapping_campaigns')
    if measured is None:
        return None
    maximum = number(maximum, 'max_overlapping_campaigns', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (2.0 + clearance)
    return 0.34 * ratio, {'units': 'count', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}



def check_consent_hold(record, maximum):
    measured = record.renewal_facts.get('consent_hold')
    if measured is None:
        return None
    maximum = number(maximum, 'max_consent_hold', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (3.0 + clearance)
    return 0.26 * ratio, {'units': 'days', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}



def check_completed_clearance(record, minimum):
    measured = record.renewal_facts.get('completed_clearance')
    if measured is None:
        return None
    minimum = number(minimum, 'min_clearance', 0, 1_000_000)

    if measured < minimum:
        return None
    clearance = measured - minimum
    ratio = clearance / (3.0 + clearance)
    return 0.32 * ratio, {'units': 'count', 'observed': measured,
                               'request': minimum, 'constraint': 'min'}



def check_shared_sessions(record, maximum):
    measured = record.renewal_facts.get('shared_sessions')
    if measured is None:
        return None
    maximum = number(maximum, 'max_shared_sessions', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (4.0 + clearance)
    return 0.3 * ratio, {'units': 'count', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}


def operational_constraints(frame):
    checks = (
        ('max_overlapping_campaigns', check_overlapping_campaigns, 'overlapping_campaigns'),
        ('max_consent_hold', check_consent_hold, 'consent_hold'),
        ('min_clearance', check_completed_clearance, 'completed_clearance'),
        ('max_shared_sessions', check_shared_sessions, 'shared_sessions'),
    )
    filtered = [(field, evaluator, metric, frame.demand.renewal_facts[field]) for field, evaluator, metric in checks
                if field in frame.demand.renewal_facts]
    if not filtered:
        return
    for ref, entry in list(frame.intake_options.items()):
        explanations = dict(entry.renewal_facts.get('criteria', {}))
        credibility = []
        for field, verify, metric, value in filtered:
            admissible = verify(entry, value)
            if admissible is None:
                frame.reject(ref, metric + '_constraint')
                break
            weight, proof = admissible
            explanations[field] = proof | {'field': metric, 'stage': 'campaign_occupancy'}
            credibility.append(weight)
        else:
            frame.intake_options[ref] = entry.vote('campaign_occupancy_measurements', sum(credibility), criteria=explanations)


def assess(frame, policies):
    operational_constraints(frame)
    evaluate_mutex(frame, policies)
