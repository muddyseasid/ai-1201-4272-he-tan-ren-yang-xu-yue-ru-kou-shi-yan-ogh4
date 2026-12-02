from ..schema import number
from .contracts import applicable


def demand_location(frame):
    return (frame.demand.location
            or frame.demand.renewal_facts.get('location_code')
            or frame.demand.renewal_facts.get('location'))


class FeedbackBoard:
    """Receipt windows indexed by the flat tuple shapes used by the journal and tests.

    ``(experiment, arm, epoch)`` pools the whole renewal round; a fourth segment is the
    business domain (``scope``/policy ``lane``); a fifth is the district (``location_code``).
    A four-tuple whose tail is a district code is also indexed as a location window so
    neighbour borrowing works with either framing.
    """

    def __init__(self, feedback):
        self.windows = dict(feedback or {})
        self.location_index = {}
        for key, stats in self.windows.items():
            if not isinstance(key, tuple) or not stats or len(key) < 4 or key[0] is None:
                continue
            tail = key[3]
            if len(key) >= 5 and key[4]:
                self.location_index.setdefault((key[0], key[1], key[2], key[4]), stats)
            elif tail:
                self.location_index.setdefault((key[0], key[1], key[2], tail), stats)

    def local_window(self, watched, scope, location):
        experiment, arm, epoch = watched
        if location:
            exact = self.windows.get((experiment, arm, epoch, scope, location))
            if exact is not None:
                return exact, 'district'
            district = self.location_index.get((experiment, arm, epoch, location))
            if district is not None:
                return district, 'district'
        domain = self.windows.get((experiment, arm, epoch, scope))
        if domain is not None:
            return domain, 'domain'
        pooled = self.windows.get(watched)
        if pooled is not None:
            return pooled, 'pooled'
        return None, 'missing'

    def location_window(self, watched, location, scope=None):
        experiment, arm, epoch = watched
        if scope is not None:
            exact = self.windows.get((experiment, arm, epoch, scope, location))
            if exact is not None:
                return exact
        return self.location_index.get((experiment, arm, epoch, location))

    def domain_window(self, watched, domain):
        experiment, arm, epoch = watched
        direct = self.windows.get((experiment, arm, epoch, domain))
        if direct is not None:
            return direct
        total = {'measured': 0, 'faults': 0, 'elapsed': 0}
        found = False
        for key, stats in self.windows.items():
            if (isinstance(key, tuple) and len(key) >= 5 and key[:3] == watched
                    and key[3] == domain and stats):
                found = True
                for field in total:
                    total[field] += stats.get(field, 0) or 0
        return total if found else None

    def domains(self, watched):
        experiment, arm, epoch = watched
        domains = set()
        for key in self.windows:
            if not isinstance(key, tuple) or len(key) < 4 or key[:3] != watched:
                continue
            if len(key) == 4:
                domains.add(key[3])
            elif key[3]:
                domains.add(key[3])
        return {domain for domain in domains if domain}


def lane_caps(policies, at):
    """Best active policy values per configured lane (scope/domain key)."""
    best = {}
    for row in policies:
        if not _row_active(row, at):
            continue
        incumbent = best.get(row.lane)
        if incumbent is None or (-row.starts, row.ref) < (-incumbent.starts, incumbent.ref):
            best[row.lane] = row
    return {lane: row.values for lane, row in best.items()}


def _row_active(row, at):
    return row.starts <= at and (row.ends is None or at < row.ends)


def domain_health_summary(frame, policies, board, watched):
    # Report one entry per configured business domain that has receipts for this
    # experiment round. The request's own domain is the one that can flip this lookup's
    # arm; the map lets operators see that a healthy domain keeps routing while another
    # domain's failure rate has opened its circuit.
    summary = {}
    for domain, cap in sorted(lane_caps(policies, frame.demand.at).items()):
        window = board.domain_window(watched, domain)
        if window is None or not window.get('measured'):
            continue
        measured = window['measured']
        open_circuit = measured >= cap['minimum'] and degraded(window, cap)
        summary[domain] = {
            'open': bool(open_circuit),
            'measured': measured,
            'faults': window['faults'],
            'error_rate': round(window['faults'] / measured, 6) if measured else 0.0,
            'cap_lane': domain,
            'reason': 'review_circuit_open' if open_circuit else 'healthy',
        }
    frame.intake_trace['domain_circuits'] = summary
    return summary


def evaluate_health(frame, policies):
    experiment = frame.intake_trace.get('experiment')
    if not experiment:
        return
    watched = (experiment['name'], experiment['variant'], experiment['epoch'])
    settings = applicable(frame, policies)
    active = experiment['arm'] == experiment['variant']
    board = FeedbackBoard(frame.feedback)
    scope = frame.demand.scope
    location = demand_location(frame)
    if active and settings:
        cap = settings[0].values
        local, granularity = board.local_window(watched, scope, location)
        neighbour_readings = []
        for code in tuple(cap.get('neighbors', ())):
            window = board.location_window(watched, code, scope)
            if window is None:
                continue
            neighbour_readings.append({'location': code, 'measured': window['measured'],
                                      'faults': window['faults'], 'elapsed': window['elapsed']})
        local_measured = local['measured'] if local else 0
        borrowed_measured = sum(item['measured'] for item in neighbour_readings)
        evidence_measured = local_measured + borrowed_measured
        # Neighbour receipts may supply the sparse sample floor, but their faults and
        # elapsed pressure are never merged into the local congestion judgement.
        frame.intake_trace['review_evidence'] = {
            'granularity': granularity,
            'local_location': location,
            'local_measured': local_measured,
            'borrowed_measured': borrowed_measured,
            'evidence_measured': evidence_measured,
            'minimum': cap['minimum'],
            'neighbors': neighbour_readings,
            'congestion_scope': 'local' if local is not None else 'none',
        }
        experiment['observed'] = local_measured
        ready = local is not None and evidence_measured >= cap['minimum']
        if ready and degraded(local, cap):
            experiment['arm'] = experiment['control']
            experiment['reason'] = 'review_circuit_open'
            experiment['health'] = 'open'
            frame.renewal_blocks['review_circuit_open'] += 1
        else:
            experiment['health'] = 'healthy' if ready else 'insufficient_evidence'
    domain_health_summary(frame, policies, board, watched)
    arm = experiment['arm']
    for ref, entry in list(frame.intake_options.items()):
        if entry.renewal_facts.get('arm') != arm:
            frame.reject(ref, 'other_experiment_arm')
        else:
            frame.intake_options[ref] = entry.vote('review_pressure', 1., experiment_arm=arm)
    if frame.intake_options:
        frame.intake_trace['allocation'] = (experiment['name'], arm, experiment['epoch'])


def degraded(window, cap):
    return window['faults'] / window['measured'] >= cap['error_cap'] or (window['elapsed'] - 250 * window['faults']) >= window['measured'] * cap['max_elapsed']

def check_median_review(record, maximum):
    measured = record.renewal_facts.get('median_review')
    if measured is None:
        return None
    maximum = number(maximum, 'max_median_review', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (22.0 + clearance)
    return 0.34 * ratio, {'units': 'minutes', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}



def check_queue_spare(record, minimum):
    measured = record.renewal_facts.get('queue_spare')
    if measured is None:
        return None
    minimum = number(minimum, 'min_queue_spare', 0, 1_000_000)

    if measured < minimum:
        return None
    clearance = measured - minimum
    ratio = clearance / (3.0 + clearance)
    return 0.32 * ratio, {'units': 'count', 'observed': measured,
                               'request': minimum, 'constraint': 'min'}



def check_reviewer_count(record, minimum):
    measured = record.renewal_facts.get('reviewer_count')
    if measured is None:
        return None
    minimum = number(minimum, 'min_reviewer_count', 0, 1_000_000)

    if measured < minimum:
        return None
    clearance = measured - minimum
    ratio = clearance / (3.0 + clearance)
    return 0.33 * ratio, {'units': '人', 'observed': measured,
                               'request': minimum, 'constraint': 'min'}



def check_attachment_errors(record, maximum):
    measured = record.renewal_facts.get('attachment_errors')
    if measured is None:
        return None
    maximum = number(maximum, 'max_attachment_errors', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (2.0 + clearance)
    return 0.31 * ratio, {'units': 'count', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}


def operational_constraints(frame):
    checks = (
        ('max_median_review', check_median_review, 'median_review'),
        ('min_queue_spare', check_queue_spare, 'queue_spare'),
        ('min_reviewer_count', check_reviewer_count, 'reviewer_count'),
        ('max_attachment_errors', check_attachment_errors, 'attachment_errors'),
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
            explanations[field] = proof | {'field': metric, 'stage': 'review_saturation'}
            credibility.append(weight)
        else:
            frame.intake_options[ref] = entry.vote('review_saturation_measurements', sum(credibility), criteria=explanations)


def assess(frame, policies):
    preserve_paper_intake(frame, policies)
    operational_constraints(frame)
    evaluate_health(frame, policies)



def preserve_paper_intake(frame, sheets):
    assignment = frame.intake_trace.get('experiment')
    if not assignment or not frame.intake_options or assignment['arm'] != assignment['variant']:
        return
    submitted = frame.demand.renewal_facts.get('agreement')
    forms = []
    for row in frame.intake_options.values():
        if row.renewal_facts.get('arm') != assignment['variant']:
            continue
        if submitted and row.renewal_facts.get('organization') != submitted:
            continue
        current = row.renewal_facts.get('available_forms',0)
        signoffs = row.renewal_facts.get('absent_signatures',0)
        if current > 0 and signoffs==0:
            forms.append(row.ref)
    if not forms:
        assignment['arm'] = assignment['control']
        assignment['reason'] = 'paper_intake_required'
        frame.renewal_blocks['paper_intake_required'] += 1
