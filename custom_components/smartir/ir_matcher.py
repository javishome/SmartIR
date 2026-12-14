"""Exploratory per-pulse matcher shared by runtime and offline checks."""
import json
import math

MAX_DIAGNOSTIC_CANDIDATES = 3

def valid(timings):
    return (isinstance(timings, list) and bool(timings)
            and all(type(t) in (int, float) and math.isfinite(t) and 0 < t <= 65535
                    for t in timings))


def state_key(sample):
    return json.dumps(sample['state'], sort_keys=True)


def compile_references(references):
    """Validate once and index references by pulse count for runtime matching."""
    indexed = {}
    for ref in references:
        raw = ref['timings_us']
        if not valid(raw):
            raise ValueError('Invalid reference timings')
        ignored = ref.get('ignore_pulses', ())
        if (not isinstance(ignored, (list, tuple)) or len(ignored) > 32
                or any(type(i) != int or not 0 <= i < len(raw) for i in ignored)
                or len(set(ignored)) != len(ignored) or len(ignored) >= len(raw)):
            raise ValueError('Invalid ignored pulse indexes')
        indexed.setdefault(len(raw), []).append((ref, frozenset(ignored)))
    return indexed


def match(timings, references, absolute_us=100, relative=0.15, margin=0.25, *,
          max_outliers=0, min_failed_gap=2, min_len_for_outliers=100):
    """Gate aligned pulses (with optional bounded outlier budget), rank, and group by semantic state.

    Error unit: abs(a-b) / (absolute_us + relative * min(a,b)).
    Parameters are exploratory, not calibrated production defaults.
    """
    if (not all(math.isfinite(v) for v in (absolute_us, relative, margin))
            or absolute_us <= 0 or relative < 0 or margin < 0
            or type(max_outliers) != int or max_outliers < 0
            or type(min_failed_gap) != int or min_failed_gap < 1
            or type(min_len_for_outliers) != int or min_len_for_outliers < 0):
        raise ValueError('Invalid tolerance/margin')
    if not valid(timings):
        return dict(status='unknown', state=None, reason='invalid_timings', candidates=[])
    indexed = references if isinstance(references, dict) else compile_references(references)
    eff_max_out = max_outliers if len(timings) >= min_len_for_outliers else 0
    stop_after = eff_max_out + min_failed_gap if eff_max_out > 0 else 0
    # ponytail: exact index alignment only; new frame layouts need separate validation/alignment.
    grouped, diagnostics = {}, {}
    for ref, ignored in indexed.get(len(timings), ()):
        worst = total = 0
        failed_pulses = 0
        last_error = 0
        count = 0
        raw = ref['timings_us']
        pairs = enumerate(zip(timings, raw)) if ignored else zip(timings, raw)
        for pair in pairs:
            if ignored:
                index, (actual, expected) = pair
                if index in ignored:
                    continue
            else:
                actual, expected = pair
            error = abs(actual-expected) / (absolute_us + relative * min(actual, expected))
            if error > 1:
                failed_pulses += 1
                last_error = error
                if failed_pulses > stop_after:
                    break
                continue
            if error > worst:
                worst = error
            total += error
            count += 1
        if failed_pulses > stop_after:
            candidate = dict(reference=ref['number'], state=ref['state'],
                             source=ref.get('source'), applyable=ref.get('applyable', True),
                             preserve_fields=ref.get('preserve_fields', ()),
                             worst=last_error, mean=last_error, failed_pulses=failed_pulses)
            key = state_key(ref)
            if key not in diagnostics or candidate['worst'] < diagnostics[key]['worst']:
                diagnostics[key] = candidate
            continue
        candidate = dict(reference=ref['number'], state=ref['state'],
                         source=ref.get('source'), applyable=ref.get('applyable', True),
                         preserve_fields=ref.get('preserve_fields', ()),
                         worst=worst, mean=(total / count if count else last_error),
                         failed_pulses=failed_pulses)
        key = state_key(ref)
        prev = grouped.get(key)
        if prev is None or (candidate['failed_pulses'], candidate['worst']) < (prev['failed_pulses'], prev['worst']):
            grouped[key] = candidate
    ranked = sorted(grouped.values(), key=lambda c: (c['failed_pulses'], c['worst']))
    if not ranked or ranked[0]['failed_pulses'] > eff_max_out:
        status, reason = 'unknown', 'no_candidate_passed_per_pulse_gate'
    elif len(ranked) > 1:
        best_cand, second_cand = ranked[0], ranked[1]
        if best_cand['failed_pulses'] == 0 and second_cand['failed_pulses'] == 0:
            if second_cand['worst'] - best_cand['worst'] <= margin:
                status, reason = 'ambiguous', 'insufficient_state_margin'
            else:
                status, reason = 'matched', 'per_pulse_gate_and_state_margin'
        elif best_cand['failed_pulses'] > 0 and second_cand['failed_pulses'] - best_cand['failed_pulses'] < min_failed_gap:
            status, reason = 'ambiguous', 'insufficient_outlier_gap'
        else:
            status, reason = 'matched', 'per_pulse_gate_and_state_margin'
    else:
        status, reason = 'matched', 'per_pulse_gate_and_state_margin'
    candidates = ranked if status != 'unknown' else sorted(
        list(grouped.values()) + list(diagnostics.values()),
        key=lambda c: (c['failed_pulses'], c['worst']),
    )
    best = ranked[0] if status == 'matched' else None
    return dict(status=status, state=best['state'] if best else None,
                applyable=best['applyable'] if best else False,
                reason=reason, candidates=candidates[:MAX_DIAGNOSTIC_CANDIDATES])
