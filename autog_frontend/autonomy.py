"""Bounded, read-only autonomy presentation; never an authorization engine.

Only ag can replay the journal and enforce its final action boundary. This
module checks saved file identities, hash links and presentation fields. Its
projection deliberately excludes run credentials and arbitrary event payloads.
"""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import math
import os
import re
import stat
import time

from .studies import StudyError, component

STATE_LIMIT = 2 * 1024 * 1024
JOURNAL_LIMIT = 8 * 1024 * 1024
PLAN_LIMIT = 512 * 1024
ENTRY_LIMIT = 10000
DISPLAY_EVENTS = 30
PLAN_COUNT_LIMIT = 64
ATTEMPT_LIMIT = 1000
COUNTERS = ('attempt', 'remedy', 'cancel', 'reroute')
EVENTS = {'init', 'plan', 'confirm', 'begin', 'start', 'pause', 'resume',
          'finish', 'end', 'update', 'count', 'recover', 'snapshot',
          'submission_consume', 'submission_dispatch', 'submission_abort',
          'submission_boundary_failure', 'waiting', 'manual_takeover',
          'cancel_consume', 'cancel_result', 'early-recovered', 'finish_rejected',
          'link_observation', 'link_recheck', 'presubmit_failure', 'object_refused',
          'manual_resolution', 'unknown_reconciled', 'queue_handoff'}
HOLDER_FIELDS = {'holder_pid', 'holder_started_at', 'holder_host_sha256'}
PRESUBMIT_FIELDS = {'round_id', 'run_id', 'object_id', 'attempt_id', 'plan_sha256', 'reason'}
FINISH_REJECTIONS = ('no_active_lease', 'owner_mismatch', 'lease_expired', 'invalid_finish')
SUBMISSION_FIELDS = {'attempt_id', 'object_id', 'failure_class', 'ownership_sha256',
                     'round_id', 'run_id', 'plan_sha256', 'rule_sha256', 'max_attempts'}
WAITING_FIELDS = {'object_id', 'record_sha256', 'round_id', 'run_id', 'plan_sha256'}
CANCELLATION_FIELDS = {'run_id', 'plan_sha256', 'round_id', 'binding', 'ownership_sha256',
                       'kind', 'reason', 'evidence_sha256', 'lineage_sha256'}
CANCELLATION_RESULT_FIELDS = {'attempt_id', 'run_id', 'consumption_sha256', 'outcome',
                              'reason', 'evidence_sha256'}
POLICY_FIELDS = {'templates', 'clusters', 'max_cores_per_job', 'max_walltime',
                 'methods', 'routing_sha256', 'allow_relaxed'}
GAUSSIAN_METHOD_FIELDS = {'method', 'basis', 'basis_function_type', 'dispersion',
                          'solvent_model', 'solvent', 'integration_grid',
                          'opt_convergence', 'scf_convergence'}
PARAMETER_FIELDS = {
    'xtb': {'--verbose', '--input', '--gfn', '--opt', '--alpb', '--chrg', '--uhf'},
    'crest': {'--cinp', '--mdopt', '--gfn2', '--nci', '--gfnff', '--quick', '--squick',
              '--mquick', '--alpb', '--chrg', '--uhf', '--ewin'},
    'multiwfn': {'--analysis', '--grid'},
}


class UnsupportedAutonomy(ValueError):
    pass


def _require(condition):
    if not condition:
        raise ValueError('Invalid autonomy presentation data')


def _decode(raw):
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode('utf-8')

    def pairs(items):
        out = {}
        for key, value in items:
            _require(key not in out)
            out[key] = value
        return out

    def constant(_):
        raise ValueError('Non-finite JSON value')

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def _encode(data):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':'), allow_nan=False) + '\n').encode()


def _text(value, *, limit=8000, empty=False):
    _require(isinstance(value, str) and len(value) <= limit and (empty or bool(value.strip())))
    value.encode('utf-8')  # Reject lone surrogates before an HTTP encoder sees them.
    return value


def _identifier(value):
    _require(isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}', value))
    return value


def _digest(value):
    _require(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value))
    return value


def _number(value):
    _require(type(value) in (int, float) and math.isfinite(value) and value >= 0)
    return value


def _integer(value, minimum=0):
    _require(type(value) is int and minimum <= value <= 2**53 - 1)
    return value


def _mapping(value, limit=ENTRY_LIMIT):
    _require(isinstance(value, dict) and len(value) <= limit)
    return value


def _texts(value, limit=100):
    _require(isinstance(value, list) and len(value) <= limit)
    return [_text(item) for item in value]


def _totals(value):
    _require(isinstance(value, dict) and set(value) == set(COUNTERS))
    return {name: _integer(value[name]) for name in COUNTERS}


def _fields(value, fields):
    _mapping(value)
    if set(value) - fields:
        raise UnsupportedAutonomy('Unknown autonomy policy field')
    _require(set(value) == fields)


def _submission_policy(value):
    """Project known policy fields, without verifying methods or granting rights.

    These are saved ceilings. Chemistry, route matching and final enforcement
    stay in ag; this display adapter does not import or reproduce those checks.
    Unknown keys are unsupported instead of silently hiding a new constraint.
    """
    _optional_fields(value, POLICY_FIELDS, {'reroute'})
    templates = _texts(value['templates'], limit=5)
    _require(bool(templates) and len(set(templates)) == len(templates))
    if set(templates) - {'gaussian', 'gaussian-cp', *PARAMETER_FIELDS}:
        raise UnsupportedAutonomy('Unknown autonomy method template')
    _require(type(value['allow_relaxed']) is bool)
    walltime = _text(value['max_walltime'], limit=40)
    _require(re.fullmatch(r'[0-9]+:[0-5][0-9]:[0-5][0-9]', walltime))
    clusters = _mapping(value['clusters'], limit=100)
    _require(bool(clusters))
    public_clusters = {}
    for name, limits in clusters.items():
        _entry_name(name)
        _fields(limits, {'nodes', 'max_committed_cores', 'max_queued_cores', 'max_jobs'})
        nodes = _texts(limits['nodes'], limit=100)
        _require(len(set(nodes)) == len(nodes))
        for node in nodes:
            _text(node, limit=255)
        public_clusters[name] = dict(nodes=nodes, **{
            key: _integer(limits[key], 1)
            for key in ('max_committed_cores', 'max_queued_cores', 'max_jobs')})
    _fields(value['methods'], set(templates))
    public_methods = {}
    for template in templates:
        methods = value['methods'][template]
        _require(isinstance(methods, list) and 0 < len(methods) <= 100)
        public_methods[template] = []
        for method in methods:
            if template in ('gaussian', 'gaussian-cp'):
                _fields(method, GAUSSIAN_METHOD_FIELDS)
                item = {key: _text(method[key], limit=1000)
                        for key in GAUSSIAN_METHOD_FIELDS - {'scf_convergence'}}
                _require(item['opt_convergence'] in ('normal', 'tight', 'verytight'))
                item['scf_convergence'] = _integer(method['scf_convergence'], 8)
                _require(item['scf_convergence'] <= 12)
            else:
                _fields(method, {'parameters'})
                parameters = _mapping(method['parameters'], limit=30)
                if set(parameters) - PARAMETER_FIELDS[template]:
                    raise UnsupportedAutonomy('Unknown autonomy template parameter')
                item = dict(parameters={key: _text(value, limit=1000, empty=True)
                                        for key, value in parameters.items()})
            public_methods[template].append(item)
    result = dict(templates=templates, clusters=public_clusters,
                  max_cores_per_job=_integer(value['max_cores_per_job'], 1),
                  max_walltime=walltime, methods=public_methods,
                  routing_sha256=_digest(value['routing_sha256']), allow_relaxed=value['allow_relaxed'])
    if 'reroute' in value:
        options = value['reroute']
        _optional_fields(options, {'entries'}, {'min_queue_minutes', 'max_per_object', 'max_per_wake'})
        entries = _texts(options['entries'])
        _require(entries and len(set(entries)) == len(entries) and set(entries) <= clusters.keys())
        result['reroute'] = dict(entries=entries)
        for key in ('min_queue_minutes', 'max_per_object', 'max_per_wake'):
            if key in options:
                limit = _integer(options[key], 1)
                _require(key == 'min_queue_minutes' or limit <= 2)
                result['reroute'][key] = limit
    return result


def _optional_fields(value, required, optional=()):
    _mapping(value)
    if set(value) - required - set(optional):
        raise UnsupportedAutonomy('Unknown autonomy record field')
    _require(required <= set(value))


def _version_fields(value):
    _fields(value, {'ag_version', 'git_commit', 'dirty', 'rdkit', 'goodvibes'})
    _require(type(value['dirty']) is bool and isinstance(value['git_commit'], str)
             and re.fullmatch(r'[0-9a-f]{40,64}', value['git_commit']))
    for key in ('ag_version', 'rdkit', 'goodvibes'):
        _text(value[key], limit=200)


def _private_event_fields(value, required, *, versions=True, optional=()):
    # This path only reads raw journal events; public() sanitizes state, not
    # journal data. Require private evidence fields, validate, then omit them.
    _optional_fields(value, required | {'token_sha256'} | ({'versions'} if versions else set()), optional)
    _digest(value['token_sha256'])
    if versions:
        _version_fields(value['versions'])


def _timestamp(value, *, utc=False):
    _require(isinstance(value, str) and re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?'
        r'(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value))
    stamp = datetime.fromisoformat(value)
    _require(not utc or stamp.tzinfo == timezone.utc)
    return stamp.timestamp()


def _holder(value, started):
    # ag hashes the OS boot UUID into holder_host_sha256. Neither the UUID nor
    # a separate machine name is a journal field. Never probe the local PID.
    if HOLDER_FIELDS.intersection(value):
        _require(HOLDER_FIELDS <= value.keys())
        _require(_integer(value['holder_pid'], 1) <= 2**31 - 1)
        _require(_timestamp(value['holder_started_at'], utc=True) <= started)
        _digest(value['holder_host_sha256'])
    if 'observe_only' in value:
        _require(type(value['observe_only']) is bool)


def _lease(value, at, *, public=False):
    required = {'run_id', 'round_id', 'owner', 'started_at', 'run_until', 'expires_at'}
    if not public:
        required.add('token_sha256')
    _optional_fields(value, required, HOLDER_FIELDS | {'observe_only', 'token_sha256'})
    if 'token_sha256' in value:
        _digest(value['token_sha256'])
    _identifier(value['run_id'])
    _identifier(value['round_id'])
    _text(value['owner'])
    started, until, expires = (_number(value[key]) for key in ('started_at', 'run_until', 'expires_at'))
    _require(started <= at and started <= until <= expires)
    _holder(value, started)


def _entry_name(value):
    _require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value))
    return value


def _link_report(report, at):
    """Check the persisted ag-link-health/1 summary, without publishing entries."""
    _fields(report, {'schema', 'observed_at', 'status', 'entries'})
    _require(report['schema'] == 'ag-link-health/1' and _number(report['observed_at']) == at)
    rows = report['entries']
    _require(isinstance(rows, list) and len(rows) <= ENTRY_LIMIT)
    previous = ''
    for row in rows:
        _fields(row, {'name', 'relay_group', 'sampled_at', 'age_seconds', 'interval_seconds', 'status', 'reason'})
        _require(_entry_name(row['name']) > previous)
        previous = row['name']
        if row['relay_group'] is not None:
            _entry_name(row['relay_group'])
        age, interval = row['age_seconds'], row['interval_seconds']
        if row['sampled_at'] is None:
            _require(age is None)
        else:
            # An unknown future sample has a negative, finite age.
            _require(type(age) in (float, int) and age == at - _timestamp(row['sampled_at']))
        if interval is not None:
            _require(_integer(interval, 30) <= 600)
        if row['status'] == 'unknown':
            _require(row['reason'] in ('missing', 'invalid', 'configuration', 'future', 'stale'))
        else:
            _require(row['status'] in ('success', 'failed') and interval is not None
                     and age is not None and 0 <= age <= 3 * interval)
            _require(row['reason'] == ('sample_failed' if row['status'] == 'failed' else None))
    states = {row['status'] for row in rows}
    relay = {row['status'] for row in rows if row['relay_group'] is not None}
    if states == {'failed'}:
        expected = 'local_outage'
    elif relay == {'failed'} and 'success' in states:
        expected = 'relay_outage'
    elif not states or 'unknown' in states:
        expected = 'unknown'
    else:
        expected = 'cluster_failure' if 'failed' in states else 'healthy'
    _require(report['status'] == expected)


def _start_event(data, at):
    _private_event_fields(data, {'plan_id', 'owner', 'run_id', 'takeover_reason', 'previous_lease',
                                 'recovered_stale_state'},
                          optional=HOLDER_FIELDS | {'observe_only', 'link_health', 'link_recheck', 'ssh_pause_scope'})
    _identifier(data['plan_id'])
    _identifier(data['run_id'])
    _text(data['owner'])
    _require(type(data['recovered_stale_state']) is bool)
    _holder(data, at)
    if {'link_health', 'link_recheck', 'ssh_pause_scope'}.intersection(data):
        _link_report(data['link_health'], at)
        settings = data['link_recheck']
        _fields(settings, {'link_recheck_interval_minutes', 'link_recheck_max_attempts'})
        _integer(settings['link_recheck_interval_minutes'], 1)
        _require(_integer(settings['link_recheck_max_attempts']) <= 2)
        if 'ssh_pause_scope' in data:
            _require(data['ssh_pause_scope'] == 'all-entries')
    previous = data['previous_lease']
    if previous is None:
        _require(data['takeover_reason'] is None and not data['recovered_stale_state'])
        return {}
    _lease(previous, at)
    _require(previous['expires_at'] <= at)
    return dict(reason=_public_reason(data['takeover_reason']))


def _submission_identity(value):
    result = {key: _identifier(value[key]) for key in ('attempt_id', 'object_id', 'round_id', 'run_id')}
    result.update({key: _digest(value[key]) for key in ('ownership_sha256', 'plan_sha256', 'rule_sha256')})
    failure = value['failure_class']
    if failure is not None:
        _require(_text(failure) == failure.strip())
        failure = _public_reason(failure)
    if 'queue_source' in value:
        _require(_identifier(value['queue_source']) != value['attempt_id'] and failure is None)
    result.update(failure_class=failure, max_attempts=_integer(value['max_attempts'], 1))
    return result


def _boundary_kind(value):
    if 'failure_kind' in value:
        kind = value['failure_kind']
        _require(kind in ('ssh', 'link', 'object', 'global', 'unknown_pending_reconcile'))
        if kind == 'unknown_pending_reconcile':
            _require(value['dispatched'] is True and value['reason'] == 'unknown')


def _outcome(value, fields):
    if value is None:
        return None
    _optional_fields(value, fields, {'failure_kind'} if 'dispatched' in fields else ())
    result = dict(at=_number(value['at']))
    if 'reason' in fields:
        result['reason'] = _public_reason(value['reason'])
    if 'dispatched' in fields:
        _require(type(value['dispatched']) is bool)
        _boundary_kind(value)
        result['dispatched'] = value['dispatched']
    return result


def _submission(value):
    _optional_fields(value, SUBMISSION_FIELDS | {'plan_id', 'at', 'dispatch_started', 'aborted_before_dispatch'},
                     {'owner_token_sha256', 'boundary_failure', 'queue_source'})
    if 'owner_token_sha256' in value:
        _digest(value['owner_token_sha256'])
    result = _submission_identity(value)
    result.update(plan_id=_identifier(value['plan_id']), at=_number(value['at']),
                  dispatch_started=_outcome(value['dispatch_started'], {'at'}),
                  aborted_before_dispatch=_outcome(value['aborted_before_dispatch'], {'at', 'reason'}))
    dispatched = result['dispatch_started'] is not None
    aborted = result['aborted_before_dispatch'] is not None
    _require(not (dispatched and aborted))
    if 'boundary_failure' in value:
        _require(value['boundary_failure'] is not None)
        result['boundary_failure'] = _outcome(value['boundary_failure'], {'at', 'dispatched', 'reason'})
        _require(result['boundary_failure']['dispatched'] == dispatched)
        _require(dispatched or aborted)
    return result


def _waiting(value, *, saved):
    _fields(value, WAITING_FIELDS | ({'plan_id', 'at'} if saved else set()))
    result = {key: _identifier(value[key]) for key in ('object_id', 'round_id', 'run_id')}
    result.update({key: _digest(value[key]) for key in ('record_sha256', 'plan_sha256')})
    if saved:
        result.update(plan_id=_identifier(value['plan_id']), at=_number(value['at']))
    return result


def _presubmit(value, *, saved=False):
    if saved:
        _fields(value, PRESUBMIT_FIELDS | {'at'})
    else:
        _private_event_fields(value, PRESUBMIT_FIELDS, versions=False)
    for key in ('round_id', 'run_id', 'object_id'):
        _identifier(value[key])
    if value['attempt_id'] is not None:
        _identifier(value['attempt_id'])
    _digest(value['plan_sha256'])
    _text(value['reason'])  # Transport exception text is private, even in ag status.


def _consumption_views(state, view):
    """Count only structurally valid saved rows, not successes or free capacity.

    Missing fields remain missing for old records. Cross-store reconciliation,
    reservation consumption and action eligibility belong exclusively to ag.
    """
    if 'presubmit_failures' in state:
        failures = state['presubmit_failures']
        _require(isinstance(failures, list) and len(failures) <= ENTRY_LIMIT)
        for failure in failures:
            _presubmit(failure, saved=True)
            _require(_number(failure['at']) <= view['updated_at'])
    if 'submissions' in state:
        records = _mapping(state['submissions'])
        projected = []
        for key, value in records.items():
            row = _submission(value)
            _require(key == row['attempt_id'] and row['at'] <= view['updated_at'])
            for field in ('dispatch_started', 'aborted_before_dispatch', 'boundary_failure'):
                item = row.get(field)
                if item is not None:
                    _require(row['at'] <= item['at'] <= view['updated_at'])
            projected.append(row)
        current_round = state['current_round']
        view.update(submissions=sorted(projected, key=lambda row: (row['at'], row['attempt_id']))[-DISPLAY_EVENTS:],
                    submissions_count=len(projected),
                    current_round_submission_count=(sum(row['round_id'] == current_round for row in projected)
                                                    if current_round is not None else None),
                    submissions_truncated=len(projected) > DISPLAY_EVENTS)
    if 'submission_pause' in state:
        value = state['submission_pause']
        _fields(value, {'at', 'attempt_id', 'round_id', 'reason'})
        pause = dict(at=_number(value['at']), attempt_id=_identifier(value['attempt_id']),
                     round_id=_identifier(value['round_id']), reason=_public_reason(value['reason']))
        _require(pause['at'] <= view['updated_at'])
        view['submission_pause'] = pause
    if 'waiting' in state:
        values = state['waiting']
        _require(isinstance(values, list) and len(values) <= ENTRY_LIMIT)
        projected = [_waiting(value, saved=True) for value in values]
        _require(all(row['at'] <= view['updated_at'] for row in projected))
        view.update(waiting=sorted(projected, key=lambda row: row['at'])[-DISPLAY_EVENTS:],
                    waiting_count=len(projected), waiting_truncated=len(projected) > DISPLAY_EVENTS)


def _submission_event(op, data, at):
    if op == 'submission_consume':
        _private_event_fields(data, {'record'}, optional={'failure_accounting'})
        if 'failure_accounting' in data:
            _require(data['failure_accounting'] == 'separate-presubmit/1')
        _optional_fields(data['record'], SUBMISSION_FIELDS, {'queue_source'})
        return dict(submission=_submission_identity(data['record']))
    if op == 'presubmit_failure':
        _presubmit(data)
        return {}
    if op in ('submission_dispatch', 'submission_abort'):
        required = {'attempt_id', 'ownership_sha256', 'round_id', 'run_id', 'plan_sha256'}
        if op == 'submission_abort':
            required.add('reason')
        _private_event_fields(data, required)
        _digest(data['ownership_sha256'])
        _digest(data['plan_sha256'])
        result = {key: _identifier(data[key]) for key in ('attempt_id', 'round_id', 'run_id')}
        if op == 'submission_abort':
            result['reason'] = _public_reason(data['reason'])
        return result
    if op == 'submission_boundary_failure':
        _private_event_fields(data, {'attempt_id', 'ownership_sha256', 'run_id', 'dispatched', 'reason'},
                              versions=False, optional={'failure_kind'})
        _digest(data['ownership_sha256'])
        _require(type(data['dispatched']) is bool)
        _boundary_kind(data)
        return dict(attempt_id=_identifier(data['attempt_id']), run_id=_identifier(data['run_id']),
                    dispatched=data['dispatched'], reason=_public_reason(data['reason']))
    if op == 'waiting':
        _private_event_fields(data, WAITING_FIELDS)
        row = _waiting({key: data[key] for key in WAITING_FIELDS}, saved=False)
        return {key: row[key] for key in ('object_id', 'round_id', 'run_id', 'record_sha256')}
    if op == 'manual_takeover':
        _fields(data, {'previous_lease', 'writer_id', 'study_key', 'reason'})
        _lease(data['previous_lease'], at)
        _require(data['previous_lease']['expires_at'] <= at)
        _require(isinstance(data['writer_id'], str) and re.fullmatch('[0-9a-f]{32}', data['writer_id']))
        _digest(data['study_key'])
        return dict(reason=_public_reason(data['reason']))
    raise UnsupportedAutonomy('Unknown submission event')


def _public_reason(value):
    value = _text(value)
    # public() removes the private hash field but leaves reason text intact.
    # Apply the same narrow free-text rule to raw and public records. Evidence
    # hashes remain available in their dedicated, typed presentation fields.
    value = re.sub(r'(?<![A-Za-z0-9_])[0-9a-fA-F]{32}(?:[0-9a-fA-F]{32})?(?![A-Za-z0-9_])',
                   '[凭据已隐藏]', value)
    # Reasons remain plain text. Do not publish local paths or turn a saved
    # reference into a file lookup. Quoted paths may contain spaces; a bare
    # path may continue across spaces into another path segment or extension.
    prefix = r'(?:[A-Za-z]:[\\/]|\\\\|/)'
    atom = r'''[^\s"'<>，。；,;()（）]+'''
    spaced = r'''[^\r\n"'<>，。；,;()（）]*'''
    bare = prefix + atom + r'(?:[ \t]+' + spaced + r'(?:[\\/]' + atom + r'|\.[A-Za-z0-9]{1,12}))?'
    quoted = '"' + prefix + r'''[^"\r\n]*"|''' + "'" + prefix + r"[^'\r\n]*'"
    paths = '(?:' + quoted + r'|(?<![A-Za-z0-9_/])' + bare + ')'
    value = re.sub(paths, '[路径已隐藏]', value)
    if re.search(r'@|\b(?:stderr|hostname|account|username|host)\b|\b[\w-]+(?:\.[a-zA-Z][\w-]*)+\b', value, re.I):
        return '[私有详情已隐藏]'
    return value


def _binding_attempt(binding):
    """Historical cancellation and snapshot bindings use raw, scheduler-specific job IDs."""
    _fields(binding, {'study_id', 'attempt_id', 'cluster', 'scheduler', 'job_id',
                      'manifest_sha256', 'submission_sha256'})
    _identifier(binding['study_id'])
    _entry_name(binding['cluster'])
    _require(binding['scheduler'] in ('pbs', 'slurm'))
    pattern = r'[1-9][0-9]*' if binding['scheduler'] == 'slurm' else r'[0-9]+(?:\.[A-Za-z0-9][A-Za-z0-9_.-]*)?'
    _require(re.fullmatch(pattern, _text(binding['job_id'], limit=255)))
    _digest(binding['manifest_sha256'])
    _digest(binding['submission_sha256'])
    return _identifier(binding['attempt_id'])


def _cancellation(value, *, saved):
    if saved:
        _optional_fields(value, CANCELLATION_FIELDS | {'versions', 'at', 'seq', 'consumption_sha256'},
                         {'token_sha256'})
        _version_fields(value['versions'])
        if 'token_sha256' in value:
            _digest(value['token_sha256'])
    else:
        _private_event_fields(value, CANCELLATION_FIELDS)
    kind = value['kind']
    _require(kind in ('no_progress', 'reroute'))
    lineage = value['lineage_sha256']
    if kind == 'reroute':
        _digest(lineage)
    else:
        _require(lineage is None)
    result = dict(attempt_id=_binding_attempt(value['binding']), run_id=_identifier(value['run_id']),
                  round_id=_identifier(value['round_id']), kind=kind, lineage_sha256=lineage,
                  reason=_public_reason(value['reason']))
    for key in ('plan_sha256', 'ownership_sha256', 'evidence_sha256'):
        result[key] = _digest(value[key])
    if saved:
        result.update(at=_number(value['at']), seq=_integer(value['seq'], 1),
                      consumption_sha256=_digest(value['consumption_sha256']))
    return result


def _cancellation_result(value, *, saved):
    if saved:
        _fields(value, CANCELLATION_RESULT_FIELDS | {'at', 'seq'})
    else:
        _private_event_fields(value, CANCELLATION_RESULT_FIELDS, versions=False)
    _require(value['outcome'] in ('accepted', 'unknown'))
    result = dict(attempt_id=_identifier(value['attempt_id']), run_id=_identifier(value['run_id']),
                  outcome=value['outcome'], reason=_public_reason(value['reason']),
                  consumption_sha256=_digest(value['consumption_sha256']),
                  evidence_sha256=_digest(value['evidence_sha256']))
    if saved:
        result.update(at=_number(value['at']), seq=_integer(value['seq'], 1))
    return result


def _cancellation_views(state, view):
    """Display saved consumption and receipts, never qualification or stopped jobs."""
    cancellations = {}
    positions = set()
    for field in ('cancellations', 'cancellation_results'):
        if field not in state:
            continue
        values = _mapping(state[field])
        rows = []
        for key, value in values.items():
            if field == 'cancellations':
                row = _cancellation(value, saved=True)
                cancellations[key] = row
            else:
                original = cancellations.get(key)
                _require(original is not None)
                row = _cancellation_result(value, saved=True)
                _require(row['run_id'] == original['run_id']
                         and row['consumption_sha256'] == original['consumption_sha256']
                         and row['seq'] > original['seq'] and row['at'] >= original['at'])
            _require(key == row['attempt_id'] and row['seq'] <= view['seq']
                     and row['at'] <= view['updated_at'] and row['seq'] not in positions)
            positions.add(row['seq'])
            rows.append(row)
        view[field] = sorted(rows, key=lambda row: row['seq'])[-DISPLAY_EVENTS:]
        view[field + '_count'] = len(rows)
        view[field + '_truncated'] = len(rows) > DISPLAY_EVENTS
    if 'reroute_lineages' in state:
        values = _mapping(state['reroute_lineages'])
        rows = []
        attempts = set()
        for key, value in values.items():
            lineage, attempt = _digest(key), _identifier(value)
            original = cancellations.get(attempt)
            _require(original is not None and original['kind'] == 'reroute'
                     and original['lineage_sha256'] == lineage and attempt not in attempts)
            attempts.add(attempt)
            rows.append(dict(lineage_sha256=lineage, attempt_id=attempt))
        _require(attempts == {key for key, row in cancellations.items() if row['kind'] == 'reroute'})
        view.update(reroute_lineages=sorted(rows, key=lambda row: row['lineage_sha256'])[:DISPLAY_EVENTS],
                    reroute_lineages_count=len(rows), reroute_lineages_truncated=len(rows) > DISPLAY_EVENTS)


def _snapshot_summary(value, *, seq=None):
    """Display capture provenance only; never open the referenced snapshot."""
    fields = {'binding', 'snapshot', 'run_id', 'round_id', 'plan_sha256', 'snapshot_sha256', 'log_sha256',
              'capture_started_at', 'captured_at', 'capture_finished_at', 'capture_started_seq'}
    if seq is None:
        _fields(value, fields | {'seq'})
        seq = _integer(value['seq'], 1)
    else:
        _private_event_fields(value, fields)
    _digest(value['plan_sha256'])
    _require(_integer(value['capture_started_seq'], 1) < seq)
    captured = _number(value['captured_at'])
    _require(_number(value['capture_started_at']) <= captured <= _number(value['capture_finished_at']))
    reference = value['snapshot']
    _require(isinstance(reference, str) and re.fullmatch(r'snapshots/[0-9]{8}T[0-9]{12}Z', reference))
    datetime.strptime(reference, 'snapshots/%Y%m%dT%H%M%S%fZ')
    return dict(attempt=_binding_attempt(value['binding']), run_id=_identifier(value['run_id']),
                round_id=_identifier(value['round_id']), snapshot=reference,
                captured_at=captured,
                snapshot_sha256=_digest(value['snapshot_sha256']), log_sha256=_digest(value['log_sha256']))


def _base(status, reason, at):
    return dict(status=status, reason=reason, phase=None, manual_actions_blocked=status != 'absent',
                manual_block_reason=reason if status != 'absent' else None,
                verification='saved-files-only', integration='pending-backend-action-boundary',
                checked_at=at, seq=None, journal_sha256=None, plans=[], current_plan=None,
                current_round=None, current_run=None, lease=None, totals=None, updated_at=None,
                summary=None, pending=[], events=[], events_truncated=False,
                relaxed_inputs=[], relaxed_inputs_warning=None)


def manual_block(view):
    """A refusal reason, not permission to bypass ag's action boundary."""
    if view['status'] == 'absent':
        return None
    if view['status'] != 'ok':
        return view['reason'] or '自主运行状态无法核验，手动操作已阻止。'
    if view['phase'] == 'running':
        return '自主轮次仍在运行；请先由负责人暂停。唤醒间隙或租约过期不代表轮次结束。'
    if view['lease'] is not None and view['lease']['status'] == 'active':
        return '自主轮次已暂停，但当前唤醒仍持有有效租约；请等待持锁会话释放后再操作。'
    return None


def _project(snapshot, at, *, public=False):
    _mapping(snapshot)
    seq = _integer(snapshot['seq'], 1)
    digest = _digest(snapshot['journal_sha256'])
    state = _mapping(snapshot['state'])
    if state.get('schema') != 'ag-autonomy/1':
        return _base('unsupported', '不支持的自主运行记录版本；手动操作已阻止。', at)
    phase = state['phase']
    _require(phase in ('running', 'paused', 'ended') and type(state['paused']) is bool)
    _require(phase == 'ended' or state['paused'] == (phase == 'paused'))
    updated_at = _number(state['updated_at'])
    _require(at >= updated_at)
    plans = _mapping(state['plans'], PLAN_COUNT_LIMIT)
    rounds = _mapping(state['rounds'])
    runs = _mapping(state['runs'])
    _mapping(state['counts'])
    _mapping(state['objects'])
    view = _base('ok', None, at)
    view.update(seq=seq, journal_sha256=digest, phase=phase, updated_at=updated_at,
                totals=_totals(state['totals']), summary=_text(state['summary'], empty=True),
                # ag also copies object_refused exception details into pending.
                pending=[item.split(': 需要你看 — ', 1)[0] + ': 需要你看'
                         if ': 需要你看 — ' in item else item for item in _texts(state['pending'])])
    for plan_id, plan in plans.items():
        _identifier(plan_id)
        _mapping(plan)
        body = plan['body']
        _fields(body, {'id', 'created_at', 'versions', 'spec'})
        _require(body['id'] == plan_id)
        spec = _mapping(body['spec'])
        required_spec = {'goal', 'comparison_groups', 'method_policy', 'mechanism_scope',
                         'system_rules', 'estimated_hours', 'attempt_limit', 'valid_until'}
        if set(spec) - required_spec - {'submission_policy'}:
            raise UnsupportedAutonomy('Unknown autonomy plan constraint')
        _require(required_spec <= set(spec))
        _version_fields(body['versions'])
        public_versions = dict(body['versions'])
        rules = spec['system_rules']
        _fields(rules, {'main', 'small'})
        created = _number(body['created_at'])
        valid_until = _number(spec['valid_until'])
        _require(valid_until > created and _number(spec['estimated_hours']) > 0)
        groups = _texts(spec['comparison_groups'])
        _require(bool(groups))
        public_spec = dict(goal=_text(spec['goal']), comparison_groups=groups,
                           method_policy=_text(spec['method_policy']),
                           mechanism_scope=_text(spec['mechanism_scope']),
                           system_rules={key: _text(rules[key]) for key in ('main', 'small')},
                           estimated_hours=spec['estimated_hours'],
                           attempt_limit=_integer(spec['attempt_limit'], 1), valid_until=valid_until)
        if 'submission_policy' in spec:
            public_spec['submission_policy'] = _submission_policy(spec['submission_policy'])
        plan_digest = _digest(plan['sha256'])
        _require(sha256(_encode(body)).hexdigest() == plan_digest)
        confirmation = plan['confirmation']
        if confirmation is not None:
            _mapping(confirmation)
            _require(confirmation['sha256'] == plan_digest)
            confirmation = dict(at=_number(confirmation['at']), quote=_text(confirmation['quote']),
                                sha256=plan_digest)
        view['plans'].append(dict(id=plan_id, sha256=plan_digest, created_at=created,
                                  versions=public_versions, spec=public_spec, confirmation=confirmation))
    current_plan, current_round = state['current_plan'], state['current_round']
    if current_plan is not None:
        _require(_identifier(current_plan) in plans)
    view['current_plan'] = current_plan
    if current_round is not None:
        row = _mapping(rounds[_identifier(current_round)])
        ids = row['plan_ids']
        _require(isinstance(ids, list) and 0 < len(ids) <= PLAN_COUNT_LIMIT)
        _require(all(_identifier(item) in plans for item in ids))
        ended = row['ended_at']
        if ended is not None:
            _number(ended)
        view['current_round'] = dict(id=current_round, started_at=_number(row['started_at']),
                                     ended_at=ended, plan_ids=ids, totals=_totals(row['totals']))
        _require((phase == 'ended') == (ended is not None))
    if phase != 'ended':
        _require(current_plan is not None and current_round is not None)
        _require(plans[current_plan]['confirmation'] is not None)
    _consumption_views(state, view)
    _cancellation_views(state, view)
    if 'snapshots' in state:
        saved_snapshots = _mapping(state['snapshots'])
        projected = []
        for key, row in saved_snapshots.items():
            item = _snapshot_summary(row)
            _require(key == item['attempt'] + '/' + item['snapshot'])
            item['seq'] = _integer(row['seq'], 1)
            _require(item['seq'] <= seq and row['capture_finished_at'] <= updated_at)
            projected.append(item)
        _require(len({item['seq'] for item in projected}) == len(projected))
        view['snapshots'] = sorted(projected, key=lambda item: item['seq'])[-DISPLAY_EVENTS:]
        view['snapshots_truncated'] = len(projected) > DISPLAY_EVENTS
    lease = state['lease']
    if lease is not None:
        _lease(lease, updated_at, public=public)
        run_id = lease['run_id']
        _require(phase != 'ended' and lease['round_id'] == current_round)
        started, run_until, expires = lease['started_at'], lease['run_until'], lease['expires_at']
        row = _mapping(runs[run_id])
        _require(row['round_id'] == current_round and row['started_at'] == started and row['ended_at'] is None)
        view['lease'] = dict(run_id=run_id, round_id=current_round, started_at=started,
                             run_until=run_until, expires_at=expires,
                             status='active' if at < expires else 'expired')
        view['current_run'] = dict(id=run_id, started_at=started, ended_at=None,
                                   outcome=row['outcome'], totals=_totals(row['totals']))
        _require(row['outcome'] is None)
        for source, target in ((lease, view['lease']), (row, view['current_run'])):
            if 'observe_only' in source:
                _require(type(source['observe_only']) is bool)
                target['observe_only'] = source['observe_only']
        _require(lease.get('observe_only', False) == row.get('observe_only', False))
    view['manual_block_reason'] = manual_block(view)
    view['manual_actions_blocked'] = view['manual_block_reason'] is not None
    return view


def validate_status(payload, now=None):
    """Whitelist an ag status response; never forward subprocess output blindly."""
    at = time.time() if now is None else now
    try:
        if isinstance(payload, (bytes, bytearray, str)):
            _require(len(payload) <= 4 * 1024 * 1024)
            payload = _decode(payload)
        result = _project(payload, at, public=True)
        result['verification'] = 'ag-status'
        return result
    except UnsupportedAutonomy:
        return _base('unsupported', '自主计划或日志包含尚不支持的约束或事件；手动操作已阻止。', at)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return _base('invalid', 'ag 返回的自主运行状态无法核验；手动操作已阻止。', at)


@contextmanager
def _record(directory, name):
    fd = os.open(component(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        yield fd
    finally:
        os.close(fd)


def _read(directory, name, limit):
    with _record(directory, name) as fd:
        with os.fdopen(os.dup(fd), 'rb') as handle:
            raw = handle.read(limit + 1)
        _require(len(raw) <= limit)
        return raw


def _job(value):
    # ag stores qualified scheduler bindings (legacy default PBS may omit the entry).
    _require(re.fullmatch(r'(?:[A-Za-z0-9][A-Za-z0-9_-]{0,63}:)?[0-9]+(?:\.[A-Za-z0-9][A-Za-z0-9_.-]*)?',
                          _text(value, limit=255)))


def _resolution(proof, at, *, manual=False):
    """Verify private evidence shapes only. No binding, quote or account goes to the UI."""
    common = {'attempt_id', 'object_id', 'ownership_sha256', 'kind'}
    _mapping(proof)
    _identifier(proof['attempt_id'])
    _identifier(proof['object_id'])
    _digest(proof['ownership_sha256'])
    if not manual and proof['kind'] == 'bound':
        _fields(proof, common | {'job_id'})
        _job(proof['job_id'])
        return
    _fields(proof, common | {'status_sha256', 'evidence_sha256', 'quote' if manual else 'observations'})
    _digest(proof['status_sha256'])
    _digest(proof['evidence_sha256'])
    if manual:
        _require(proof['kind'] in ('cancelled', 'unknown'))
        _text(proof['quote'])
        return
    _require(proof['kind'] == 'unknown')
    observations = proof['observations']
    _fields(observations, {'status', 'monitor'})
    status = observations['status']
    _fields(status, {'schema', 'observed_at', 'scheduler', 'job_name', 'matches', 'start_absent', 'account_sha256'})
    _require(status['schema'] == 'ag-unknown-observation/1' and status['scheduler'] in ('pbs', 'slurm'))
    _require(_number(status['observed_at']) <= at and status['matches'] == [] and status['start_absent'] is True)
    _text(status['job_name'], limit=255)
    _digest(status['account_sha256'])
    pairs = observations['monitor']
    _require(isinstance(pairs, list) and 0 < len(pairs) <= ENTRY_LIMIT)
    for pair in pairs:
        _fields(pair, {'source', 'cluster', 'scheduler', 'account_sha256', 'job_id', 'samples', 'fresh_until'})
        _entry_name(pair['cluster'])
        _require(pair['source'] == 'two-monitor-absences' and pair['job_id'] is None
                 and pair['account_sha256'] == status['account_sha256'] and pair['scheduler'] == status['scheduler'])
        _number(pair['fresh_until'])
        samples = pair['samples']
        _require(isinstance(samples, list) and len(samples) == 2)
        for sample in samples:
            _fields(sample, {'sampled_at', 'sha256', 'snapshot_sha256'})
            _digest(sample['sha256'])
            _digest(sample['snapshot_sha256'])
        _require(_timestamp(samples[0]['sampled_at']) < _timestamp(samples[1]['sampled_at']) <= at)


def _observation_event(op, data, at):
    if op == 'manual_resolution':
        _resolution(data, at, manual=True)
        return
    if op == 'object_refused':
        _private_event_fields(data, {'run_id', 'object_id', 'reason'}, versions=False, optional={'unknown_attempt'})
        _identifier(data['run_id'])
        _identifier(data['object_id'])
        _text(data['reason'])
        if 'unknown_attempt' in data:
            _identifier(data['unknown_attempt'])
        return
    fields = {'run_id', 'plan_sha256'}
    if op == 'queue_handoff':
        _private_event_fields(data, fields | {'stage', 'successor', 'new_job', 'old_job', 'observation'})
        _identifier(data['successor'])
        _job(data['new_job'])
        _job(data['old_job'])
        allowed = {
            'superseded_cancel_pending': (None,),
            'cancel_dispatch': ('Q', 'PENDING'),
            'superseded_started_before_cancel': ('R', 'E', 'RUNNING', 'COMPLETING', 'CONFIGURING'),
            'cancel_response': ('acknowledged', 'scheduler_error', 'response_lost'),
            'departed': ('departed',),
        }
        _require(data['observation'] in allowed[data['stage']])
    elif op == 'unknown_reconciled':
        _private_event_fields(data, fields | {'proof'})
        _resolution(data['proof'], at)
    else:
        _private_event_fields(data, fields | {'report'})
        _link_report(data['report'], at)
    _identifier(data['run_id'])
    _digest(data['plan_sha256'])


def _lifecycle_event(op, data, at, plans):
    if op == 'plan':
        _fields(data, {'body', 'sha256'})
        body = _mapping(data['body'])
        # The saved plan has already passed the full schema and byte hash checks.
        plan = plans[_identifier(body['id'])]
        _require(body['created_at'] == at and data['sha256'] == plan['sha256']
                 and sha256(_encode(body)).hexdigest() == plan['sha256'])
    elif op in ('confirm', 'begin'):
        _fields(data, {'plan_id', 'versions', 'quote', 'sha256' if op == 'confirm' else 'round_id'})
        _version_fields(data['versions'])
        _identifier(data['plan_id'])
        _text(data['quote'])
        if op == 'confirm':
            _digest(data['sha256'])
        else:
            _identifier(data['round_id'])
    elif op == 'start':
        return _start_event(data, at)
    elif op == 'early-recovered':
        _fields(data, {'previous_lease', 'reason', 'pid_check', 'early_seconds'})
        previous = data['previous_lease']
        _lease(previous, at)
        _text(data['reason'])
        checks = ('process-exited', 'pid-reused') if 'holder_pid' in previous else ('legacy-confirmed-stopped',)
        _require(data['pid_check'] in checks and _number(data['early_seconds']) == max(0, previous['expires_at'] - at))
    elif op == 'finish_rejected':
        _fields(data, {'run_id', 'reason'})
        _identifier(data['run_id'])
        _require(data['reason'] in FINISH_REJECTIONS)
    elif op == 'pause':
        _fields(data, {'reason'})
        return dict(reason=_public_reason(data['reason']))
    elif op in ('resume', 'finish', 'end', 'recover'):
        fields = {'run_id', 'token_sha256', 'reason'}
        extra = {'resume': {'versions'}, 'finish': set(), 'end': {'round_id'}, 'recover': {'previous_lease'}}
        _fields(data, fields | extra[op])
        if op in ('end', 'recover') and data['run_id'] is None:
            _require(data['token_sha256'] is None)
        else:
            _identifier(data['run_id'])
            _digest(data['token_sha256'])
        if op == 'resume':
            _version_fields(data['versions'])
        elif op == 'end':
            _identifier(data['round_id'])
        elif op == 'recover':
            previous = data['previous_lease']
            if previous is not None:
                _lease(previous, at)
            if data['run_id'] is None:
                _require(previous is None or previous['expires_at'] <= at)
            else:
                _require(previous is not None and previous['run_id'] == data['run_id']
                         and previous['token_sha256'] == data['token_sha256'])
        return dict(reason=_public_reason(data['reason']))
    elif op == 'update':
        _private_event_fields(data, {'run_id', 'summary', 'pending', 'objects'})
        _identifier(data['run_id'])
        _texts(data['pending'])
        # User-defined object contents have no display contract. Validate keys only and omit the map.
        for key in _mapping(data['objects']):
            _identifier(key)
        return dict(summary=_text(data['summary'], empty=True))
    elif op == 'count':
        _private_event_fields(data, {'run_id', 'kind', 'request_id', 'object_id', 'failure_class', 'evidence'})
        for key in ('run_id', 'request_id', 'object_id'):
            _identifier(data[key])
        _require(data['kind'] in COUNTERS)
        _text(data['failure_class'])
        _text(data['evidence'])
    elif op != 'init':
        raise UnsupportedAutonomy('Unknown lifecycle event')
    return {}


def _journal(raw, snapshot):
    _require(raw and raw.endswith(b'\n'))
    lines = raw.splitlines(keepends=True)
    _require(len(lines) <= ENTRY_LIMIT and snapshot['seq'] == len(lines)
             and snapshot['journal_sha256'] == sha256(lines[-1]).hexdigest())
    previous, previous_at, events = None, None, deque(maxlen=DISPLAY_EVENTS)
    for seq, line in enumerate(lines, 1):
        event = _decode(line)
        _require(isinstance(event, dict) and set(event) == {'seq', 'prev_sha256', 'op', 'at', 'data'})
        _require(type(event['seq']) is int and event['seq'] == seq and event['prev_sha256'] == previous)
        _require(isinstance(event['op'], str) and isinstance(event['data'], dict) and _encode(event) == line)
        if event['op'] not in EVENTS:
            raise UnsupportedAutonomy('Unknown autonomy journal event')
        at = _number(event['at'])
        _require(previous_at is None or at >= previous_at)
        if seq == 1:
            _require(event['op'] == 'init' and event['data'] == {})
        else:
            _require(event['op'] != 'init')
        op, data = event['op'], event['data']
        item = dict(seq=seq, op=op, at=at)
        if op in ('submission_consume', 'submission_dispatch', 'submission_abort', 'submission_boundary_failure',
                  'presubmit_failure', 'waiting', 'manual_takeover'):
            item.update(_submission_event(op, data, at))
        elif op in ('link_observation', 'link_recheck', 'object_refused', 'manual_resolution',
                    'unknown_reconciled', 'queue_handoff'):
            _observation_event(op, data, at)
        elif op == 'cancel_consume':
            item['cancellation'] = _cancellation(data, saved=False)
        elif op == 'cancel_result':
            item['cancellation_result'] = _cancellation_result(data, saved=False)
        elif op == 'snapshot':
            item['snapshot'] = _snapshot_summary(data, seq=seq)
            _require(data['capture_finished_at'] <= at)
        else:
            item.update(_lifecycle_event(op, data, at, snapshot['state']['plans']))
        events.append(item)
        previous_at = at
        previous = sha256(line).hexdigest()
    _require(snapshot['state']['updated_at'] == events[-1]['at'])
    return list(events), len(lines) > DISPLAY_EVENTS


def _relaxed_inputs(store, study):
    result, warning, remaining = [], None, 8 * 1024 * 1024
    try:
        with store.open_dir((study, 'attempts')) as fd:
            with os.scandir(fd) as entries:
                names = []
                for entry in entries:
                    if len(names) >= ATTEMPT_LIMIT:
                        warning = 'Attempt 数量超过提醒扫描上限；放宽输入提醒不完整。'
                        break
                    names.append(entry.name)
            for name in sorted(names):
                try:
                    # Only fixed manifests are read, never a path inside metadata.
                    with store.open_file((study, 'attempts', name, 'manifest.json')) as handle:
                        raw = handle.read(min(256 * 1024, remaining) + 1)
                    remaining -= len(raw)
                    if remaining < 0:
                        warning = 'Attempt 提醒扫描超过总读取上限；放宽输入提醒不完整。'
                        break
                    _require(len(raw) <= 256 * 1024)
                    manifest = _decode(raw)
                    _require(isinstance(manifest, dict))
                    if 'input_validation' not in manifest:
                        continue  # Only genuinely absent markers are old-compatible.
                    value = manifest['input_validation']
                    _require(isinstance(value, dict) and value.get('mode') == 'relaxed')
                    _require(value.get('method_verified') is False)
                    skipped = _texts(value['skipped_checks'])
                    _require(bool(skipped))
                    result.append(dict(attempt=name, mode='relaxed', skipped_checks=skipped,
                                       method_verified=False))
                except (StudyError, OSError, ValueError, TypeError, KeyError, RecursionError):
                    warning = '部分 Attempt 输入检查标记无法核实或无法安全读取；放宽输入提醒不完整。'
    except (StudyError, OSError):
        warning = 'Attempt 清单无法安全读取；放宽输入提醒不完整。'
    return result, warning


def read_autonomy(store, study, now=None, *, include_relaxed=True):
    """Read one saved snapshot under its existing mutex, without writing files."""
    at = time.time() if now is None else now
    component(study)
    # Validate the study boundary before deciding that autonomy is absent.
    with store.open_dir((study,)) as study_fd:
        try:
            info = os.stat('autonomy', dir_fd=study_fd, follow_symlinks=False)
        except FileNotFoundError:
            result = _base('absent', '未启用自主运行（没有自主目录）。', at)
        except OSError:
            result = _base('invalid', '自主运行目录无法安全读取；手动操作已阻止。', at)
        else:
            try:
                _require(stat.S_ISDIR(info.st_mode))
                directory = os.open('autonomy', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=study_fd)
                try:
                    with _record(directory, 'store.lock') as lock:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        held = os.fstat(lock)
                        current = os.stat('store.lock', dir_fd=directory, follow_symlinks=False)
                        _require((held.st_dev, held.st_ino) == (current.st_dev, current.st_ino))
                        snapshot = _decode(_read(directory, 'state.json', STATE_LIMIT))
                        result = _project(snapshot, at)
                        if result['status'] == 'ok':
                            events, truncated = _journal(_read(directory, 'journal.jsonl', JOURNAL_LIMIT), snapshot)
                            for plan in snapshot['state']['plans'].values():
                                raw = _read(directory, 'plan-' + plan['body']['id'] + '.json', PLAN_LIMIT)
                                _require(raw == _encode(plan['body']) and sha256(raw).hexdigest() == plan['sha256'])
                            result.update(events=events, events_truncated=truncated)
                        current = os.stat('store.lock', dir_fd=directory, follow_symlinks=False)
                        _require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                                 and (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino))
                finally:
                    os.close(directory)
            except UnsupportedAutonomy:
                result = _base('unsupported', '自主计划或日志包含尚不支持的约束或事件；手动操作已阻止。', at)
            except FileNotFoundError:
                result = _base('missing', '自主运行目录已存在，但必要记录缺失；手动操作已阻止。', at)
            except (OSError, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
                result = _base('invalid', '自主运行记录损坏、忙碌、超限或无法安全核验；手动操作已阻止。', at)
    if include_relaxed:
        result['relaxed_inputs'], result['relaxed_inputs_warning'] = _relaxed_inputs(store, study)
    return result
