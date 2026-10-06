"""Bounded read-only OCI evidence collection. Never launch or modify resources."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

import oci

CAPACITY_MESSAGE = 'out of host capacity'


def should_collect(error):
    code = str(error.get('code', '')).lower()
    message = str(error.get('message', '')).lower()
    if code == 'limitexceeded':
        return True
    if code == 'toomanyrequests' or CAPACITY_MESSAGE in message:
        return False
    return True


def request_summary(details):
    """Explicit allowlist: no metadata, SSH keys, user_data or auth headers."""
    source = details.source_details
    vnic = details.create_vnic_details
    return {
        'availability_domain': details.availability_domain,
        'compartment_id': details.compartment_id,
        'shape': details.shape,
        'shape_config': oci.util.to_dict(details.shape_config),
        'source': {key: getattr(source, key, None) for key in
                   ('source_type', 'boot_volume_id', 'image_id', 'boot_volume_size_in_gbs')},
        'vnic': {key: getattr(vnic, key, None) for key in
                 ('subnet_id', 'assign_public_ip', 'assign_ipv6_ip')},
    }


def collect_snapshot(config, request, error, attempt_id, directory='diagnostics',
                     max_seconds=90, max_calls=100):
    """Write a private evidence file, recording partial results on API failures.

    LimitExceeded is always captured. Other unusual failures are limited to
    one snapshot per hour across restarts. Credentials never enter the file.
    Each read has no SDK retry and finite timeouts; incomplete inventory is
    explicitly marked, never interpreted as zero usage.
    """
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    limit_error = str(error.get('code', '')).lower() == 'limitexceeded'
    marker = directory / '.last-unusual'
    if not limit_error and marker.exists() and time.time() - marker.stat().st_mtime < 3600:
        return None
    if not limit_error:
        marker.touch(mode=0o600, exist_ok=True)
    started = time.monotonic()
    result = {
        'schema_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(),
        'region': config.get('region'), 'attempt_id': attempt_id,
        'request': request, 'error': {key: error.get(key) for key in
            ('status', 'code', 'message', 'opc_request_id', 'client_request_id')},
        'reads': {}, 'read_errors': [], 'complete': True,
    }
    calls = 0

    def call(label, method, *args, **kwargs):
        nonlocal calls
        if calls >= max_calls or time.monotonic() - started >= max_seconds:
            raise TimeoutError('Diagnostic request/time budget exhausted')
        calls += 1
        try:
            response = method(*args, **kwargs)
            result['reads'].setdefault(label, []).append({
                'checked_at': datetime.now(timezone.utc).isoformat(),
                'opc_request_id': response.headers.get('opc-request-id')})
            return response
        except Exception as exc:
            result['complete'] = False
            result['read_errors'].append({'read': label, 'type': type(exc).__name__,
                'status': getattr(exc, 'status', None), 'code': getattr(exc, 'code', None),
                'opc_request_id': getattr(exc, 'headers', {}).get('opc-request-id')})
            raise

    def pages(label, method, **kwargs):
        items, page = [], None
        while True:
            response = call(label, method, **kwargs, **({'page': page} if page else {}))
            items.extend(response.data)
            page = response.headers.get('opc-next-page')
            if not page:
                return items

    def section(name, operation):
        try:
            result[name] = operation()
        except Exception as exc:
            result['complete'] = False
            result[name] = {'unavailable': type(exc).__name__}

    options = {'timeout': (3, 8), 'retry_strategy': oci.retry.NoneRetryStrategy()}
    try:
        identity = oci.identity.IdentityClient(config, **options)
        limits = oci.limits.LimitsClient(config, **options)
        compute = oci.core.ComputeClient(config, **options)
        block = oci.core.BlockstorageClient(config, **options)
        tenancy = config['tenancy']
        compartment = request['compartment_id']
        ad = request['availability_domain']
        result['limits'] = []
        for name in ('standard-a1-core-count', 'standard-a1-memory-count',
                     'standard-a1-core-regional-count', 'standard-a1-memory-regional-count'):
            entry = {'name': name}
            scope = {} if 'regional' in name else {'availability_domain': ad}
            try:
                response = call('limit:' + name, limits.get_resource_availability,
                                'compute', name, compartment, **scope)
                entry['availability'] = oci.util.to_dict(response.data)
                entry['checked_at'] = datetime.now(timezone.utc).isoformat()
            except Exception:
                entry['unavailable'] = True
            result['limits'].append(entry)
        section('limit_values', lambda: [oci.util.to_dict(v) for v in pages(
            'limit_values', limits.list_limit_values, compartment_id=tenancy,
            service_name='compute', availability_domain=ad) if v.name.startswith('standard-a1-')])
        section('regional_limit_values', lambda: [oci.util.to_dict(v) for v in pages(
            'regional_limit_values', limits.list_limit_values, compartment_id=tenancy,
            service_name='compute', scope_type='REGION') if v.name.startswith('standard-a1-')])
        section('regions', lambda: [{'region': s.region_name, 'home': s.is_home_region}
            for s in call('regions', identity.list_region_subscriptions, tenancy).data])
        source_id = request['source'].get('boot_volume_id')
        if source_id:
            def source_info():
                volume = call('source_volume', block.get_boot_volume, source_id).data
                fields = ('id', 'compartment_id', 'availability_domain', 'lifecycle_state',
                          'size_in_gbs', 'vpus_per_gb', 'is_auto_tune_enabled', 'image_id')
                return {key: getattr(volume, key, None) for key in fields}
            section('source_volume', source_info)
        image_id = (result.get('source_volume') or {}).get('image_id') or request['source'].get('image_id')
        if image_id:
            section('image_shape_compatible', lambda: any(s.shape == request['shape'] for s in pages(
                'image_shapes', compute.list_shapes, compartment_id=compartment, image_id=image_id,
                availability_domain=ad)))
        # Include all accessible active compartments, not just the configured one.
        section('compartments', lambda: list(dict.fromkeys([tenancy, compartment] + [c.id for c in pages(
            'compartments', identity.list_compartments, compartment_id=tenancy,
            compartment_id_in_subtree=True, access_level='ACCESSIBLE') if c.lifecycle_state == 'ACTIVE'])))
        ids = result.get('compartments')
        if not isinstance(ids, list):
            ids = list(dict.fromkeys([tenancy, compartment]))
        result['instances'] = []
        result['volumes'] = []
        for cid in ids:
            try:
                result['instances'].extend({key: getattr(i, key, None) for key in
                    ('id', 'compartment_id', 'shape', 'lifecycle_state', 'availability_domain', 'time_created')}
                    for i in pages('instances:' + cid, compute.list_instances, compartment_id=cid))
            except Exception:
                result['complete'] = False
            # All ADs: the storage allowance is regional, not limited to launch AD.
            section('availability_domains', lambda: [a.name for a in call(
                'availability_domains', identity.list_availability_domains, tenancy).data]) if 'availability_domains' not in result else None
            ads = result.get('availability_domains')
            for volume_ad in ads if isinstance(ads, list) else [ad]:
                try:
                    result['volumes'].extend({'kind': 'boot', **{key: getattr(v, key, None) for key in
                        ('id', 'compartment_id', 'availability_domain', 'size_in_gbs', 'lifecycle_state', 'vpus_per_gb')}}
                        for v in pages('boot_volumes:' + cid + ':' + volume_ad, block.list_boot_volumes,
                                       availability_domain=volume_ad, compartment_id=cid))
                except Exception:
                    result['complete'] = False
            try:
                result['volumes'].extend({'kind': 'block', **{key: getattr(v, key, None) for key in
                    ('id', 'compartment_id', 'size_in_gbs', 'lifecycle_state', 'vpus_per_gb')}}
                    for v in pages('block_volumes:' + cid, block.list_volumes, compartment_id=cid))
            except Exception:
                result['complete'] = False
        result['observed_storage_gb'] = sum(v.get('size_in_gbs') or 0 for v in result['volumes']
                                          if v.get('lifecycle_state') != 'TERMINATED')
    except Exception as exc:
        result['complete'] = False
        result['collector_error'] = type(exc).__name__
    result['elapsed_seconds'] = round(time.monotonic() - started, 3)
    result['read_call_count'] = calls
    name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:12] + '.json'
    path = directory / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as handle:
        json.dump(result, handle, indent=2, default=str)
    # Keep the latest 100 snapshots per country to bound disk consumption.
    for old in sorted(directory.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[100:]:
        old.unlink()
    return path
