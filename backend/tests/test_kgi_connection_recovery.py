"""Offline bridge lifecycle regressions: no SDK, subprocess or production IO."""

import json
import os
from datetime import datetime, timezone
from queue import Queue
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from app.market.providers import kgi_superpy_bridge as bridge
from app.market.providers.kgi_superpy import KgiSuperPyQuoteManager, _Lease
from app.market.providers import kgi_realtime_lease
from app.market.trading_calendar import TAIWAN_TZ
from test_kgi_superpy_quote import _config


class KgiConnectionRecoveryTests(unittest.TestCase):
    def manager(self):
        manager = KgiSuperPyQuoteManager(_config())
        process = NS(poll=lambda: None)
        manager._process = process
        manager._leases['lease'] = _Lease('lease', '2330', 10**12)
        manager._symbol_leases['2330'] = {'lease'}
        def close():
            manager._process = None
            manager.close()
        self.addCleanup(close)
        return manager, process

    def event(self, manager, process, code, **extra):
        manager._handle_bridge_message(process, {'type': 'event', 'data': {'event_code': code, **extra}})

    def test_legacy_failure_without_symbols_does_not_remain_reconnecting(self):
        manager, process = self.manager()
        self.event(manager, process, 'EVENT_DISCONNECTED')
        manager._handle_bridge_message(process, {'type': 'status', 'status': 'reconnect_failed',
            'attempt': 3, 'error': 'synthetic resubscribe failure'})
        self.assertEqual(manager.snapshot('2330').status, 'unavailable')
        self.assertIn('synthetic', manager.snapshot('2330').error)

    def test_sdk_callback_only_publishes_no_competing_resubscription(self):
        with patch.object(bridge, '_emit') as emit, patch.object(bridge, '_subscribe_symbol') as subscribe:
            bridge._on_event(NS(event_code='EVENT_DISCONNECTED', respond_code='E001',
                info={'market': 'TWStock', 'attempt': 2, 'raw_body': 'private'}, event_msg='synthetic'))
        subscribe.assert_not_called()
        self.assertEqual(emit.call_args.args[0]['data']['info'], {'market': 'TWStock', 'attempt': 2})

    def test_partial_facade_cleanup_uses_sdk_logout_and_verifies_transport(self):
        order = NS(FIsConnected=True, Logout=Mock())
        api = NS(_ObjOrder=order, _Q=object())
        def close():
            order.FIsConnected = False
            del api._Q
            del api._ObjOrder
        api._logout = Mock(side_effect=close)
        with patch.object(bridge, '_API', api), patch.object(bridge, '_LOGIN_FAILURE', None):
            bridge._close_login(api)
            self.assertIsNone(bridge._LOGIN_FAILURE)
        api._logout.assert_called_once_with()
        order.Logout.assert_not_called()

    def test_unverified_cleanup_keeps_facade_and_blocks_another_login(self):
        api = NS(_ObjOrder=NS(FIsConnected=True), _Q=object(), _logout=Mock())
        with patch.object(bridge, '_API', None), patch.object(bridge, '_LOGIN_FAILURE', None):
            with self.assertRaisesRegex(RuntimeError, 'KGI_SESSION_CLOSE_UNVERIFIED'):
                bridge._close_login(api)
            self.assertIs(bridge._API, api)
            with self.assertRaisesRegex(RuntimeError, 'KGI_SESSION_CLOSE_UNVERIFIED'):
                bridge._ensure_api_login()

    def test_constructor_unknown_blocks_repeated_bridge_login(self):
        for error in (TimeoutError('synthetic'), None):
            sdk = NS(login=Mock(side_effect=error, return_value=None))
            with self.subTest(error=type(error).__name__), \
                 patch.object(bridge, '_API', None), patch.object(bridge, '_LOGIN_FAILURE', None), \
                 patch.dict('sys.modules', {'kgisuperpy': sdk}), \
                 patch.dict(os.environ, {'KGI_SUPERPY_PERSON_ID': 'fixture', 'KGI_SUPERPY_PASSWORD': 'fixture'}):
                for _ in range(3):
                    with self.assertRaisesRegex(RuntimeError, 'KGI_LOGIN_OUTCOME_UNKNOWN'):
                        bridge._ensure_api_login()
            sdk.login.assert_called_once()

    def test_sdk_recovery_has_deadline_without_competing_heartbeat_retry(self):
        manager, process = self.manager()
        with patch('app.market.providers.kgi_superpy.time.monotonic', return_value=10):
            self.event(manager, process, 'EVENT_DISCONNECTED')
        with patch('app.market.providers.kgi_superpy.time.monotonic', return_value=191), \
             patch.object(manager, '_ensure_subscription_async') as retry:
            # Repeated progress events cannot extend the original deadline.
            self.event(manager, process, 'EVENT_RECONNECTING')
            result = manager.heartbeat('lease')
        self.assertEqual(result['status'], 'unavailable')
        self.assertIn('KGI_SDK_RECOVERY_UNVERIFIED', result['error'])
        retry.assert_not_called()

    def test_reconnected_transport_waits_for_quote_without_old_cache_or_retry(self):
        manager, process = self.manager()
        manager._quotes['2330'] = {'symbol': '2330', 'datetime': '20990101090000'}
        self.event(manager, process, 'EVENT_DISCONNECTED')
        self.event(manager, process, 'EVENT_RECONNECTED')
        with patch.object(manager, '_ensure_subscription_async') as retry:
            result = manager.heartbeat('lease')
        self.assertEqual(result['status'], 'subscribing')
        self.assertIsNone(manager.snapshot('2330').quote)
        retry.assert_not_called()

    def test_reconnected_without_quote_cannot_wait_forever_or_reset_deadline(self):
        manager, process = self.manager()
        with patch('app.market.providers.kgi_superpy.time.monotonic', return_value=10):
            self.event(manager, process, 'EVENT_DISCONNECTED')
        with patch('app.market.providers.kgi_superpy.time.monotonic', return_value=100):
            self.event(manager, process, 'EVENT_RECONNECTED')
        with patch('app.market.providers.kgi_superpy.time.monotonic', return_value=191), \
                patch.object(manager, '_ensure_subscription_async') as retry:
            self.event(manager, process, 'EVENT_RECONNECTED')
            result = manager.heartbeat('lease')
        self.assertEqual(result['status'], 'unavailable')
        self.assertIn('KGI_QUOTE_RECOVERY_UNVERIFIED', result['error'])
        retry.assert_not_called()
        manager._handle_bridge_message(process, {'type': 'quote', 'data': {
            'symbol': '2330', 'datetime': datetime.now(TAIWAN_TZ).strftime('%Y%m%d%H%M%S'),
            'close': 100, 'total_volume': 1}})
        self.assertNotIn('2330', manager._sdk_recovery_started)
        self.assertEqual(manager.snapshot('2330').status, 'live')

    def test_permission_is_scoped_and_server_rejection_blocks_all_retries(self):
        manager, process = self.manager()
        manager._symbol_leases['2317'] = {'another'}
        self.event(manager, process, 'EVENT_SUBSCRIBE_FAIL', respond_code='S004',
                   info={'subscription_id': 'TWStock.qtAll.2330'}, event_msg='no permission')
        self.assertEqual(manager.snapshot('2330').status, 'unavailable')
        self.assertNotEqual(manager.snapshot('2317').status, 'unavailable')
        self.event(manager, process, 'EVENT_DISCONNECTED')
        with patch.object(manager, '_ensure_subscription_async') as retry:
            manager.heartbeat('lease')
        retry.assert_not_called()
        self.event(manager, process, 'EVENT_SUBSCRIBE_FAIL', respond_code='S002',
                   info={'sub_id': 'TWStock.qtAll.2330'}, event_msg='invalid token')
        self.assertEqual(manager.snapshot('2317').status, 'unavailable')

    def test_duplicate_subscription_does_not_latch_failure_or_claim_recovery(self):
        manager, process = self.manager()
        manager._symbol_status['2330'] = 'reconnecting'
        self.event(manager, process, 'EVENT_SUBSCRIBE_FAIL', respond_code='Q013',
                   info={'sub_id': 'TWStock.qtAll.2330'})
        self.assertEqual(manager.snapshot('2330').status, 'reconnecting')
        self.assertNotIn('2330', manager._blocked_symbols)

    def test_stale_process_events_and_eof_cannot_fail_new_requests(self):
        manager, process = self.manager()
        manager._symbol_status['2330'] = 'subscribing'
        pending = Queue()
        manager._pending['new-request'] = pending
        old = NS(poll=lambda: 0, stdout=iter([json.dumps({'type': 'fatal', 'error': 'old failure'}),
                             json.dumps({'type': 'quote', 'data': {'symbol': '2330'}})]))
        manager._reader_loop(old)
        self.assertIs(manager._process, process)
        self.assertFalse(manager._ready.is_set())
        self.assertIsNone(manager._ready_error)
        self.assertTrue(pending.empty())
        self.assertEqual(manager._symbol_status['2330'], 'subscribing')
        self.assertNotIn('2330', manager._quotes)

    def test_current_eof_marks_unavailable_and_allows_new_process_recovery(self):
        manager, process = self.manager()
        process.stdout = iter([])
        process.poll = lambda: 0
        self.event(manager, process, 'EVENT_DISCONNECTED')
        manager._reader_loop(process)
        self.assertIsNone(manager._process)
        with patch.object(manager, '_ensure_subscription_async') as retry:
            manager.heartbeat('lease')
        retry.assert_called_once_with('2330')

    def test_eof_while_process_alive_does_not_start_a_second_login_owner(self):
        manager, process = self.manager()
        process.stdout = iter([])
        process.wait = Mock(side_effect=TimeoutError('still alive'))
        manager._reader_loop(process)
        self.assertIs(manager._process, process)
        with patch('app.market.providers.kgi_superpy.subprocess.Popen') as spawn:
            with self.assertRaisesRegex(RuntimeError, 'KGI_BRIDGE_EXIT_UNVERIFIED'):
                manager._ensure_process()
        spawn.assert_not_called()
        self.assertIn('KGI_BRIDGE_EXIT_UNVERIFIED', manager.snapshot('2330').error)

    def test_duplicate_response_cannot_block_reader_or_replace_first_response(self):
        manager, process = self.manager()
        queue = Queue(maxsize=1)
        manager._pending['request'] = queue
        first = {'type': 'response', 'id': 'request', 'ok': True}
        manager._handle_bridge_message(process, first)
        manager._handle_bridge_message(process, {**first, 'ok': False})
        self.assertEqual(queue.get_nowait(), first)

    def test_shutdown_never_autostarts_an_exited_bridge(self):
        manager, process = self.manager()
        process.poll = lambda: 0
        with patch.object(manager, '_ensure_process') as ensure:
            manager.shutdown()
        ensure.assert_not_called()
        self.assertIsNone(manager._process)

    def test_unverified_shutdown_retains_owner_and_reports_failure(self):
        manager, process = self.manager()
        with patch.object(manager, '_request', side_effect=TimeoutError('synthetic')), \
             patch.object(manager, '_stop_process', side_effect=TimeoutError('still alive')):
            with self.assertRaisesRegex(RuntimeError, 'KGI_BRIDGE_EXIT_UNVERIFIED'):
                manager.shutdown()
        self.assertIs(manager._process, process)

    def test_released_symbol_is_not_resurrected_by_status(self):
        manager, process = self.manager()
        manager._symbol_leases.clear()
        manager._handle_bridge_message(process, {'type': 'status', 'status': 'reconnect_failed',
                                                'symbols': ['2330'], 'error': 'old'})
        self.assertNotIn('2330', manager._symbol_status)

    def test_blocked_subscription_worker_performs_no_request(self):
        manager, process = self.manager()
        self.event(manager, process, 'EVENT_SUBSCRIBE_FAIL', respond_code='S001', event_msg='quota')
        with patch.object(manager, '_request') as request:
            manager._subscribe_worker('2330')
        request.assert_not_called()

    def test_portfolio_response_without_completeness_is_partial_not_empty(self):
        manager, _ = self.manager()
        with patch.object(manager, '_request', return_value={'ok': True, 'result': {
                'market': 'tw', 'records': [], 'holding_count': 0}}):
            result = manager.fetch_portfolio_holdings('tw')
        self.assertEqual(result['status'], 'partial')
        self.assertFalse(result['report_complete'])

    def test_process_running_does_not_claim_connected_or_live_market_evidence(self):
        manager, _ = self.manager()
        self.assertEqual(manager.runtime_status()['status'], 'running')
        requirement = NS(target=NS(instrument=NS(symbol='2330', market='TW')),
                         request=NS(capability_id='quote.snapshot'), requested_at=datetime.now(timezone.utc))
        with patch.object(kgi_realtime_lease, 'get_kgi_superpy_quote_runtime_status', return_value=manager.runtime_status()), \
             patch.object(kgi_realtime_lease, 'get_kgi_superpy_quote_snapshot', side_effect=manager.snapshot):
            health = kgi_realtime_lease.KgiRealtimeQuoteLeasePort().health(requirement)
        self.assertEqual(health.connection.value, 'unknown')
        self.assertEqual(health.freshness.value, 'missing')
        self.assertNotEqual(health.operational.value, 'healthy')

    def test_resource_health_maps_only_the_requested_symbol_evidence(self):
        requirement = NS(target=NS(instrument=NS(symbol='2330', market='TW')),
                         request=NS(capability_id='quote.snapshot'), requested_at=datetime.now(timezone.utc))
        for state, quote, freshness in [('live', {'symbol': '2330'}, 'live'),
                                        ('stale', None, 'stale'), ('reconnecting', None, 'missing')]:
            with self.subTest(state=state), \
                 patch.object(kgi_realtime_lease, 'get_kgi_superpy_quote_runtime_status',
                    return_value={'enabled': True, 'configured': True, 'process_running': True}), \
                 patch.object(kgi_realtime_lease, 'get_kgi_superpy_quote_snapshot',
                    return_value=NS(status=state, quote=quote)) as snapshot:
                health = kgi_realtime_lease.KgiRealtimeQuoteLeasePort().health(requirement)
                snapshot.assert_called_once_with('2330')
                self.assertEqual(health.freshness.value, freshness)

    def test_failed_subscription_backoff_bounds_heartbeat_attempts(self):
        manager, _ = self.manager()
        with patch.object(manager, '_request', side_effect=TimeoutError('synthetic')), \
             patch('app.market.providers.kgi_superpy.time.sleep'), \
             patch('app.market.providers.kgi_superpy.time.monotonic', return_value=10):
            manager._subscribe_worker('2330')
        with patch.object(manager, '_ensure_subscription_async') as retry, \
             patch('app.market.providers.kgi_superpy.time.monotonic', return_value=11):
            for _ in range(10):
                manager.heartbeat('lease')
            retry.assert_not_called()
        with patch.object(manager, '_ensure_subscription_async') as retry, \
             patch('app.market.providers.kgi_superpy.time.monotonic', return_value=16):
            manager.heartbeat('lease')
            retry.assert_called_once_with('2330')


if __name__ == '__main__':
    unittest.main()
