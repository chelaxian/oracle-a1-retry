import ast
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

import oci
import launch_diagnostics as diagnostics


class DiagnosticsTests(unittest.TestCase):
    def request(self):
        details = oci.core.models.LaunchInstanceDetails(
            compartment_id='tenancy-test', availability_domain='AD-test',
            shape='VM.Standard.A1.Flex',
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
            source_details=oci.core.models.InstanceSourceViaBootVolumeDetails(boot_volume_id='boot-test'),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id='subnet-test'),
            metadata={'ssh_authorized_keys': 'DO_NOT_EXPORT', 'user_data': 'DO_NOT_EXPORT'})
        return diagnostics.request_summary(details)

    def clients(self):
        def response(data, **headers):
            return NS(data=data, headers={'opc-request-id': 'read-id', **headers})
        identity, limits, compute, block = [MagicMock() for _ in range(4)]
        identity.list_region_subscriptions.return_value = response([])
        identity.list_compartments.return_value = response([])
        identity.list_availability_domains.return_value = response([NS(name='AD-test')])
        limits.get_resource_availability.return_value = response({'used': 0, 'available': 2})
        limits.list_limit_values.return_value = response([])
        compute.list_instances.side_effect = [response([], **{'opc-next-page': 'page2'}), response([])]
        compute.list_shapes.return_value = response([NS(shape='VM.Standard.A1.Flex')])
        block.get_boot_volume.return_value = response(NS(image_id='image-test', size_in_gbs=47))
        block.list_boot_volumes.return_value = response([NS(id='boot-test', size_in_gbs=47, lifecycle_state='AVAILABLE')])
        block.list_volumes.return_value = response([NS(id='block-test', size_in_gbs=59, lifecycle_state='AVAILABLE')])
        return identity, limits, compute, block

    def run_snapshot(self, directory, clients, code='LimitExceeded', **kwargs):
        identity, limits, compute, block = clients
        with patch.object(oci.identity, 'IdentityClient', return_value=identity), \
             patch.object(oci.limits, 'LimitsClient', return_value=limits), \
             patch.object(oci.core, 'ComputeClient', return_value=compute), \
             patch.object(oci.core, 'BlockstorageClient', return_value=block):
            return diagnostics.collect_snapshot({'tenancy': 'tenancy-test', 'region': 'test-region'},
                self.request(), {'code': code, 'status': 400}, 'attempt-test', directory, **kwargs)

    def test_trigger_policy(self):
        for error, expected in [({'code': 'LimitExceeded'}, True),
            ({'code': 'InternalError', 'message': 'Out of host capacity.'}, False),
            ({'code': 'TooManyRequests'}, False),
            ({'code': 'InternalError', 'message': 'An internal error occurred.'}, True),
            ({'code': 'InvalidParameter'}, True)]:
            self.assertEqual(diagnostics.should_collect(error), expected)

    def test_allowlist_pagination_permissions_and_no_writes(self):
        clients = self.clients()
        with tempfile.TemporaryDirectory() as directory:
            path = self.run_snapshot(directory, clients)
            data = json.loads(path.read_text())
            self.assertTrue(data['complete'])
            self.assertEqual(data['observed_storage_gb'], 106)
            self.assertEqual(len(data['limits']), 4)
            self.assertNotIn('DO_NOT_EXPORT', path.read_text())
            self.assertNotIn('metadata', data['request'])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(clients[2].list_instances.call_args.kwargs['page'], 'page2')
            for client in clients:
                for call in client.method_calls:
                    self.assertTrue(call[0].startswith(('get_', 'list_')), call)

    def test_failed_reads_are_not_zero(self):
        clients = self.clients()
        clients[1].get_resource_availability.side_effect = oci.exceptions.ServiceError(
            403, 'NotAuthorized', {}, 'denied')
        with tempfile.TemporaryDirectory() as directory:
            data = json.loads(self.run_snapshot(directory, clients).read_text())
            self.assertFalse(data['complete'])
            self.assertTrue(data['limits'][0]['unavailable'])
            self.assertNotIn('availability', data['limits'][0])
            self.assertEqual(len(data['read_errors']), 4)

    def test_request_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            data = json.loads(self.run_snapshot(directory, self.clients(), max_calls=1).read_text())
            self.assertFalse(data['complete'])
            self.assertEqual(data['read_call_count'], 1)

    def test_cooldown_does_not_skip_limitexceeded(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNotNone(self.run_snapshot(directory, self.clients(), code='InternalError'))
            self.assertIsNone(self.run_snapshot(directory, self.clients(), code='InternalError'))
            self.assertIsNotNone(self.run_snapshot(directory, self.clients()))

    def test_worker_inventory_check_policy(self):
        tree = ast.parse(Path(__file__).with_name('main.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == 'should_check_for_created_instance_after_error')
        context = {'DEFINITIVE_LAUNCH_FAILURE_CODES': {'invalidparameter'}}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<policy>', 'exec'), context)
        check = context[node.name]
        self.assertFalse(check({'code': 'InternalError', 'status': 500, 'message': 'Out of host capacity.'}))
        self.assertTrue(check({'code': 'InternalError', 'status': 500, 'message': 'An internal error occurred.'}))
        self.assertTrue(check({'code': 'LimitExceeded', 'status': 400}))

    def test_launch_call_matches_installed_sdk_without_network(self):
        tree = ast.parse(Path(__file__).with_name('main.py').read_text())
        call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute) and n.func.attr == 'launch_instance')
        client = oci.core.ComputeClient.__new__(oci.core.ComputeClient)
        client.base_client = MagicMock()
        client.retry_strategy = None
        client.base_client.get_preferred_retry_strategy.return_value = None
        context = {'compute_client': client, 'launch_details': oci.core.models.LaunchInstanceDetails()}
        eval(compile(ast.Expression(body=call), '<launch-contract>', 'eval'), context)
        client.base_client.call_api.assert_called_once()


if __name__ == '__main__':
    unittest.main()
